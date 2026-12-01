"""Comprehensive v0.2 tests for svd (M0+/M4 fault), cubemx (diff/KO/rollback), arch_check (safety/cppcheck), size_gate, and probes."""
from __future__ import annotations

import json
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_mcu_flow import arch_check, cubemx, probes
from agent_mcu_flow.arch_check import run_cppcheck, scan_architecture
from agent_mcu_flow.cubemx import (
    apply_cubemx_spec,
    check_cubemx_output_errors,
    diff_ioc,
    find_golden_base_ioc,
    parse_ioc,
)
from agent_mcu_flow.probes import (
    _parse_jlink_emu_list,
    _parse_probe_rs_list,
    _parse_windows_pnp_ports,
    classify_usb_serial,
    list_jlink_probes,
    list_probes,
)
from agent_mcu_flow.size_gate import (
    SHF_ALLOC,
    SHF_EXECINSTR,
    SHF_WRITE,
    SHT_NOBITS,
    SHT_PROGBITS,
    evaluate_size_gate,
    parse_elf32_sizes,
    parse_stack_usage_dir,
)
from agent_mcu_flow.svd import MockBackend, decode_cortex_m_fault


class RecordingMockBackend(MockBackend):
    """MockBackend that records every memory address requested by fault decoder."""

    def __init__(self, json_path: str | Path):
        super().__init__(json_path)
        self.read_log: list[int] = []

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        self.read_log.extend(addresses)
        return super().read_words(addresses, halt=halt)


def build_synthetic_elf32(sections: list[tuple[str, int, int, int, int]]) -> bytes:
    """Build a minimal valid little-endian ELF32 binary.

    Each tuple is (name, sh_type, sh_flags, sh_addr, sh_size).
    """
    # Section 0: NULL, sections 1..N: user sections, last section: .shstrtab
    shstrtab = bytearray(b"\x00")
    name_offsets: list[int] = []
    for name, *_ in sections:
        name_offsets.append(len(shstrtab))
        shstrtab.extend(name.encode("ascii") + b"\x00")
    shstrtab_name_off = len(shstrtab)
    shstrtab.extend(b".shstrtab\x00")

    ehdr_size = 52
    shentsize = 40
    shstrtab_offset = ehdr_size
    shoff = shstrtab_offset + len(shstrtab)
    # 4-byte align section header table
    pad = (-shoff) & 3
    shoff += pad

    shnum = 1 + len(sections) + 1
    shstrndx = shnum - 1

    e_ident = b"\x7fELF" + bytes([1, 1, 1, 0, 0]) + b"\x00" * 7
    ehdr = e_ident + struct.pack(
        "<HHIIIIIHHHHHH",
        2,          # e_type = ET_EXEC
        40,         # e_machine = EM_ARM
        1,          # e_version
        0x08000000, # e_entry
        0,          # e_phoff
        shoff,      # e_shoff
        0,          # e_flags
        ehdr_size,  # e_ehsize
        0,          # e_phentsize
        0,          # e_phnum
        shentsize,  # e_shentsize
        shnum,      # e_shnum
        shstrndx,   # e_shstrndx
    )

    shdrs = bytearray()
    # Section 0: SHT_NULL
    shdrs.extend(struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    for idx, (_name, sh_type, sh_flags, sh_addr, sh_size) in enumerate(sections):
        shdrs.extend(
            struct.pack(
                "<IIIIIIIIII",
                name_offsets[idx],
                sh_type,
                sh_flags,
                sh_addr,
                0,        # sh_offset (not needed for size calculation)
                sh_size,
                0,
                0,
                4,
                0,
            )
        )
    # Final section: .shstrtab (SHT_STRTAB = 3)
    shdrs.extend(
        struct.pack(
            "<IIIIIIIIII",
            shstrtab_name_off,
            3,
            0,
            0,
            shstrtab_offset,
            len(shstrtab),
            0,
            0,
            1,
            0,
        )
    )
    return ehdr + bytes(shstrtab) + (b"\x00" * pad) + bytes(shdrs)


# ---------------------------------------------------------------------------
# 1. svd.py: Cortex-M0 / M0+ / M23 vs M3 / M4 / M7 / M33 fault decoding
# ---------------------------------------------------------------------------


def test_fault_decode_cortex_m0_plus_auto_detect_skips_cfg_regs(tmp_path: Path) -> None:
    msp = 0x20000F00
    snap = tmp_path / "m0plus_fault.json"
    snap.write_text(
        json.dumps({
            "core_regs": {
                "PC": "0x08000120",
                "LR": "0xFFFFFFF9",
                "MSP": hex(msp),
                "SP": hex(msp),
            },
            "memory": {
                "0xE000ED00": "0x410CC601",  # ARM Cortex-M0+ (partno 0xC60)
                "0xE000ED04": "0x00000003",  # ICSR: VECTACTIVE = 3 (HardFault)
                "0xE000ED08": "0x08000000",  # VTOR (optional on M0+)
                hex(msp + 0): "0x00000001",
                hex(msp + 4): "0x00000002",
                hex(msp + 8): "0x00000003",
                hex(msp + 12): "0x00000004",
                hex(msp + 16): "0x00000012",
                hex(msp + 20): "0x08000511",
                hex(msp + 24): "0x08000548",
                hex(msp + 28): "0x21000000",
            },
        }),
        encoding="utf-8",
    )
    backend = RecordingMockBackend(snap)
    rep = decode_cortex_m_fault(backend)

    assert rep["core_arch"] == "cortex-m0+"
    assert rep["has_configurable_fault_regs"] is False
    assert rep["has_fault"] is True
    assert rep["vectactive"] == 3
    assert rep["vtor"] == "0x08000000"
    assert rep["stack_used"] == "MSP"
    assert rep["fault_pc"] == "0x08000548"
    assert rep["stacked_frame"]["LR"] == "0x08000511"
    assert any("HardFault active on ARMv6-M/Cortex-M0+" in f["meaning"] for f in rep["findings"])

    forbidden = {0xE000ED24, 0xE000ED28, 0xE000ED2C, 0xE000ED30, 0xE000ED34, 0xE000ED38, 0xE000ED3C}
    assert forbidden.isdisjoint(set(backend.read_log))


def test_fault_decode_cortex_m0_without_vtor_and_m23_and_explicit_core(tmp_path: Path) -> None:
    psp = 0x20000800
    snap = tmp_path / "m0_no_vtor.json"
    snap.write_text(
        json.dumps({
            "core_regs": {"PC": "0x08000080", "LR": "0xFFFFFFFD", "PSP": hex(psp), "SP": "0x20001000"},
            "memory": {
                "0xE000ED00": "0x410CC200",  # Cortex-M0 (partno 0xC20)
                "0xE000ED04": "0x00000003",  # ICSR VECTACTIVE=3
                hex(psp + 0): "0x0", hex(psp + 4): "0x0", hex(psp + 8): "0x0", hex(psp + 12): "0x0",
                hex(psp + 16): "0x0", hex(psp + 20): "0x08000301", hex(psp + 24): "0x08000320", hex(psp + 28): "0x01000000",
            },
        }),
        encoding="utf-8",
    )
    rep_m0 = decode_cortex_m_fault(RecordingMockBackend(snap))
    assert rep_m0["core_arch"] == "cortex-m0"
    assert rep_m0["has_configurable_fault_regs"] is False
    assert rep_m0["vtor"] is None
    assert rep_m0["fault_pc"] == "0x08000320"
    assert rep_m0["has_fault"] is True

    # Cortex-M23 auto-detection
    snap_m23 = tmp_path / "m23.json"
    snap_m23.write_text(
        json.dumps({
            "core_regs": {"PC": "0x08000100", "LR": "0x08000050", "SP": "0x20001000"},
            "memory": {"0xE000ED00": "0x410FD200", "0xE000ED04": "0x00000000"},
        }),
        encoding="utf-8",
    )
    b23 = RecordingMockBackend(snap_m23)
    rep_m23 = decode_cortex_m_fault(b23)
    assert rep_m23["core_arch"] == "cortex-m23"
    assert rep_m23["has_configurable_fault_regs"] is False
    assert rep_m23["has_fault"] is False
    assert 0xE000ED28 not in b23.read_log

    # Explicit core override skips CPUID requirement
    snap_no_cpuid = tmp_path / "m0_override.json"
    snap_no_cpuid.write_text(
        json.dumps({
            "core_regs": {"PC": "0x08000100", "LR": "0xFFFFFFF9", "MSP": hex(psp)},
            "memory": {"0xE000ED04": "0x00000003"},
        }),
        encoding="utf-8",
    )
    rep_ov = decode_cortex_m_fault(RecordingMockBackend(snap_no_cpuid), core="cortex-m0+")
    assert rep_ov["core_arch"] == "cortex-m0+"
    assert rep_ov["has_configurable_fault_regs"] is False
    assert rep_ov["has_fault"] is True


@pytest.mark.parametrize(
    ("cpuid_hex", "expected_arch"),
    [
        ("0x412FC231", "cortex-m3"),
        ("0x410FC241", "cortex-m4"),
        ("0x411FC272", "cortex-m7"),
        ("0x410FD210", "cortex-m33"),
    ],
)
def test_fault_decode_configurable_cores(tmp_path: Path, cpuid_hex: str, expected_arch: str) -> None:
    snap = tmp_path / f"{expected_arch}.json"
    snap.write_text(
        json.dumps({
            "core_regs": {"PC": "0x08000240", "LR": "0x08000100", "SP": "0x2001FFE0"},
            "memory": {
                "0xE000ED00": cpuid_hex,
                "0xE000ED04": "0x00000003",
                "0xE000ED08": "0x08000000",
                "0xE000ED24": "0x00070000",
                "0xE000ED28": "0x02000000",  # DIVBYZERO
                "0xE000ED2C": "0x40000000",  # FORCED
                "0xE000ED30": "0x0",
                "0xE000ED34": "0x0",
                "0xE000ED38": "0x0",
                "0xE000ED3C": "0x0",
            },
        }),
        encoding="utf-8",
    )
    rep = decode_cortex_m_fault(MockBackend(snap))
    assert rep["core_arch"] == expected_arch
    assert rep["has_configurable_fault_regs"] is True
    assert rep["scb"]["CPUID"] == cpuid_hex
    assert rep["has_fault"] is True
    assert {"DIVBYZERO", "FORCED"} <= {f["flag"] for f in rep["findings"]}


# ---------------------------------------------------------------------------
# 2. cubemx.py: multi-dir golden base .ioc, diff_ioc, KO detection & rollback
# ---------------------------------------------------------------------------


def test_find_golden_base_ioc_primary_and_fallback_f1_f4_g4_h7(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = tmp_path / "targets" / "stm32" / "base-ioc"
    fallback = tmp_path / "templates" / "base-ioc"
    primary.mkdir(parents=True)
    fallback.mkdir(parents=True)

    for fname in (
        "STM32F103C8T6_HSE8_72MHz_CMake.ioc",
        "STM32G431CBU6_HSE8_170MHz_CMake.ioc",
        "STM32H743VIT6_HSE25_480MHz_CMake.ioc",
        "STM32F407ZET6_HSE8_168MHz_CMake.ioc",
    ):
        (primary / fname).write_text("Mcu.Name=dummy\n", encoding="utf-8")
    (fallback / "STM32F407ZET6_HSE8_168MHz_CMake.ioc").write_text("Mcu.Name=fallback\n", encoding="utf-8")
    (fallback / "STM32F407ZET6_HSE25_168MHz_CMake.ioc").write_text("Mcu.Name=fallback25\n", encoding="utf-8")

    monkeypatch.setattr(cubemx, "_repo_base_ioc_dirs", lambda: [primary, fallback])

    # Primary preferred over fallback when both match
    hit_f4_8 = find_golden_base_ioc("STM32F407ZET6", 8.0, 168.0)
    assert hit_f4_8 == (primary / "STM32F407ZET6_HSE8_168MHz_CMake.ioc").resolve()

    # Fallback matched when only fallback has HSE25
    hit_f4_25 = find_golden_base_ioc("STM32F407ZET6", 25.0, 168.0)
    assert hit_f4_25 == (fallback / "STM32F407ZET6_HSE25_168MHz_CMake.ioc").resolve()

    # F1 / G4 / H7 matching by chip prefix + HSE + SYSCLK
    assert find_golden_base_ioc("STM32F103C8", 8.0, 72.0) == (primary / "STM32F103C8T6_HSE8_72MHz_CMake.ioc").resolve()
    assert find_golden_base_ioc("STM32G431RB", 8.0, 170.0) == (primary / "STM32G431CBU6_HSE8_170MHz_CMake.ioc").resolve()
    assert find_golden_base_ioc("STM32H743ZI", 25.0, 480.0) == (primary / "STM32H743VIT6_HSE25_480MHz_CMake.ioc").resolve()


def test_diff_ioc_and_output_error_checker(tmp_path: Path) -> None:
    ioc_a = tmp_path / "before.ioc"
    ioc_b = tmp_path / "after.ioc"
    ioc_a.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZETx",
            "ProjectManager.TargetToolchain=MDK-ARM V5.32",
            "RCC.HSE_VALUE=8000000",
            "RCC.SYSCLKFreq_VALUE=84000000",
            "Mcu.IPNb=2",
            "Mcu.IP0=RCC",
            "Mcu.IP1=SPI1",
            "PA13.Signal=SYS_JTMS-SWDIO",
            "PA14.Signal=SYS_JTCK-SWCLK",
            "PB0.Signal=GPIO_Output",
            "PB0.GPIO_Label=OLD_LED",
            "PC1.Signal=GPIO_Input",
        ]),
        encoding="utf-8",
    )
    ioc_b.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZETx",
            "ProjectManager.TargetToolchain=CMake",
            "RCC.HSE_VALUE=8000000",
            "RCC.SYSCLKFreq_VALUE=168000000",
            "Mcu.IPNb=2",
            "Mcu.IP0=RCC",
            "Mcu.IP1=USART1",
            "PA13.Signal=SYS_JTMS-SWDIO",
            "PA14.Signal=SYS_JTCK-SWCLK",
            "PB0.Signal=TIM3_CH3",
            "PB0.GPIO_Label=PWM_OUT",
            "PA9.Signal=USART1_TX",
        ]),
        encoding="utf-8",
    )

    pa, pb = parse_ioc(ioc_a), parse_ioc(ioc_b)
    assert diff_ioc(pa, pa)["has_changes"] is False

    d = diff_ioc(pa, pb)
    assert d["has_changes"] is True
    assert d["toolchain"] == {"before": "MDK-ARM V5.32", "after": "CMake"}
    assert d["clock"]["sysclk_mhz"] == {"before": 84.0, "after": 168.0}
    assert d["enabled_ips"] == {"added": ["USART1"], "removed": ["SPI1"]}
    assert [p["pin"] for p in d["pins"]["added"]] == ["PA9"]
    assert [p["pin"] for p in d["pins"]["removed"]] == ["PC1"]
    assert len(d["pins"]["changed"]) == 1
    assert d["pins"]["changed"][0]["pin"] == "PB0"
    assert d["pins"]["changed"][0]["changes"]["signal"] == {"before": "GPIO_Output", "after": "TIM3_CH3"}
    assert d["pins"]["changed"][0]["changes"]["label"] == {"before": "OLD_LED", "after": "PWM_OUT"}

    # check_cubemx_output_errors
    assert check_cubemx_output_errors("config load ok\nproject generate OK\n", "") == []
    assert check_cubemx_output_errors("set pin PA9 USART1_TX : KO\n", "") == ["set pin PA9 USART1_TX : KO"]
    errs = check_cubemx_output_errors(
        "Cannot load project.ioc\nError: invalid pin\n",
        "java.lang.RuntimeException: boom\nGeneration FAILED\n",
    )
    assert len(errs) == 4


def test_apply_cubemx_spec_backup_restore_on_ko_and_diff_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_path = tmp_path / "hardware_spec.json"
    spec_path.write_text(
        json.dumps({
            "project": "demo_app",
            "mcu": "STM32F407ZET6",
            "clock": {"hse_mhz": 8.0, "target_sysclk_mhz": 168.0},
            "pins": [
                {"pin": "PA13", "signal": "SYS_JTMS-SWDIO"},
                {"pin": "PA14", "signal": "SYS_JTCK-SWCLK"},
                {"pin": "PG2", "signal": "GPIO_Output", "label": "LED_RUN"},
            ],
        }),
        encoding="utf-8",
    )
    out_dir = tmp_path / "proj"
    out_dir.mkdir()
    out_ioc = out_dir / "demo_app.ioc"
    original_ioc_text = "\n".join([
        "Mcu.UserName=STM32F407ZETx",
        "ProjectManager.TargetToolchain=MDK-ARM",
        "RCC.HSE_VALUE=8000000",
        "RCC.SYSCLKFreq_VALUE=168000000",
        "PA13.Signal=SYS_JTMS-SWDIO",
        "PA14.Signal=SYS_JTCK-SWCLK",
    ]) + "\n"
    out_ioc.write_text(original_ioc_text, encoding="utf-8")

    fake_exe = tmp_path / "STM32CubeMX.exe"
    fake_exe.write_text("", encoding="utf-8")

    # 1) Simulate rc=0 with KO in stdout while CubeMX corrupts output .ioc -> must restore .bak
    def fake_run_ko(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_ioc.write_text("CORRUPTED=1\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="set pin PG2 GPIO_Output : KO\n", stderr="")

    monkeypatch.setattr(cubemx.subprocess, "run", fake_run_ko)
    with pytest.raises(RuntimeError, match="KO"):
        apply_cubemx_spec(spec_path, out_dir, execute=True, cubemx_exe=str(fake_exe))

    assert out_ioc.read_text(encoding="utf-8") == original_ioc_text
    assert not out_ioc.with_name("demo_app.ioc.bak").exists()

    # 2) Simulate successful CubeMX regeneration -> .bak cleaned, ioc_diff reported
    updated_ioc_text = "\n".join([
        "Mcu.UserName=STM32F407ZETx",
        "ProjectManager.TargetToolchain=CMake",
        "RCC.HSE_VALUE=8000000",
        "RCC.SYSCLKFreq_VALUE=168000000",
        "PA13.Signal=SYS_JTMS-SWDIO",
        "PA14.Signal=SYS_JTCK-SWCLK",
        "PG2.Signal=GPIO_Output",
        "PG2.GPIO_Label=LED_RUN",
    ]) + "\n"

    def fake_run_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        out_ioc.write_text(updated_ioc_text, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="config saveas OK\nproject generate OK\n", stderr="")

    monkeypatch.setattr(cubemx.subprocess, "run", fake_run_ok)
    rep = apply_cubemx_spec(spec_path, out_dir, execute=True, cubemx_exe=str(fake_exe), diff=True)
    assert rep["executed"] is True
    assert not out_ioc.with_name("demo_app.ioc.bak").exists()
    assert rep["post_audit"]["errors"] == 0
    assert rep["ioc_diff"]["has_changes"] is True
    assert rep["ioc_diff"]["toolchain"] == {"before": "MDK-ARM", "after": "CMake"}
    assert [p["pin"] for p in rep["ioc_diff"]["pins"]["added"]] == ["PG2"]


# ---------------------------------------------------------------------------
# 3. arch_check.py: SAFE001, MEM001, LOOP001, and run_cppcheck
# ---------------------------------------------------------------------------


def test_arch_check_safety_rules_and_false_positive_guards(tmp_path: Path) -> None:
    (tmp_path / "driver").mkdir()
    (tmp_path / "application" / "core").mkdir(parents=True)
    (tmp_path / "task").mkdir()

    # Driver with SAFE001, MEM001, LOOP001 + safe constructs that MUST NOT trigger
    (tmp_path / "driver" / "drv_uart.c").write_text(
        "\n".join([
            "#include <stdbool.h>",
            "void Drv_Uart_Bad(char *dst, const char *src, volatile unsigned *sr) {",
            '    /* strcpy(dst, src); malloc(16); while (*sr == 0); */',
            '    const char *msg = "sprintf(dst, src) while (*sr == 0); free(dst);";',
            "    (void)msg;",
            "    strcpy(dst, src);",
            "    void *buf = malloc(32);",
            "    free(buf);",
            "    while (*sr & 1U);",
            "    while ((*sr & 2U) == 0U) {}",
            "    while (1) {}",
            "    while (true);",
            "    unsigned limit = 1000U;",
            "    while ((*sr & 4U) == 0U) {",
            "        if (--limit == 0U) { return; }",
            "    }",
            "    do {",
            "        limit++;",
            "    } while (*sr & 8U);",
            "}",
        ]),
        encoding="utf-8",
    )

    # application/core with MEM001 + SAFE001
    (tmp_path / "application" / "core" / "algo.c").write_text(
        "\n".join([
            "void Algo_Step(char *out) {",
            '    sprintf(out, "%d", 1);',
            "    void *p = calloc(4, 8);",
            "    p = realloc(p, 64);",
            "    (void)p;",
            "}",
        ]),
        encoding="utf-8",
    )

    # task layer: bounded snprintf + malloc + while(flag); should NOT trigger SAFE001/MEM001/LOOP001
    (tmp_path / "task" / "task_main.c").write_text(
        "\n".join([
            "void Task_Run(char *out, volatile unsigned *flag) {",
            '    snprintf(out, 16, "%s", "ok");',
            "    void *p = malloc(16);",
            "    (void)p;",
            "    while (*flag);",
            "}",
        ]),
        encoding="utf-8",
    )

    rep = scan_architecture(tmp_path)
    issues = rep["issues"]
    by_code: dict[str, list[dict[str, Any]]] = {}
    for it in issues:
        by_code.setdefault(it["code"], []).append(it)

    # SAFE001: strcpy in driver + sprintf in application/core (2 errors)
    assert len(by_code.get("SAFE001", [])) == 2
    assert all(i["level"] == "E" for i in by_code["SAFE001"])

    # MEM001: malloc + free in driver, calloc + realloc in application/core (4 warnings); none in task
    assert len(by_code.get("MEM001", [])) == 4
    assert all(i["level"] == "W" for i in by_code["MEM001"])
    assert all("task_main.c" not in i["path"] for i in by_code["MEM001"])

    # LOOP001: two bare polling loops in driver; while(1), while(true), bounded while, do-while, task excluded
    assert len(by_code.get("LOOP001", [])) == 2
    assert all(i["level"] == "W" for i in by_code["LOOP001"])
    assert all(i["path"] == "driver/drv_uart.c" for i in by_code["LOOP001"])


def test_run_cppcheck_missing_and_xml_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arch_check.shutil, "which", lambda name: None)
    missing = run_cppcheck(tmp_path)
    assert missing == {"available": False, "issues": []}

    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
<results version="2">
  <cppcheck version="2.13"/>
  <errors>
    <error id="uninitvar" severity="warning" msg="Uninitialized variable: x" verbose="Uninitialized variable: x">
      <location file="driver/foo.c" line="14" column="9"/>
    </error>
  </errors>
</results>
"""

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=sample_xml)

    monkeypatch.setattr(arch_check.shutil, "which", lambda name: "/usr/bin/cppcheck" if name == "cppcheck" else None)
    monkeypatch.setattr(arch_check.subprocess, "run", fake_run)

    res = run_cppcheck(tmp_path)
    assert res["available"] is True
    assert len(res["issues"]) == 1
    assert res["issues"][0]["id"] == "uninitvar"
    assert res["issues"][0]["severity"] == "warning"
    assert res["issues"][0]["file"] == "driver/foo.c"
    assert res["issues"][0]["line"] == 14


# ---------------------------------------------------------------------------
# 4. size_gate.py: ELF32 parser, .su stack parser, and evaluate_size_gate
# ---------------------------------------------------------------------------


def test_parse_elf32_sizes_and_invalid_elf(tmp_path: Path) -> None:
    elf_bytes = build_synthetic_elf32([
        (".isr_vector", SHT_PROGBITS, SHF_ALLOC, 0x08000000, 392),
        (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000188, 12000),
        (".rodata", SHT_PROGBITS, SHF_ALLOC, 0x08003068, 1024),
        (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 256),
        (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000100, 4096),
        (".debug_info", SHT_PROGBITS, 0, 0x00000000, 99999),  # non-ALLOC: must ignore
    ])
    elf_path = tmp_path / "firmware.elf"
    elf_path.write_bytes(elf_bytes)

    parsed = parse_elf32_sizes(elf_path)
    assert parsed["flash_bytes"] == 392 + 12000 + 1024 + 256
    assert parsed["ram_bytes"] == 256 + 4096
    assert parsed["text_bytes"] == 392 + 12000 + 1024
    assert parsed["data_bytes"] == 256
    assert parsed["bss_bytes"] == 4096
    names = [s["name"] for s in parsed["sections"]]
    assert names == [".isr_vector", ".text", ".rodata", ".data", ".bss"]

    bad_elf = tmp_path / "not_an_elf.bin"
    bad_elf.write_bytes(b"NOT_ELF_DATA" * 10)
    with pytest.raises(ValueError, match="valid ELF"):
        parse_elf32_sizes(bad_elf)


def test_stack_usage_parser_and_size_gate_pass_and_fail(tmp_path: Path) -> None:
    elf_path = tmp_path / "app.elf"
    elf_path.write_bytes(
        build_synthetic_elf32([
            (".isr_vector", SHT_PROGBITS, SHF_ALLOC, 0x08000000, 512),
            (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000200, 90000),
            (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 1024),
            (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000400, 18000),
        ])
    )

    build_dir = tmp_path / "build"
    (build_dir / "app").mkdir(parents=True)
    (build_dir / "driver").mkdir(parents=True)
    (build_dir / "app" / "main.c.su").write_text(
        "\n".join([
            "C:/proj/application/app_entry.c:42:5:App_Tick\t128\tstatic",
            "src/application/parser.c:88:1:Parse_Frame\t640\tstatic",
            "src/application/vla.c:12:6:Bad_Vla\t64\tdynamic,bounded",
        ]),
        encoding="utf-8",
    )
    (build_dir / "driver" / "uart.c.su").write_text(
        "\n".join([f"driver/uart.c:{i}:1:Fn_{i}\t{16 + i * 4}\tstatic" for i in range(1, 12)]),
        encoding="utf-8",
    )

    entries = parse_stack_usage_dir(build_dir)
    assert len(entries) == 14
    assert entries[0]["function"] == "Parse_Frame"
    assert entries[0]["bytes"] == 640
    win_entry = next(e for e in entries if e["function"] == "App_Tick")
    assert win_entry["file"] == "C:/proj/application/app_entry.c"
    assert win_entry["line"] == 42

    # Gate fails on Flash (>85% of 100KB), RAM (>85% of 20KB), Stack (>512), and dynamic stack
    fail_rep = evaluate_size_gate(
        elf_path=elf_path,
        build_dir=build_dir,
        flash_kb=100.0,
        ram_kb=20.0,
        max_flash_pct=85.0,
        max_ram_pct=85.0,
        max_func_stack=512,
        forbid_dynamic_stack=True,
    )
    assert fail_rep["passed"] is False
    assert len(fail_rep["stack_top10"]) == 10
    codes = {v["code"] for v in fail_rep["violations"]}
    assert {"FLASH001", "RAM001", "STACK001", "STACK002"} == codes

    # Gate passes with generous budgets and dynamic stack allowed
    pass_rep = evaluate_size_gate(
        elf_path=elf_path,
        build_dir=build_dir,
        flash_kb=512.0,
        ram_kb=128.0,
        max_flash_pct=85.0,
        max_ram_pct=85.0,
        max_func_stack=1024,
        forbid_dynamic_stack=False,
    )
    assert pass_rep["passed"] is True
    assert pass_rep["violations"] == []


# ---------------------------------------------------------------------------
# 5. probes.py: USB serial classification, Win PnP / J-Link / probe-rs parsers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("vid", "pid", "desc", "expected"),
    [
        ("303A", "1001", "USB JTAG/serial debug unit", "espressif_usb_jtag"),
        ("0x303a", None, "", "espressif_usb_jtag"),
        ("1366", "0105", "J-Link CDC UART Port", "segger_jlink_cdc"),
        ("0483", "374B", "STMicroelectronics STLink Virtual COM Port", "stlink_vcp"),
        ("1A86", "7523", "USB-SERIAL CH340", "wch_ch34x"),
        ("10C4", "EA60", "Silicon Labs CP210x", "cp210x"),
        ("0403", "6001", "USB Serial Port", "ftdi"),
        (None, None, "Standard Serial over Bluetooth link (COM6)", "bluetooth"),
        ("DEAD", "BEEF", "Mystery Serial Adapter", "unknown"),
    ],
)
def test_classify_usb_serial(vid: str | None, pid: str | None, desc: str, expected: str) -> None:
    assert classify_usb_serial(vid, pid, desc) == expected


def test_probes_parsers_and_aggregate(monkeypatch: pytest.MonkeyPatch) -> None:
    pnp_json = json.dumps([
        {
            "FriendlyName": "USB-SERIAL CH340 (COM12)",
            "InstanceId": r"USB\VID_1A86&PID_7523\5&1234",
            "Manufacturer": "wch.cn",
        },
        {
            "FriendlyName": "STMicroelectronics STLink Virtual COM Port (COM3)",
            "InstanceId": r"USB\VID_0483&PID_374B&MI_02\6&9999",
            "Manufacturer": "STMicroelectronics",
        },
        {
            "FriendlyName": "Standard Serial over Bluetooth link (COM7)",
            "InstanceId": r"BTHENUM\{00001101}\7&ABCD",
            "Manufacturer": "Microsoft",
        },
    ])
    ports = _parse_windows_pnp_ports(pnp_json)
    assert [p["port"] for p in ports] == ["COM3", "COM7", "COM12"]
    assert [p["kind"] for p in ports] == ["stlink_vcp", "bluetooth", "wch_ch34x"]

    single_obj = _parse_windows_pnp_ports(
        json.dumps({"FriendlyName": "J-Link CDC UART Port (COM4)", "InstanceId": r"USB\VID_1366&PID_0105\1"})
    )
    assert len(single_obj) == 1 and single_obj[0]["kind"] == "segger_jlink_cdc"

    jlink_out = (
        "J-Link[0]: Connection: USB, Serial number: 601012345, ProductName: J-Link OB\n"
        "J-Link[1]: Connection: USB, Serial number: 59401234, ProductName: J-Link EDU Mini\n"
    )
    jlinks = _parse_jlink_emu_list(jlink_out)
    assert len(jlinks) == 2
    assert jlinks[0]["serial"] == "601012345"
    assert jlinks[1]["product"] == "J-Link EDU Mini"

    # Gracefully returns [] if J-Link not installed
    monkeypatch.setattr(probes, "find_segger_tool", lambda name, explicit=None: None)
    assert list_jlink_probes() == []

    # probe-rs parser
    pr_out = (
        "The following debug probes were found:\n"
        "[0]: STLink V2-1 -- 0483:374b:066EFF323033 (ST-LINK)\n"
    )
    pr_list = _parse_probe_rs_list(pr_out)
    assert len(pr_list) == 1
    assert pr_list[0]["vid"] == "0483" and pr_list[0]["serial"] == "066EFF323033"

    # Aggregated list_probes()
    monkeypatch.setattr(probes, "list_serial_ports", lambda: ports)
    monkeypatch.setattr(probes, "list_jlink_probes", lambda jlink_exe=None: jlinks)
    monkeypatch.setattr(probes, "_list_probe_rs_probes", lambda: pr_list)
    agg = list_probes()
    assert agg["stlink_available"] is True
    assert len(agg["serial_ports"]) == 3
    assert len(agg["jlink_probes"]) == 2
    assert len(agg["probe_rs_probes"]) == 1
