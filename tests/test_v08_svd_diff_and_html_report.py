"""Unit tests for CMSIS-SVD register snapshot diff (svd-diff), Bring-up diagnostics, and zero-CDN HTML+SVG reports."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.elf_diff import (
    STB_GLOBAL,
    STT_FUNC,
    STT_OBJECT,
    diff_elf_builds,
    render_elf_diff_html,
)
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.size_gate import SHF_ALLOC, SHF_EXECINSTR, SHF_WRITE, SHT_NOBITS, SHT_PROGBITS
from agent_mcu_flow.svd import MockBackend, SvdDevice
from agent_mcu_flow.svd_diff import (
    diff_svd_snapshots,
    load_register_snapshot,
    render_svd_diff_html,
    render_svd_diff_markdown,
)
from tests.test_v08_elf_diff_and_pin_codegen import _build_synthetic_elf32

BRINGUP_SVD = """<?xml version="1.0" encoding="utf-8"?>
<device>
  <name>STM32F407_BRINGUP</name>
  <peripherals>
    <peripheral>
      <name>RCC</name>
      <baseAddress>0x40023800</baseAddress>
      <registers>
        <register>
          <name>CR</name>
          <addressOffset>0x00</addressOffset>
          <resetValue>0x00000083</resetValue>
          <fields>
            <field><name>HSEON</name><bitOffset>16</bitOffset><bitWidth>1</bitWidth><description>HSE clock enable</description></field>
            <field><name>HSERDY</name><bitOffset>17</bitOffset><bitWidth>1</bitWidth><description>HSE clock ready</description></field>
            <field><name>PLLON</name><bitOffset>24</bitOffset><bitWidth>1</bitWidth><description>Main PLL enable</description></field>
            <field><name>PLLRDY</name><bitOffset>25</bitOffset><bitWidth>1</bitWidth><description>Main PLL ready</description></field>
          </fields>
        </register>
        <register>
          <name>CFGR</name>
          <addressOffset>0x08</addressOffset>
          <resetValue>0x00000000</resetValue>
          <fields>
            <field>
              <name>SW</name><bitRange>[1:0]</bitRange><description>System clock switch</description>
              <enumeratedValues>
                <enumeratedValue><name>HSI</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>HSE</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>PLL</name><value>2</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field>
              <name>SWS</name><bitRange>[3:2]</bitRange><description>System clock switch status</description>
              <enumeratedValues>
                <enumeratedValue><name>HSI</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>HSE</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>PLL</name><value>2</value></enumeratedValue>
              </enumeratedValues>
            </field>
            <field><name>PPRE1</name><bitRange>[12:10]</bitRange><description>APB1 prescaler</description></field>
          </fields>
        </register>
        <register>
          <name>AHB1ENR</name>
          <addressOffset>0x30</addressOffset>
          <fields>
            <field><name>GPIOAEN</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>DMA1EN</name><bitOffset>21</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>NVIC</name>
      <baseAddress>0xE000E100</baseAddress>
      <registers>
        <register>
          <name>ISER0</name>
          <addressOffset>0x00</addressOffset>
          <fields>
            <field><name>SETENA</name><bitRange>[31:0]</bitRange><description>Interrupt set-enable bits</description></field>
          </fields>
        </register>
        <register>
          <name>IPR0</name>
          <addressOffset>0x300</addressOffset>
          <fields>
            <field><name>PRI_0</name><bitRange>[7:0]</bitRange></field>
            <field><name>PRI_1</name><bitRange>[15:8]</bitRange></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>GPIOA</name>
      <baseAddress>0x40020000</baseAddress>
      <registers>
        <register>
          <name>MODER</name>
          <addressOffset>0x00</addressOffset>
          <fields>
            <field><name>MODER2</name><bitRange>[5:4]</bitRange></field>
            <field><name>MODER9</name><bitRange>[19:18]</bitRange></field>
          </fields>
        </register>
        <register>
          <name>OTYPER</name>
          <addressOffset>0x04</addressOffset>
          <fields>
            <field><name>OT9</name><bitOffset>9</bitOffset><bitWidth>1</bitWidth></field>
          </fields>
        </register>
        <register>
          <name>AFRH</name>
          <addressOffset>0x24</addressOffset>
          <fields>
            <field><name>AFRH9</name><bitRange>[7:4]</bitRange></field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral derivedFrom="GPIOA">
      <name>GPIOB</name>
      <baseAddress>0x40020400</baseAddress>
    </peripheral>
    <peripheral>
      <name>DMA1</name>
      <baseAddress>0x40026000</baseAddress>
      <registers>
        <register>
          <name>LISR</name>
          <addressOffset>0x00</addressOffset>
          <fields>
            <field><name>TEIF0</name><bitOffset>3</bitOffset><bitWidth>1</bitWidth><description>Stream 0 transfer error flag</description></field>
          </fields>
        </register>
        <register>
          <name>S0CR</name>
          <addressOffset>0x10</addressOffset>
          <fields>
            <field><name>EN</name><bitOffset>0</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>CIRC</name><bitOffset>8</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>MINC</name><bitOffset>10</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>CHSEL</name><bitRange>[27:25]</bitRange></field>
          </fields>
        </register>
        <register>
          <name>S0NDTR</name>
          <addressOffset>0x14</addressOffset>
          <fields>
            <field><name>NDT</name><bitRange>[15:0]</bitRange></field>
          </fields>
        </register>
        <register>
          <name>S0M0AR</name>
          <addressOffset>0x1C</addressOffset>
          <fields>
            <field><name>M0A</name><bitRange>[31:0]</bitRange></field>
          </fields>
        </register>
      </registers>
    </peripheral>
  </peripherals>
</device>
"""


def _write_bringup_fixtures(tmp_path: Path) -> tuple[Path, Path, Path]:
    svd = tmp_path / "STM32F407_BRINGUP.svd"
    svd.write_text(BRINGUP_SVD, encoding="utf-8")

    # Good board: PLL active, DMA1 clock enabled, IRQ 5+12 enabled, PA9=AF7 PushPull, DMA1 S0 running in SRAM1
    good = tmp_path / "good_board.json"
    good.write_text(
        json.dumps(
            {
                "memory": {
                    "0x40023800": "0x03030083",  # RCC.CR: HSEON/HSERDY/PLLON/PLLRDY=1
                    "0x40023808": "0x0000140A",  # RCC.CFGR: SW=PLL(2), SWS=PLL(2), PPRE1=5
                    "0x40023830": "0x00200001",  # RCC.AHB1ENR: GPIOAEN=1, DMA1EN=1
                    "0xE000E100": "0x00001020",  # NVIC.ISER0: IRQ5 + IRQ12 enabled
                    "0xE000E400": "0x00005050",  # NVIC.IPR0
                    "0x40020000": "0x00080010",  # GPIOA.MODER: PA2=Output(1), PA9=AF(2)
                    "0x40020004": "0x00000000",  # GPIOA.OTYPER: PushPull
                    "0x40020024": "0x00000070",  # GPIOA.AFRH: PA9=AF7 (USART1)
                    "0x40020400": "0x00000010",  # GPIOB.MODER (derivedFrom GPIOA)
                    "0x40026000": "0x00000000",  # DMA1.LISR: no error
                    "0x40026010": "0x08000501",  # DMA1.S0CR: CHSEL=4, MINC=1, CIRC=1, EN=1
                    "0x40026014": "0x00000080",  # DMA1.S0NDTR: 128 remaining
                    "0x4002601C": "0x20004000",  # DMA1.S0M0AR: SRAM1
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Faulty board: fell back to HSI, DMA1 clock off, IRQ12 disabled, PA9 wrong mode & AF1, DMA1 TEIF0 + CCMRAM address
    bad = tmp_path / "faulty_board.json"
    bad.write_text(
        json.dumps(
            {
                "memory": {
                    "0x40023800": "0x00010083",  # RCC.CR: HSERDY=0, PLLRDY=0
                    "0x40023808": "0x00001400",  # RCC.CFGR: SW=HSI(0), SWS=HSI(0)
                    "0x40023830": "0x00000001",  # RCC.AHB1ENR: DMA1EN=0!
                    "0xE000E100": "0x00000020",  # NVIC.ISER0: IRQ12 disabled!
                    "0xE000E400": "0x00005000",  # NVIC.IPR0: PRI_0 changed to 0
                    "0x40020000": "0x00040010",  # GPIOA.MODER: PA9=Output(1) instead of AF(2)!
                    "0x40020004": "0x00000200",  # GPIOA.OTYPER: PA9=OpenDrain
                    "0x40020024": "0x00000010",  # GPIOA.AFRH: PA9=AF1 instead of AF7!
                    "0x40020400": "0x00000010",  # GPIOB.MODER unchanged
                    "0x40026000": "0x00000008",  # DMA1.LISR: TEIF0 raised!
                    "0x40026010": "0x08000000",  # DMA1.S0CR: EN=0, CIRC=0, MINC=0
                    "0x40026014": "0x00000000",  # DMA1.S0NDTR: 0
                    "0x4002601C": "0x10000000",  # DMA1.S0M0AR: CCMRAM (invalid for DMA!)
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return svd, good, bad


def test_svd_diff_bringup_rcc_nvic_gpio_dma_diagnostics(tmp_path: Path) -> None:
    svd, good, bad = _write_bringup_fixtures(tmp_path)

    rep = diff_svd_snapshots(svd, good, bad, good_label="ref_v1", bad_label="bringup_fail")
    assert rep["identical"] is False
    assert rep["passed"] is False
    assert rep["device"] == "STM32F407_BRINGUP"
    assert rep["summary"]["total_registers_compared"] == 13
    assert rep["summary"]["changed_registers"] == 12
    assert rep["summary"]["unchanged_registers"] == 1  # GPIOB.MODER
    assert rep["summary"]["critical_diagnostics"] >= 6

    cats = {d["category"] for d in rep["diagnostics"]}
    assert {"clock", "clock_gate", "nvic", "gpio", "dma"} <= cats

    summaries_text = "\n".join(d["summary"] for d in rep["diagnostics"])
    assert "PLL -> HSI" in summaries_text
    assert "DMA1EN" in summaries_text
    assert "IRQ12" in summaries_text
    assert "PA9: AlternateFunction(2)->Output(1)" in summaries_text
    assert "PA9: AF7->AF1" in summaries_text
    assert "TEIF0" in summaries_text
    assert "0x20004000 -> 0x10000000" in summaries_text

    # Markdown and zero-CDN offline HTML+SVG reports
    md = render_svd_diff_markdown(rep)
    assert "STM32F407_BRINGUP" in md
    assert "RCC.CFGR" in md
    assert "GPIOA.AFRH" in md

    html_doc = render_svd_diff_html(rep)
    assert "<!DOCTYPE html>" in html_doc
    assert "<svg" in html_doc
    assert "PERIPHERAL BITFIELD DIVERGENCE HEATMAP" in html_doc
    assert "RCC.CFGR" in html_doc
    assert not re.search(r"""<(?:script|link|img)[^>]+(?:src|href)\s*=\s*["']https?://""", html_doc, re.IGNORECASE)
    stripped_svg = html_doc.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in stripped_svg and "https://" not in stripped_svg

    # Identical snapshots pass cleanly
    same = diff_svd_snapshots(svd, good, good)
    assert same["identical"] is True
    assert same["passed"] is True
    assert same["summary"]["changed_registers"] == 0
    assert same["diagnostics"] == []


def test_svd_diff_formats_filters_ignore_fields_and_undocumented_bits(tmp_path: Path) -> None:
    svd, good, _ = _write_bringup_fixtures(tmp_path)

    # 1. Text memory dump (J-Link mem32 / GDB x/wx style) + named register style
    txt_good = tmp_path / "good_dump.txt"
    txt_good.write_text(
        "40023808 = 0000140A\n"
        "GPIOA.MODER = 0x00080010\n",
        encoding="utf-8",
    )
    txt_bad = tmp_path / "bad_dump.txt"
    txt_bad.write_text(
        "0x40023808: 0x80001400\n"  # bit 31 is undocumented/reserved + SWS/SW changed
        "GPIOA.MODER: 0x00080010\n",
        encoding="utf-8",
    )

    rep_txt = diff_svd_snapshots(svd, txt_good, txt_bad)
    assert rep_txt["summary"]["changed_registers"] == 1
    cfgr_diff = rep_txt["register_diffs"][0]
    assert cfgr_diff["register"] == "CFGR"
    assert 31 in cfgr_diff["undocumented_changed_bits"]

    # 2. Ignore specific fields + peripheral filter
    rep_ign = diff_svd_snapshots(
        svd,
        {"RCC.CFGR": "0x0000140A", "GPIOA.MODER": "0x00080010"},
        {"RCC.CFGR": "0x00001400", "GPIOA.MODER": "0x00040010"},
        peripherals=["RCC"],
        ignore_fields=["RCC.CFGR.SW", "RCC.CFGR.SWS"],
    )
    assert rep_ign["identical"] is True
    assert rep_ign["summary"]["total_registers_compared"] == 1

    # 3. svd-read JSON format & MockBackend direct loading
    dev = SvdDevice(svd)
    loaded_backend = load_register_snapshot(MockBackend(good), svd=dev)
    assert 0x40023808 in loaded_backend["by_address"]

    svd_read_fmt = {
        "registers": [
            {"peripheral": "RCC", "register": "CFGR", "address": "0x40023808", "raw": 0x0000140A},
        ]
    }
    loaded_sr = load_register_snapshot(svd_read_fmt, svd=dev)
    assert loaded_sr["by_address"][0x40023808] == 0x0000140A


def test_elf_diff_short_cli_flags_and_offline_html_report_plus_svd_cli_mcp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    svd, good, bad = _write_bringup_fixtures(tmp_path)

    # Verify CLI has 33 subcommands including svd-diff
    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) == 33
    assert {"elf-diff", "svd-diff", "pin-codegen"} <= subcommands

    # 1. elf-diff short threshold flags (--max-flash-delta, --max-ram-delta, --max-stack-delta) + --out-html
    b_elf = _build_synthetic_elf32(
        tmp_path / "base.elf",
        sections=[
            (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 8000),
            (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 1024),
        ],
        symbols=[
            ("App_Step", 0x08000100, 400, STB_GLOBAL, STT_FUNC, 1),
            ("g_buf", 0x20000000, 512, STB_GLOBAL, STT_OBJECT, 2),
        ],
    )
    h_elf = _build_synthetic_elf32(
        tmp_path / "head.elf",
        sections=[
            (".text", SHT_PROGBITS, SHF_ALLOC | SHF_EXECINSTR, 0x08000000, 9600),
            (".bss", SHT_NOBITS, SHF_ALLOC | SHF_WRITE, 0x20000000, 2048),
        ],
        symbols=[
            ("App_Step", 0x08000100, 1200, STB_GLOBAL, STT_FUNC, 1),
            ("g_buf", 0x20000000, 1536, STB_GLOBAL, STT_OBJECT, 2),
        ],
    )
    b_su = tmp_path / "su_base"
    h_su = tmp_path / "su_head"
    b_su.mkdir()
    h_su.mkdir()
    (b_su / "app.su").write_text("app.c:12:6:App_Step\t64\tstatic\n", encoding="utf-8")
    (h_su / "app.su").write_text("app.c:12:6:App_Step\t192\tstatic\n", encoding="utf-8")

    elf_html = tmp_path / "elf_report.html"
    rc_elf = cli_main([
        "elf-diff",
        "--base-elf", str(b_elf),
        "--head-elf", str(h_elf),
        "--base-build-dir", str(b_su),
        "--head-build-dir", str(h_su),
        "--max-flash-delta", "512",
        "--max-ram-delta", "512",
        "--max-stack-delta", "64",
        "--out-html", str(elf_html),
        "--json",
    ])
    assert rc_elf == 2
    elf_out = json.loads(capsys.readouterr().out)
    assert elf_out["passed"] is False
    codes = {v["code"] for v in elf_out["violations"]}
    assert {"DIFF_FLASH001", "DIFF_RAM001", "DIFF_STACK001"} <= codes
    assert elf_html.is_file()
    elf_html_txt = elf_html.read_text(encoding="utf-8")
    assert "FOOTPRINT DELTA BY MEMORY REGION" in elf_html_txt
    assert "App_Step" in elf_html_txt
    stripped_elf_html = elf_html_txt.replace('xmlns="http://www.w3.org/2000/svg"', "")
    assert "http://" not in stripped_elf_html and "https://" not in stripped_elf_html

    # Combined ELF + SVD HTML report
    svd_rep = diff_svd_snapshots(svd, good, bad)
    combined_html = render_elf_diff_html(
        diff_elf_builds(base_elf=b_elf, head_elf=h_elf),
        svd_diff=svd_rep,
    )
    assert "Attached CMSIS-SVD Snapshot Diff" in combined_html
    assert "STM32F407_BRINGUP" in combined_html

    # 2. CLI svd-diff with --fail-on-diff, --out-md, --out-html
    svd_md = tmp_path / "svd_diff.md"
    svd_html = tmp_path / "svd_diff.html"
    rc_svd = cli_main([
        "svd-diff",
        "--svd", str(svd),
        "--good", str(good),
        "--bad", str(bad),
        "--fail-on-diff",
        "--out-md", str(svd_md),
        "--out-html", str(svd_html),
        "--json",
    ])
    assert rc_svd == 2
    svd_cli_out = json.loads(capsys.readouterr().out)
    assert svd_cli_out["identical"] is False
    assert svd_md.is_file() and svd_html.is_file()

    # 3. MCP server: 32 tools including mcu_svd_diff and mcu_elf_diff(out_html=...)
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 900, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) == 32
    assert "mcu_svd_diff" in tool_names

    mcp_svd_html = tmp_path / "mcp_svd.html"
    m_svd = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 901,
        "method": "tools/call",
        "params": {
            "name": "mcu_svd_diff",
            "arguments": {
                "svd": str(svd),
                "good_snapshot": str(good),
                "bad_snapshot": str(bad),
                "out_html": str(mcp_svd_html),
            },
        },
    })
    assert m_svd is not None and m_svd["result"]["isError"] is False
    m_svd_data = json.loads(m_svd["result"]["content"][0]["text"])
    assert m_svd_data["summary"]["changed_registers"] == 12
    assert mcp_svd_html.is_file()

    mcp_elf_html = tmp_path / "mcp_elf.html"
    m_elf = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 902,
        "method": "tools/call",
        "params": {
            "name": "mcu_elf_diff",
            "arguments": {
                "base_elf": str(b_elf),
                "head_elf": str(h_elf),
                "max_flash_delta": 2048,
                "out_html": str(mcp_elf_html),
            },
        },
    })
    assert m_elf is not None and m_elf["result"]["isError"] is False
    m_elf_data = json.loads(m_elf["result"]["content"][0]["text"])
    assert m_elf_data["passed"] is True
    assert mcp_elf_html.is_file()
