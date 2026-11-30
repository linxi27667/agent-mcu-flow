"""Tests for CMSIS-SVD parser, register assertions, STM32 clock verification, and Cortex-M fault decoding."""
from __future__ import annotations

import json
from pathlib import Path

from agent_mcu_flow.svd import (
    MockBackend,
    analyze_stm32_clock,
    decode_cortex_m_fault,
    query_svd_payload,
    read_and_assert_registers,
)

SAMPLE_SVD = """<?xml version="1.0" encoding="utf-8"?>
<device>
  <name>STM32F407_TEST</name>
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
            <field><name>HSERDY</name><bitOffset>17</bitOffset><bitWidth>1</bitWidth></field>
            <field><name>PLLRDY</name><bitRange>[25:25]</bitRange></field>
          </fields>
        </register>
        <register>
          <name>CFGR</name>
          <addressOffset>0x08</addressOffset>
          <fields>
            <field>
              <name>SWS</name><lsb>2</lsb><msb>3</msb>
              <enumeratedValues>
                <enumeratedValue><name>HSI</name><value>0</value></enumeratedValue>
                <enumeratedValue><name>HSE</name><value>1</value></enumeratedValue>
                <enumeratedValue><name>PLL</name><value>#10</value></enumeratedValue>
              </enumeratedValues>
            </field>
          </fields>
        </register>
      </registers>
    </peripheral>
    <peripheral>
      <name>GPIOA</name>
      <baseAddress>0x40020000</baseAddress>
      <registers>
        <register>
          <name>MODER</name><addressOffset>0x00</addressOffset>
          <fields><field><name>MODER2</name><bitRange>[5:4]</bitRange></field></fields>
        </register>
      </registers>
    </peripheral>
    <peripheral derivedFrom="GPIOA">
      <name>GPIOG</name>
      <baseAddress>0x40021800</baseAddress>
    </peripheral>
  </peripherals>
</device>
"""


def test_svd_query_and_derived_from(tmp_path: Path) -> None:
    svd = tmp_path / "STM32F407.svd"
    svd.write_text(SAMPLE_SVD, encoding="utf-8")
    data = query_svd_payload(svd, "GPIOG", "MODER")
    assert data["address"] == "0x40021800"
    assert data["fields"][0]["name"] == "MODER2"
    assert data["fields"][0]["bits"] == "[5:4]"


def test_svd_read_and_assertions(tmp_path: Path) -> None:
    svd = tmp_path / "STM32F407.svd"
    svd.write_text(SAMPLE_SVD, encoding="utf-8")
    snap = tmp_path / "snap.json"
    snap.write_text(
        json.dumps({"memory": {"0x40023800": "0x03030083", "0x40023808": "0x0000940A", "0x40021800": "0x00000010"}}),
        encoding="utf-8",
    )
    ok = read_and_assert_registers(
        svd, MockBackend(snap), ["RCC.CR", "RCC.CFGR", "GPIOG.MODER"],
        expectations=["RCC.CR.HSERDY=1", "RCC.CFGR.SWS=2", "GPIOG.MODER.MODER2=1"],
    )
    assert ok["passed"] is True
    assert ok["registers"][1]["fields"][0]["enum"] == "PLL"

    fail = read_and_assert_registers(svd, MockBackend(snap), ["RCC.CFGR"], expectations=["RCC.CFGR.SWS=0"])
    assert fail["passed"] is False


def test_stm32f4_clock_168mhz_and_flash_ws_guard(tmp_path: Path) -> None:
    pllcfgr = 8 | (336 << 6) | (0 << 16) | (1 << 22) | (7 << 24)
    cfgr = (2 << 2) | (5 << 10) | (4 << 13)
    cr = (1 << 16) | (1 << 17) | (1 << 24) | (1 << 25)
    good = tmp_path / "f4_good.json"
    good.write_text(
        json.dumps({"memory": {"0x40023800": hex(cr), "0x40023804": hex(pllcfgr), "0x40023808": hex(cfgr), "0x40023C00": "0x00000705"}}),
        encoding="utf-8",
    )
    rep = analyze_stm32_clock("STM32F407ZE", MockBackend(good), hse_mhz=8.0, expect_sysclk_mhz=168.0)
    assert rep["passed"] is True
    assert rep["warnings"] == []
    assert rep["clocks_mhz"] == {"SYSCLK": 168.0, "HCLK": 168.0, "PCLK1": 42.0, "PCLK2": 84.0}

    bad_ws = tmp_path / "f4_bad_ws.json"
    bad_ws.write_text(
        json.dumps({"memory": {"0x40023800": hex(cr), "0x40023804": hex(pllcfgr), "0x40023808": hex(cfgr), "0x40023C00": "0x00000702"}}),
        encoding="utf-8",
    )
    rep_bad = analyze_stm32_clock("STM32F4", MockBackend(bad_ws), hse_mhz=8.0, expect_sysclk_mhz=168.0)
    assert any("FLASH_ACR.LATENCY" in w for w in rep_bad["warnings"])


def test_stm32f1_and_h7_clocks(tmp_path: Path) -> None:
    f1 = tmp_path / "f1.json"
    f1.write_text(
        json.dumps({"memory": {"0x40021000": hex((1 << 17) | (1 << 25)), "0x40021004": hex((2 << 2) | (4 << 8) | (1 << 16) | (7 << 18)), "0x40022000": "0x32"}}),
        encoding="utf-8",
    )
    r1 = analyze_stm32_clock("STM32F103C8", MockBackend(f1), hse_mhz=8.0, expect_sysclk_mhz=72.0)
    assert r1["passed"] is True
    assert r1["clocks_mhz"]["PCLK1"] == 36.0

    h7 = tmp_path / "h7.json"
    h7.write_text(
        json.dumps({"memory": {"0x58024400": hex((1 << 17) | (1 << 25)), "0x58024410": hex(3 << 3), "0x58024428": hex(2 | (5 << 4)), "0x58024430": hex(191 | (1 << 9)), "0x52002000": "0x4"}}),
        encoding="utf-8",
    )
    r7 = analyze_stm32_clock("STM32H743", MockBackend(h7), hse_mhz=25.0, expect_sysclk_mhz=480.0)
    assert r7["passed"] is True
    assert r7["clocks_mhz"]["SYSCLK"] == 480.0


def test_cortex_m_fault_decode_psp(tmp_path: Path) -> None:
    psp = 0x20001000
    snap = tmp_path / "fault.json"
    snap.write_text(
        json.dumps({
            "core_regs": {"PC": "0x08000240", "LR": "0xFFFFFFFD", "MSP": "0x2001FFE0", "PSP": hex(psp), "SP": "0x2001FFE0"},
            "memory": {
                "0xE000ED04": "0x00000003", "0xE000ED08": "0x08008000", "0xE000ED24": "0x00070000",
                "0xE000ED28": "0x00008200", "0xE000ED2C": "0x40000000", "0xE000ED30": "0x0",
                "0xE000ED34": "0x0", "0xE000ED38": "0x40020814", "0xE000ED3C": "0x0",
                hex(psp + 0): "0x1", hex(psp + 4): "0x2", hex(psp + 8): "0x3", hex(psp + 12): "0x4",
                hex(psp + 16): "0x12", hex(psp + 20): "0x08001901", hex(psp + 24): "0x08001A2C", hex(psp + 28): "0x61000000",
            },
        }),
        encoding="utf-8",
    )
    rep = decode_cortex_m_fault(MockBackend(snap))
    assert rep["has_fault"] is True
    assert rep["stack_used"] == "PSP"
    assert rep["fault_pc"] == "0x08001A2C"
    assert {"PRECISERR", "BFARVALID", "FORCED"} <= {f["flag"] for f in rep["findings"]}
