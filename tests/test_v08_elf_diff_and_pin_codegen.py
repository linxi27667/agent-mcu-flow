"""Unit tests for agent-mcu-flow v0.8.0: ELF32/.map/stack regression diff (elf-diff) & pin-codegen."""
from __future__ import annotations

import argparse
import json
import re
import struct
from pathlib import Path

import pytest

from agent_mcu_flow import __version__
from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.elf_diff import (
    SHT_STRTAB,
    SHT_SYMTAB,
    STB_GLOBAL,
    STB_LOCAL,
    STT_FUNC,
    STT_OBJECT,
    diff_elf_builds,
    parse_elf32_symbols,
    parse_map_footprint,
    render_elf_diff_markdown,
)
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.pin_contract import codegen_board_pins
from agent_mcu_flow.size_gate import SHF_ALLOC, SHF_EXECINSTR, SHF_WRITE, SHT_NOBITS, SHT_PROGBITS

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_synthetic_elf32(
    path: Path,
    *,
    sections: list[tuple[str, int, int, int, int]],
    symbols: list[tuple[str, int, int, int, int, int]],
) -> Path:
    """Build a valid minimal ELF32 little-endian image containing section headers and SHT_SYMTAB."""
    # sections: list of (name, sh_type, sh_flags, sh_addr, sh_size)
    # symbols: list of (name, st_value, st_size, bind, sym_type, sec_index_1based)
    shstr_chunks = [b"\x00"]
    shstr_offsets: dict[str, int] = {}

    def _add_shstr(name: str) -> int:
        if name not in shstr_offsets:
            shstr_offsets[name] = sum(len(c) for c in shstr_chunks)
            shstr_chunks.append(name.encode("utf-8") + b"\x00")
        return shstr_offsets[name]

    strtab_chunks = [b"\x00"]
    strtab_offsets: dict[str, int] = {}

    def _add_str(name: str) -> int:
        if name not in strtab_offsets:
            strtab_offsets[name] = sum(len(c) for c in strtab_chunks)
            strtab_chunks.append(name.encode("utf-8") + b"\x00")
        return strtab_offsets[name]

    for sname, *_ in sections:
        _add_shstr(sname)
    _add_shstr(".symtab")
    _add_shstr(".strtab")
    _add_shstr(".shstrtab")

    sym_bytes = bytearray(struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0))  # STN_UNDEF
    for sym_name, st_value, st_size, bind, stype, shndx in symbols:
        st_name = _add_str(sym_name)
        st_info = ((bind & 0x0F) << 4) | (stype & 0x0F)
        sym_bytes.extend(struct.pack("<IIIBBH", st_name, st_value, st_size, st_info, 0, shndx))

    strtab_bytes = b"".join(strtab_chunks)
    shstrtab_bytes = b"".join(shstr_chunks)

    ehdr_size = 52
    payload = bytearray()
    sec_offsets: list[int] = []
    for _sname, sh_type, _sh_flags, _sh_addr, sh_size in sections:
        if sh_type == SHT_NOBITS:
            sec_offsets.append(ehdr_size + len(payload))
        else:
            sec_offsets.append(ehdr_size + len(payload))
            payload.extend(b"\x00" * min(sh_size, 16))

    symtab_off = ehdr_size + len(payload)
    payload.extend(sym_bytes)
    strtab_off = ehdr_size + len(payload)
    payload.extend(strtab_bytes)
    shstrtab_off = ehdr_size + len(payload)
    payload.extend(shstrtab_bytes)

    e_shoff = ehdr_size + len(payload)
    symtab_idx = 1 + len(sections)
    strtab_idx = symtab_idx + 1
    shstrtab_idx = strtab_idx + 1
    e_shnum = shstrtab_idx + 1

    shdrs = bytearray()
    shdrs.extend(struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))  # SHT_NULL
    for idx, (sname, sh_type, sh_flags, sh_addr, sh_size) in enumerate(sections):
        shdrs.extend(struct.pack(
            "<IIIIIIIIII",
            shstr_offsets[sname],
            sh_type,
            sh_flags,
            sh_addr,
            sec_offsets[idx],
            sh_size,
            0,
            0,
            4,
            0,
        ))
    # .symtab
    shdrs.extend(struct.pack(
        "<IIIIIIIIII",
        shstr_offsets[".symtab"],
        SHT_SYMTAB,
        0,
        0,
        symtab_off,
        len(sym_bytes),
        strtab_idx,
        1,
        4,
        16,
    ))
    # .strtab
    shdrs.extend(struct.pack(
        "<IIIIIIIIII",
        shstr_offsets[".strtab"],
        SHT_STRTAB,
        0,
        0,
        strtab_off,
        len(strtab_bytes),
        0,
        0,
        1,
        0,
    ))
    # .shstrtab
    shdrs.extend(struct.pack(
        "<IIIIIIIIII",
        shstr_offsets[".shstrtab"],
        SHT_STRTAB,
        0,
        0,
        shstrtab_off,
        len(shstrtab_bytes),
        0,
        0,
        1,
        0,
    ))

    e_ident = b"\x7fELF\x01\x01\x01" + b"\x00" * 9
    ehdr = e_ident + struct.pack(
        "<HHIIIIIHHHHHH",
        2,          # ET_EXEC
        40,         # EM_ARM
        1,          # EV_CURRENT
        0x08000000, # e_entry
        0,          # e_phoff
        e_shoff,    # e_shoff
        0,          # e_flags
        ehdr_size,  # e_ehsize
        0,          # e_phentsize
        0,          # e_phnum
        40,         # e_shentsize
        e_shnum,    # e_shnum
        shstrtab_idx,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(ehdr + bytes(payload) + bytes(shdrs))
    return path


def test_v08_elf32_symbol_diff_and_budget_gates(tmp_path: Path) -> None:
    base_elf = _build_synthetic_elf32(
        tmp_path / "base.elf",
        sections=[
            (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 12000),
            (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 256),
            (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000100, 1024),
        ],
        symbols=[
            ("$t", 0x08000000, 4, STB_LOCAL, STT_FUNC, 1),  # ARM mapping symbol must be skipped
            ("Safety_Step", 0x08000100, 480, STB_GLOBAL, STT_FUNC, 1),
            ("Drv_Usart1_Init", 0x08000300, 320, STB_GLOBAL, STT_FUNC, 1),
            ("Old_Debug_Dump", 0x08000500, 600, STB_GLOBAL, STT_FUNC, 1),
            ("g_rx_ring", 0x20000100, 512, STB_GLOBAL, STT_OBJECT, 3),
        ],
    )
    head_elf = _build_synthetic_elf32(
        tmp_path / "head.elf",
        sections=[
            (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 14800),
            (".data", SHT_PROGBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 320),
            (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000140, 2048),
        ],
        symbols=[
            ("Safety_Step", 0x08000100, 1280, STB_GLOBAL, STT_FUNC, 1),
            ("Drv_Usart1_Init", 0x08000600, 260, STB_GLOBAL, STT_FUNC, 1),
            ("CanOpen_Decode", 0x08000800, 1600, STB_GLOBAL, STT_FUNC, 1),
            ("g_rx_ring", 0x20000140, 1536, STB_GLOBAL, STT_OBJECT, 3),
        ],
    )

    syms = parse_elf32_symbols(base_elf)
    assert all(s["name"] != "$t" for s in syms)
    assert len(syms) == 4

    # Loose thresholds -> pass
    rep_ok = diff_elf_builds(
        base_elf=base_elf,
        head_elf=head_elf,
        max_flash_delta_bytes=4096,
        max_ram_delta_bytes=2048,
    )
    assert rep_ok["passed"] is True
    assert rep_ok["summary"]["flash"]["delta_bytes"] == (14800 + 320) - (12000 + 256)
    assert rep_ok["summary"]["ram"]["delta_bytes"] == (320 + 2048) - (256 + 1024)
    assert rep_ok["symbols"]["source"] == "elf_symtab"
    assert rep_ok["symbols"]["top_grown"][0]["symbol"] == "CanOpen_Decode"
    assert rep_ok["symbols"]["added"][0]["symbol"] == "CanOpen_Decode"
    assert rep_ok["symbols"]["removed"][0]["symbol"] == "Old_Debug_Dump"
    assert any(s["symbol"] == "Drv_Usart1_Init" and s["delta_bytes"] == -60 for s in rep_ok["symbols"]["top_shrunk"])

    # Tight thresholds -> fail with DIFF_FLASH001, DIFF_RAM001, DIFF_SYM001
    rep_fail = diff_elf_builds(
        base_elf=base_elf,
        head_elf=head_elf,
        max_flash_delta_bytes=1024,
        max_ram_delta_bytes=512,
        max_symbol_delta_bytes=1000,
    )
    assert rep_fail["passed"] is False
    codes = {v["code"] for v in rep_fail["violations"]}
    assert {"DIFF_FLASH001", "DIFF_RAM001", "DIFF_SYM001"} <= codes

    md = render_elf_diff_markdown(rep_fail)
    assert "Firmware Footprint & Stack Regression Diff (FAIL)" in md
    assert "CanOpen_Decode" in md
    assert "DIFF_FLASH001" in md


def test_v08_map_diff_gnu_and_armlink_plus_stack_regression(tmp_path: Path) -> None:
    base_gnu = tmp_path / "base_gnu.map"
    head_gnu = tmp_path / "head_gnu.map"
    base_gnu.write_text(
        "\n".join([
            ".text           0x08000000     0x2000",
            " .text.App_Run  0x08000100      0x120 app.o",
            " .text.Pid_Calc",
            "                0x08000220      0x080 pid.o",
            ".bss            0x20000000      0x400",
            " .bss.g_state   0x20000000      0x100 app.o",
        ]),
        encoding="utf-8",
    )
    head_gnu.write_text(
        "\n".join([
            ".text           0x08000000     0x2500",
            " .text.App_Run  0x08000100      0x320 app.o",
            " .text.Pid_Calc",
            "                0x08000420      0x080 pid.o",
            ".bss            0x20000000      0x600",
            " .bss.g_state   0x20000000      0x300 app.o",
        ]),
        encoding="utf-8",
    )

    # GCC -fstack-usage build directories
    b_dir = tmp_path / "build_base"
    h_dir = tmp_path / "build_head"
    b_dir.mkdir()
    h_dir.mkdir()
    (b_dir / "app.su").write_text(
        "app.c:10:6:App_Run\t64\tstatic\napp.c:45:6:Pid_Calc\t96\tstatic\n",
        encoding="utf-8",
    )
    (h_dir / "app.su").write_text(
        "app.c:10:6:App_Run\t240\tstatic\n"
        "app.c:45:6:Pid_Calc\t64\tstatic\n"
        "app.c:88:6:Log_FmtVla\t128\tdynamic,bounded\n",
        encoding="utf-8",
    )

    rep = diff_elf_builds(
        base_map=base_gnu,
        head_map=head_gnu,
        base_build_dir=b_dir,
        head_build_dir=h_dir,
        max_stack_delta_bytes=64,
        max_func_stack_bytes=200,
    )
    assert rep["passed"] is False
    assert rep["summary"]["flash"]["delta_bytes"] == 0x500
    assert rep["summary"]["ram"]["delta_bytes"] == 0x200
    assert rep["symbols"]["top_grown"][0]["symbol"] in {"App_Run", "g_state"}
    assert rep["stack"]["max_delta_bytes"] == 176
    assert rep["stack"]["improved"][0]["function"] == "Pid_Calc"
    codes = {v["code"] for v in rep["violations"]}
    assert {"DIFF_STACK001", "DIFF_STACK002", "DIFF_STACK003"} <= codes

    # Also verify Keil armlink .map parser
    keil_map = tmp_path / "keil.map"
    keil_map.write_text(
        "\n".join([
            "ARM Linker, 6.21",
            "Execution Region ER_IROM1 (Base: 0x08000000)",
            "    0x08000100   0x08000100   0x00000240   Code   RO   12   .text.MainLoop   main.o",
            "    0x20000000   -            0x00000400   Zero   RW   15   .bss.g_buf       main.o",
            "Image Symbol Table",
            "    MainLoop   0x08000101   Thumb Code   576   main.o(.text.MainLoop)",
        ]),
        encoding="utf-8",
    )
    parsed_keil = parse_map_footprint(keil_map)
    assert parsed_keil["format"] == "armlink"
    assert parsed_keil["flash_bytes"] == 0x240
    assert parsed_keil["ram_bytes"] == 0x400
    assert any(s["name"] == "MainLoop" and s["size"] == 576 for s in parsed_keil["symbols"])


def test_v08_pin_codegen_spec_ioc_conflicts_and_check_drift(tmp_path: Path) -> None:
    # 1. Clean hardware_spec.json -> generate board_pins.h + verify --check sync + detect drift
    spec_path = tmp_path / "hardware_spec.json"
    spec_data = {
        "mcu": "STM32F407ZET6",
        "pins": [
            {"pin": "PA5", "label": "STATUS_LED", "signal": "GPIO_Output"},
            {"pin": "PA9", "label": "DEBUG_TX", "signal": "USART1_TX"},
            {"pin": "PB0", "label": "EMERGENCY_STOP", "signal": "GPIO_Input"},
        ],
    }
    spec_path.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
    out_hdr = tmp_path / "inc" / "board_pins.h"
    out_rep = tmp_path / "reports" / "pin_report.json"

    gen = codegen_board_pins(spec_path, out_path=out_hdr, out_report=out_rep)
    assert gen["passed"] is True
    assert gen["written"] is True
    assert gen["conflict_count"] == 0
    assert gen["pin_count"] == 3
    assert out_hdr.is_file() and out_rep.is_file()

    hdr_text = out_hdr.read_text(encoding="utf-8")
    assert f'#define BOARD_PINS_SPEC_SHA256   "{gen["spec_sha256"]}"' in hdr_text
    assert "#define BOARD_PINS_COUNT         (3U)" in hdr_text
    assert "#define BOARD_STATUS_LED_PORT       GPIOA" in hdr_text

    # --check mode passes when untouched
    chk_ok = codegen_board_pins(spec_path, out_path=out_hdr, check_only=True)
    assert chk_ok["passed"] is True
    assert chk_ok["in_sync"] is True

    # Mutate hardware_spec.json -> --check detects BOARD_PINS_SPEC_SHA256 drift!
    spec_data["pins"][0]["pin"] = "PA6"
    spec_path.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")
    chk_drift = codegen_board_pins(spec_path, out_path=out_hdr, check_only=True)
    assert chk_drift["passed"] is False
    assert chk_drift["in_sync"] is False
    assert "BOARD_PINS_SPEC_SHA256 drift" in (chk_drift["drift_reason"] or "")

    # 2. Direct CubeMX .ioc input
    ioc_path = tmp_path / "pilot.ioc"
    ioc_path.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZET6",
            "PA13.Signal=SYS_JTMS-SWDIO",
            "PA14.Signal=SYS_JTCK-SWCLK",
            "PC13.Signal=GPIO_Output",
            "PC13.GPIO_Label=HEARTBEAT_LED",
            "PA9.Signal=USART1_TX",
            "PA9.GPIO_Label=CONSOLE_TX",
        ]),
        encoding="utf-8",
    )
    ioc_gen = codegen_board_pins(ioc_path, dry_run=True)
    assert ioc_gen["passed"] is True
    assert ioc_gen["source_kind"] == "cubemx_ioc"
    assert ioc_gen["mcu"] == "STM32F407ZET6"
    assert "BOARD_HEARTBEAT_LED_PORT       GPIOC" in ioc_gen["header_content"]

    # 3. Conflict detection: duplicate pin, STM32 PA13 SWD hijack, label collision, invalid pin
    bad_spec = tmp_path / "bad_spec.json"
    bad_spec.write_text(
        json.dumps({
            "mcu": "STM32F407ZET6",
            "pins": [
                {"pin": "PA5", "label": "RELAY_A", "signal": "GPIO_Output"},
                {"pin": "PA5", "label": "RELAY_B", "signal": "GPIO_Output"},
                {"pin": "PA13", "label": "BUZZER", "signal": "GPIO_Output"},
                {"pin": "PB1", "label": "LED_OK", "signal": "GPIO_Output"},
                {"pin": "PB2", "label": "BOARD_LED_OK", "signal": "GPIO_Output"},
                {"pin": "BADPIN99", "label": "BROKEN", "signal": "GPIO_Input"},
            ],
        }),
        encoding="utf-8",
    )
    bad_out = tmp_path / "should_not_write.h"
    bad_rep = codegen_board_pins(bad_spec, out_path=bad_out)
    assert bad_rep["passed"] is False
    assert bad_rep["written"] is False
    assert not bad_out.exists()
    codes = {c["code"] for c in bad_rep["conflicts"]}
    assert {
        "CONFLICT_DUP_PIN",
        "CONFLICT_RESERVED_PIN",
        "CONFLICT_LABEL_COLLISION",
        "CONFLICT_INVALID_PIN",
    } <= codes

    # allow_reserved downgrades PA13 conflict to warning when only reserved conflict exists
    swd_only = tmp_path / "swd_only.json"
    swd_only.write_text(
        json.dumps({"mcu": "STM32F407ZET6", "pins": [{"pin": "PA13", "label": "CUSTOM_IO", "signal": "GPIO_Output"}]}),
        encoding="utf-8",
    )
    swd_ok = codegen_board_pins(swd_only, dry_run=True, allow_reserved=True)
    assert swd_ok["passed"] is True
    assert swd_ok["warning_count"] == 1


def test_v08_cli_32_subcommands_31_mcp_tools_and_docs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert __version__ == "0.8.0"

    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) >= 32
    assert {"elf-diff", "pin-codegen", "svd-diff"} <= subcommands

    # CLI pin-codegen + --check round-trip
    spec = tmp_path / "hw.json"
    spec.write_text(
        json.dumps({"mcu": "ESP32-S3", "pins": [{"pin": "GPIO4", "label": "STATUS_LED", "signal": "GPIO"}]}),
        encoding="utf-8",
    )
    hdr = tmp_path / "board_pins.h"
    assert cli_main(["pin-codegen", str(spec), "--out", str(hdr), "--json"]) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["passed"] is True and gen_out["written"] is True
    assert cli_main(["pin-codegen", str(spec), "--out", str(hdr), "--check", "--json"]) == 0
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["in_sync"] is True

    # CLI elf-diff with --out-md
    b_elf = _build_synthetic_elf32(
        tmp_path / "b.elf",
        sections=[(".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 1000)],
        symbols=[("foo", 0x08000000, 100, STB_GLOBAL, STT_FUNC, 1)],
    )
    h_elf = _build_synthetic_elf32(
        tmp_path / "h.elf",
        sections=[(".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 1500)],
        symbols=[("foo", 0x08000000, 600, STB_GLOBAL, STT_FUNC, 1)],
    )
    md_path = tmp_path / "diff.md"
    rc_fail = cli_main([
        "elf-diff",
        "--base-elf", str(b_elf),
        "--head-elf", str(h_elf),
        "--max-flash-delta-bytes", "200",
        "--out-md", str(md_path),
        "--json",
    ])
    assert rc_fail == 2
    ed_out = json.loads(capsys.readouterr().out)
    assert ed_out["passed"] is False
    assert md_path.is_file()

    # MCP tools/list -> 31 tools + mcu_elf_diff & mcu_pin_codegen calls
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 800, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) >= 31
    assert {"mcu_elf_diff", "mcu_pin_codegen", "mcu_svd_diff"} <= tool_names

    m_ed = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 801,
        "method": "tools/call",
        "params": {
            "name": "mcu_elf_diff",
            "arguments": {"base_elf": str(b_elf), "head_elf": str(h_elf), "max_flash_delta_bytes": 1024},
        },
    })
    assert m_ed is not None and m_ed["result"]["isError"] is False
    assert json.loads(m_ed["result"]["content"][0]["text"])["passed"] is True

    m_pc = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 802,
        "method": "tools/call",
        "params": {
            "name": "mcu_pin_codegen",
            "arguments": {"truth_path": str(spec), "out_path": str(hdr), "check_only": True},
        },
    })
    assert m_pc is not None and m_pc["result"]["isError"] is False
    assert json.loads(m_pc["result"]["content"][0]["text"])["in_sync"] is True

    # Zero-CDN docs/index.html check for v0.8.0
    html = (REPO_ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    assert "v0.8.0" in html
    assert "elf-diff" in html and "pin-codegen" in html
    assert "32 CLI" in html and "31 MCP" in html
    assert not re.search(r"""<(?:script|link|img)[^>]+(?:src|href)\s*=\s*["']https?://""", html, re.IGNORECASE)
