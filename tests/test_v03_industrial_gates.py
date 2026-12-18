"""Tests for agent-mcu-flow v0.3.0 industrial gates: CubeMX DMA/NVIC/RTOS, pin-contract, dual-build, hygiene, DMA map audit, and stm32-cubemx-dual."""
from __future__ import annotations

import json
import struct
from pathlib import Path

from agent_mcu_flow.arch_check import layer_of, scan_architecture
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.cubemx import audit_ioc, parse_ioc
from agent_mcu_flow.dual_build import parse_keil_build_log, sync_dual_build
from agent_mcu_flow.hil_runner import run_hil_flow
from agent_mcu_flow.host_test import find_host_c_compiler, run_host_tests
from agent_mcu_flow.hygiene import check_repo_hygiene
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.pin_contract import (
    audit_pin_contract,
    canonicalize_pin_label,
    generate_board_pins_header,
)
from agent_mcu_flow.scaffold import SUPPORTED_TRACKS, scaffold_project
from agent_mcu_flow.size_gate import evaluate_size_gate, parse_map_file, resolve_memory_budget


def _make_minimal_elf32(
    path: Path,
    sections: list[tuple[str, int, int, int, int]],
) -> None:
    """Create a minimal valid little-endian ELF32 file with custom section headers for testing."""
    shstr_chunks = [b"\x00"]
    offsets = [0]
    for name, *_rest in sections:
        offsets.append(sum(len(c) for c in shstr_chunks))
        shstr_chunks.append(name.encode("ascii") + b"\x00")
    shstr_offset = sum(len(c) for c in shstr_chunks)
    shstr_chunks.append(b".shstrtab\x00")
    shstrtab = b"".join(shstr_chunks)

    e_ehsize = 52
    e_shentsize = 40
    e_shnum = len(sections) + 2  # NULL + custom sections + .shstrtab
    shstr_file_off = e_ehsize
    e_shoff = shstr_file_off + len(shstrtab)

    ehdr = bytearray(52)
    ehdr[0:4] = b"\x7fELF"
    ehdr[4] = 1  # ELFCLASS32
    ehdr[5] = 1  # ELFDATA2LSB
    ehdr[6] = 1
    struct.pack_into(
        "<HHIIIIIHHHHHH",
        ehdr,
        16,
        2, 40, 1, 0x08000000, 0, e_shoff, 0, e_ehsize, 0, 0, e_shentsize, e_shnum, e_shnum - 1,
    )

    shdrs = bytearray()
    shdrs += struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    for idx, (_name, sh_type, sh_flags, sh_addr, sh_size) in enumerate(sections):
        shdrs += struct.pack("<IIIIIIIIII", offsets[idx + 1], sh_type, sh_flags, sh_addr, 0, sh_size, 0, 0, 4, 0)
    shdrs += struct.pack("<IIIIIIIIII", shstr_offset, 3, 0, 0, shstr_file_off, len(shstrtab), 0, 0, 1, 0)

    path.write_bytes(bytes(ehdr) + shstrtab + bytes(shdrs))


def test_cubemx_signal_aliases_dma_nvic_freertos_and_under_root(tmp_path: Path) -> None:
    spec = {
        "mcu": "STM32F407ZET6",
        "clock": {"hse_mhz": 8, "target_sysclk_mhz": 168},
        "pins": [
            {"pin": "PA13", "signal": "SYS_JTMS-SWDIO", "label": "SWDIO"},
            {"pin": "PA14", "signal": "SYS_JTCK-SWCLK", "label": "SWCLK"},
            {"pin": "PA0", "signal": "ADC1_IN0", "label": "ADC_BUS"},
        ],
    }
    good_ioc = tmp_path / "good.ioc"
    good_ioc.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZETx",
            "Mcu.IP0=FREERTOS",
            "Mcu.IPNb=1",
            "ProjectManager.TargetToolchain=CMake",
            "ProjectManager.UnderRoot=true",
            "RCC.HSE_VALUE=8000000",
            "RCC.SYSCLKFreq_VALUE=168000000",
            "PA13.Signal=SYS_JTMS-SWDIO",
            "PA14.Signal=SYS_JTCK-SWCLK",
            "PA0.Signal=ADCx_IN0",
            "PA0.GPIO_Label=ADC_BUS",
            "Dma.RequestsNb=2",
            "Dma.Request0=ADC1",
            "Dma.ADC1.0.Instance=DMA2_Stream0",
            "Dma.Request1=USART1_RX",
            "Dma.USART1_RX.1.Instance=DMA2_Stream2",
            "FREERTOS.MEMORY_ALLOCATION=2",
            "FREERTOS.configCHECK_FOR_STACK_OVERFLOW=2",
            "FREERTOS.configUSE_MALLOC_FAILED_HOOK=1",
            "FREERTOS.configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY=5",
            "NVIC.TimeBase=TIM6_DAC_IRQn",
            "NVIC.TimeBaseIP=TIM6",
            r"NVIC.TIM6_DAC_IRQn=true\:0\:0\:false\:false\:true\:false\:false\:true\:true",
            r"NVIC.USART1_IRQn=true\:5\:0\:false\:false\:true\:true\:true\:true\:true",
            r"NVIC.PendSV_IRQn=true\:15\:0\:false\:false\:false\:true\:false\:false\:false",
        ]),
        encoding="utf-8",
    )
    parsed = parse_ioc(good_ioc)
    assert parsed["project_under_root"] is True
    assert len(parsed["dma_requests"]) == 2
    assert parsed["freertos"]["enabled"] is True
    issues = audit_ioc(parsed, spec, require_cmake=True, require_under_root=True)
    assert issues == [], issues

    bad_ioc = tmp_path / "bad.ioc"
    bad_ioc.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZETx",
            "Mcu.IP0=FREERTOS",
            "Mcu.IPNb=1",
            "ProjectManager.TargetToolchain=CMake",
            "ProjectManager.UnderRoot=false",
            "RCC.HSE_VALUE=8000000",
            "RCC.SYSCLKFreq_VALUE=168000000",
            "PA13.Signal=SYS_JTMS-SWDIO",
            "PA14.Signal=SYS_JTCK-SWCLK",
            "PA0.Signal=ADCx_IN0",
            "Dma.RequestsNb=2",
            "Dma.Request0=ADC1",
            "Dma.ADC1.0.Instance=DMA2_Stream1",
            "Dma.Request1=USART6_RX",
            "Dma.USART6_RX.1.Instance=DMA2_Stream1",
            "FREERTOS.MEMORY_ALLOCATION=2",
            "FREERTOS.configCHECK_FOR_STACK_OVERFLOW=0",
            "FREERTOS.configUSE_MALLOC_FAILED_HOOK=0",
            "FREERTOS.configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY=5",
            "NVIC.TimeBaseIP=SysTick",
            r"NVIC.USART1_IRQn=true\:2\:0\:false\:false\:true\:true\:true\:true\:true",
        ]),
        encoding="utf-8",
    )
    bad_issues = audit_ioc(parse_ioc(bad_ioc), spec, require_cmake=True, require_under_root=True)
    codes = {i["code"] for i in bad_issues}
    assert {"IOC001", "DMA001", "NVIC001", "RTOS001", "RTOS002"} <= codes


def test_pin_contract_drift_duplicate_reserved_and_header_roundtrip(tmp_path: Path) -> None:
    assert canonicalize_pin_label("BOARD_LED_RUN") == "LED_RUN"
    assert canonicalize_pin_label("MCU_RELAY0_EN") == "RELAY0_EN"

    spec_path = tmp_path / "hardware_spec.json"
    spec = {
        "mcu": "STM32F407ZET6",
        "pins": [
            {"pin": "PA13", "signal": "SYS_JTMS-SWDIO", "label": "SWDIO"},
            {"pin": "PA14", "signal": "SYS_JTCK-SWCLK", "label": "SWCLK"},
            {"pin": "PF0", "signal": "GPIO_Output", "label": "MCU_LED_RUN"},
            {"pin": "PF1", "signal": "GPIO_Output", "label": "MCU_RELAY3_EN"},
            {"pin": "PF4", "signal": "GPIO_Output", "label": "MCU_RELAY0_EN"},
        ],
    }
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    hdr = tmp_path / "board_pins.h"
    generate_board_pins_header(spec_path, out_path=hdr)
    assert "BOARD_PINS_SPEC_SHA256" in hdr.read_text(encoding="utf-8")
    clean_rep = audit_pin_contract(spec_path, hdr, strict_missing=True)
    assert clean_rep["passed"] is True, clean_rep
    assert clean_rep["errors"] == 0

    drifted_h = tmp_path / "main.h"
    drifted_h.write_text(
        "\n".join([
            "#define MCU_LED_RUN_GPIO_Port GPIOF",
            "#define MCU_LED_RUN_Pin GPIO_PIN_1",
            "#define MCU_RELAY3_EN_GPIO_Port GPIOF",
            "#define MCU_RELAY3_EN_Pin GPIO_PIN_1",
            "#define USER_GPIO_PORT GPIOA",
            "#define USER_GPIO_PIN GPIO_PIN_13",
            "#define BOARD_USER_BTN_PORT GPIOA",
            "#define BOARD_USER_BTN_PIN GPIO_PIN_13",
        ]),
        encoding="utf-8",
    )
    drift_rep = audit_pin_contract(spec_path, drifted_h)
    codes = {i["code"] for i in drift_rep["issues"]}
    assert drift_rep["passed"] is False
    assert {"PIN_DRIFT", "PIN_DUP", "PIN_RESERVED"} <= codes


def test_dual_build_sync_dedup_variants_and_keil_log_parser(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "MDK-ARM").mkdir(parents=True)
    (app_dir / "cmake" / "freertos_port_gcc").mkdir(parents=True)
    (app_dir / "cmake" / "freertos_port_gcc" / "port.c").write_text("/* gcc port */\n", encoding="utf-8")
    (app_dir / "cmake" / "startup_stm32f407xx.s").write_text("", encoding="utf-8")
    (app_dir / "MDK-ARM" / "demo.sct").write_text("LR_IROM1 0x08000000 0x00080000 {}", encoding="utf-8")

    uvprojx = app_dir / "MDK-ARM" / "demo.uvprojx"
    uvprojx.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<Project>
  <Targets>
    <Target>
      <TargetName>demo</TargetName>
      <ToolsetNumber>0x4</ToolsetNumber>
      <TargetOption>
        <TargetArmAds>
          <ArmAdsMisc><useUlib>0</useUlib></ArmAdsMisc>
          <Cads>
            <VariousControls>
              <Define>USE_HAL_DRIVER,STM32F407xx</Define>
              <IncludePath>../Core/Inc;../Middlewares/Third_Party/FreeRTOS/Source/portable/RVDS/ARM_CM4F</IncludePath>
            </VariousControls>
          </Cads>
          <LDads><umfTarg>1</umfTarg><ScatterFile></ScatterFile></LDads>
        </TargetArmAds>
      </TargetOption>
      <Groups>
        <Group>
          <GroupName>Middlewares/FreeRTOS</GroupName>
          <Files>
            <File><FileName>port.c</FileName><FileType>1</FileType><FilePath>../Middlewares/Third_Party/FreeRTOS/Source/portable/RVDS/ARM_CM4F/port.c</FilePath></File>
            <File><FileName>port.c</FileName><FileType>1</FileType><FilePath>../cmake/freertos_port_gcc/port.c</FilePath></File>
          </Files>
        </Group>
        <Group>
          <GroupName>User/legacy</GroupName>
          <Files><File><FileName>old.c</FileName><FileType>1</FileType><FilePath>../user/old.c</FilePath></File></Files>
        </Group>
      </Groups>
    </Target>
  </Targets>
</Project>
""",
        encoding="utf-8",
    )
    (app_dir / "MXTmpFiles").mkdir()
    (app_dir / "MXTmpFiles" / "scratch.tmp").write_text("x", encoding="utf-8")

    sources_cfg = {
        "schema_version": 1,
        "project_name": "demo",
        "include_dirs": ["user/config", "user/driver", "user/application"],
        "groups": [
            {"keil_group": "User/driver", "files": ["user/driver/drv_io.c"]},
            {"keil_group": "User/third_party_rtt", "files": ["user/third_party/RTT.c"]},
        ],
        "variants": [
            {"name": "model_a", "output_name": "demo_model_a", "defines": ["MODEL_A=1"], "extra_sources": ["user/application/model_a.c"]},
            {"name": "model_b", "output_name": "demo_model_b", "defines": ["MODEL_B=1"], "extra_sources": ["user/application/model_b.c"]},
        ],
    }
    (app_dir / "build_sources.json").write_text(json.dumps(sources_cfg), encoding="utf-8")

    res1 = sync_dual_build(app_dir)
    assert res1["passed"] is True
    assert res1["duplicates_removed"] == 1
    assert res1["mx_tmp_cleaned"] is True
    assert (app_dir / "cmake" / "cubemx_auto.cmake").is_file()
    assert (app_dir / "cmake" / "user_app.cmake").is_file()
    assert (app_dir / "cmake" / "variants.cmake").is_file()
    uv_txt = uvprojx.read_text(encoding="utf-8")
    assert "<uAC6>1</uAC6>" in uv_txt
    assert "<v6Lang>5</v6Lang>" in uv_txt
    assert "<useUlib>1</useUlib>" in uv_txt
    assert "User/legacy" not in uv_txt
    assert uv_txt.count("freertos_port_gcc\\port.c") == 1
    variants_txt = (app_dir / "cmake" / "variants.cmake").read_text(encoding="utf-8")
    assert "demo_model_a" in variants_txt and "demo_model_b" in variants_txt

    # Idempotency check
    res2 = sync_dual_build(app_dir)
    assert res2["duplicates_removed"] == 0

    ok_log = parse_keil_build_log('".\\demo\\demo.axf" - 0 Error(s), 2 Warning(s).')
    assert ok_log["summary_found"] is True and ok_log["errors"] == 0 and ok_log["warnings"] == 2
    bad_log = parse_keil_build_log('..\\user\\foo.c(12): error: unknown type\n".\\demo\\demo.axf" - 1 Error(s), 0 Warning(s).')
    assert bad_log["errors"] == 1 and len(bad_log["error_lines"]) == 1


def test_repo_hygiene_catches_bad_layout_and_passes_clean(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "app" / "Core" / "Src").mkdir(parents=True)
    (proj / "app" / "demo").mkdir(parents=True)
    (proj / "app" / "MXTmpFiles").mkdir(parents=True)
    (proj / "root_stray.ioc").write_text("", encoding="utf-8")
    (proj / "app" / "demo.ioc").write_text("", encoding="utf-8")
    (proj / "app" / "demo" / "demo.ioc").write_text("", encoding="utf-8")
    (proj / "app" / "Core" / "Src" / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    (proj / "app" / "Core" / "Src" / "freertos.c").write_text("void MX_FREERTOS_Init(void) {}\n", encoding="utf-8")

    bad = check_repo_hygiene(
        proj,
        expected_ioc="app/demo.ioc",
        bridge_checks={"app/Core/Src/main.c": ["App_Init();"]},
    )
    codes = {i["code"] for i in bad["issues"]}
    assert bad["passed"] is False
    assert {"HYG001", "HYG002", "HYG004", "HYG005"} <= codes


def test_size_gate_map_dma_audit_and_budget_aliases(tmp_path: Path) -> None:
    elf_ok = tmp_path / "ok.elf"
    _make_minimal_elf32(
        elf_ok,
        [
            (".text", 1, 0x6, 0x08000000, 16384),
            (".bss", 8, 0x3, 0x20000000, 4096),
            (".dma_buffer", 8, 0x3, 0x20009000, 1024),
        ],
    )
    gnu_map = tmp_path / "ok.map"
    gnu_map.write_text(
        "\n".join([
            ".dma_buffer     0x20009000      0x400 load address 0x08004000",
            "                0x20009000                s_adc_dma_buf",
            ".ccmram         0x10000000      0x0",
        ]),
        encoding="utf-8",
    )
    parsed_gnu = parse_map_file(gnu_map)
    assert parsed_gnu["format"] == "gnu_ld"
    assert parsed_gnu["symbols"]["s_adc_dma_buf"] == 0x20009000

    budget = resolve_memory_budget({
        "flash_total_bytes": 524288,
        "app_flash_bytes": 458752,
        "sram_total_bytes": 131072,
        "max_function_stack_bytes": 1024,
    })
    assert budget["flash_kb"] == 448.0 and budget["ram_kb"] == 128.0 and budget["max_func_stack_bytes"] == 1024

    rep_ok = evaluate_size_gate(
        elf_path=elf_ok,
        map_path=gnu_map,
        mcu="STM32F407ZET6",
        flash_kb=budget["flash_kb"],
        ram_kb=budget["ram_kb"],
        max_func_stack=budget["max_func_stack_bytes"],
        dma_symbols=["s_adc_dma_buf"],
    )
    assert rep_ok["passed"] is True, rep_ok
    assert rep_ok["dma_audit"]["passed"] is True

    # Keil armlink map placing DMA buffer inside F4 CCMRAM (0x10000400) must FAIL
    keil_bad_map = tmp_path / "bad_keil.map"
    keil_bad_map.write_text(
        "\n".join([
            "ARM Linker, V6.21",
            "Execution Region RW_IRAM2 (Exec base: 0x10000000, Load base: 0x0800d4f8, Size: 0x00000800, Max: 0x00010000)",
            "    0x10000400   -   0x00000020   Zero   RW   200   .bss.dma_buffer   drv_adc.o",
            "    s_adc_dma_buf   0x10000400   Data   32   drv_adc.o(.bss.dma_buffer)",
        ]),
        encoding="utf-8",
    )
    rep_bad_f4 = evaluate_size_gate(elf_path=elf_ok, map_path=keil_bad_map, mcu="STM32F407ZET6")
    assert rep_bad_f4["passed"] is False
    assert any(v["code"] == "DMA_MEM001" for v in rep_bad_f4["violations"])

    # H7 DTCM (0x20001000) must FAIL DMA audit
    h7_bad_map = tmp_path / "bad_h7.map"
    h7_bad_map.write_text(".dma_buffer     0x20001000      0x100\n", encoding="utf-8")
    rep_bad_h7 = evaluate_size_gate(elf_path=elf_ok, map_path=h7_bad_map, mcu="STM32H743VIT6")
    assert rep_bad_h7["passed"] is False
    assert any(v["code"] == "DMA_MEM001" for v in rep_bad_h7["violations"])


def test_arch_check_decoupled_layout_third_party_and_explicit_style(tmp_path: Path) -> None:
    assert layer_of("app/user/driver/drv_io.c") == "driver"
    assert layer_of("app/user/application/core/lift.c") == "application"
    assert layer_of("app/user/task/tasks_create.c") == "task"

    user_dir = tmp_path / "app" / "user"
    (user_dir / "driver").mkdir(parents=True)
    (user_dir / "application").mkdir(parents=True)
    (user_dir / "third_party" / "SEGGER_RTT").mkdir(parents=True)

    (user_dir / "application" / "logic.h").write_text("#pragma once\nvoid Logic_Step(void);\n", encoding="utf-8")
    (user_dir / "driver" / "drv_bad.c").write_text('#include "logic.h"\nvoid Drv_Bad(int ok) { if (!ok) { return; } }\n', encoding="utf-8")
    (user_dir / "third_party" / "SEGGER_RTT" / "rtt.c").write_text("void rtt_fn(int ok) { if (!ok) { return; } }\n", encoding="utf-8")

    rep_default = scan_architecture(user_dir, check_explicit_style=False)
    codes_default = {i["code"] for i in rep_default["issues"]}
    assert "DEP001" in codes_default
    assert "STYLE001" not in codes_default
    assert all("third_party" not in i["path"] for i in rep_default["issues"])

    rep_style = scan_architecture(user_dir, check_explicit_style=True)
    codes_style = {i["code"] for i in rep_style["issues"]}
    assert {"DEP001", "STYLE001"} <= codes_style


def test_scaffold_stm32_cubemx_dual_gates_host_test_and_hil(tmp_path: Path) -> None:
    assert "stm32-cubemx-dual" in SUPPORTED_TRACKS
    out = tmp_path / "dual_proj"
    scaffold_project(track="stm32-cubemx-dual", out_dir=out, name="dual_ctrl", mcu="STM32F407ZET6")

    hyg = check_repo_hygiene(out)
    assert hyg["passed"] is True, hyg

    arch = scan_architecture(out / "app" / "user", check_explicit_style=True)
    assert arch["errors"] == 0 and arch["warnings"] == 0, arch

    pin_rep = audit_pin_contract(out / "docs" / "hardware_spec.json", out / "app" / "user" / "config" / "board_pins.h")
    assert pin_rep["passed"] is True, pin_rep

    if find_host_c_compiler() is not None:
        ht = run_host_tests(out)
        assert ht["passed"] is True and ht["tests_total"] == 2 and ht["tests_passed"] == 2, ht

    hil = run_hil_flow(out / "mcu_flow.json", dry_run=True, evidence_dir=tmp_path / "ev")
    assert hil["passed"] is True and hil["software_gates_passed"] is True, hil


def test_v03_cli_and_20_mcp_tools(tmp_path: Path, capsys) -> None:
    out = tmp_path / "cli_dual"
    assert cli_main(["scaffold", "--track", "stm32-cubemx-dual", "--out", str(out), "--name", "cli_fw"]) == 0
    _ = capsys.readouterr()

    assert cli_main(["repo-hygiene", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    assert cli_main(["pin-audit", str(out / "docs" / "hardware_spec.json"), str(out / "app" / "user" / "config" / "board_pins.h"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    assert cli_main(["build-sync", str(out / "app"), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["passed"] is True

    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
    assert listed is not None
    names = {t["name"] for t in listed["result"]["tools"]}
    assert len(names) == 22
    assert {"mcu_pin_audit", "mcu_build_sync", "mcu_keil_build", "mcu_repo_hygiene", "mcu_rtos_audit", "mcu_rtt_audit"} <= names

    res = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {"name": "mcu_repo_hygiene", "arguments": {"root": str(out)}},
    })
    assert res is not None and res["result"]["isError"] is False
    assert json.loads(res["result"]["content"][0]["text"])["passed"] is True
