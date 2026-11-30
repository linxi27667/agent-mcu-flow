"""Tests for declarative CubeMX CLI planner, golden base .ioc discovery, and .ioc hardware auditing."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_mcu_flow.cubemx import (
    apply_cubemx_spec,
    audit_ioc,
    compile_cubemx_script,
    find_golden_base_ioc,
    parse_ioc,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PILOT_SPEC = REPO_ROOT / "examples" / "stm32f407-dual-track" / "hardware_spec.json"
PILOT_IOC = REPO_ROOT / "examples" / "stm32f407-dual-track" / "track_a_cubemx_cmake" / "stm32f407_pilot.ioc"


def test_find_golden_base_ioc() -> None:
    base8 = find_golden_base_ioc("STM32F407ZET6", 8.0, 168.0)
    assert base8 is not None and "HSE8" in base8.name
    base25 = find_golden_base_ioc("STM32F407ZET6", 25.0, 168.0)
    assert base25 is not None and "HSE25" in base25.name


def test_pilot_ioc_passes_hardware_spec_audit() -> None:
    spec = json.loads(PILOT_SPEC.read_text(encoding="utf-8"))
    parsed = parse_ioc(PILOT_IOC)
    issues = audit_ioc(parsed, spec, require_cmake=True)
    assert issues == []
    assert parsed["swd_enabled"] is True
    assert parsed["clock"]["sysclk_mhz"] == 168.0
    assert parsed["clock"]["hse_mhz"] == 8.0


def test_audit_catches_hse_swd_pin_and_toolchain_errors(tmp_path: Path) -> None:
    spec = json.loads(PILOT_SPEC.read_text(encoding="utf-8"))
    bad_ioc = tmp_path / "bad.ioc"
    bad_ioc.write_text(
        "\n".join([
            "Mcu.UserName=STM32F407ZETx",
            "ProjectManager.TargetToolchain=MDK-ARM V5.32",
            "RCC.HSE_VALUE=25000000",
            "PA9.Signal=TIM1_CH2",
            "PG2.Signal=GPIO_Output",
        ]),
        encoding="utf-8",
    )
    issues = audit_ioc(parse_ioc(bad_ioc), spec, require_cmake=True)
    codes = {i["code"] for i in issues}
    assert {"SWD001", "TOOL001", "CLK001", "PIN002"} <= codes


def test_declarative_cubemx_script_generation(tmp_path: Path) -> None:
    plan = apply_cubemx_spec(PILOT_SPEC, tmp_path, execute=False)
    assert plan["executed"] is False
    assert plan["base_ioc"] is not None and "HSE8" in plan["base_ioc"]
    script = plan["script"]
    assert "config load" in script
    assert "set mode USART1 Asynchronous" in script
    assert "set ip parameters USART1 BaudRate 115200" in script
    assert "set pin PA9 USART1_TX" in script
    assert "set pin PG2 GPIO_Output" in script
    assert 'set gpio parameters PG2 GPIO_Label "LED_RUN"' in script
    assert 'project toolchain "CMake"' in script
    assert "project generate" in script
    assert (tmp_path / "docs" / "cubemx_apply.script").is_file()


def test_declarative_cubemx_rejects_missing_swd_or_duplicate_pin(tmp_path: Path) -> None:
    no_swd = {"mcu": "STM32F407ZET6", "pins": [{"pin": "PG2", "signal": "GPIO_Output"}]}
    with pytest.raises(ValueError, match="SWD"):
        compile_cubemx_script(no_swd, base_ioc=None, out_dir=tmp_path)

    dup_pin = {
        "mcu": "STM32F407ZET6",
        "pins": [
            {"pin": "PA13", "signal": "SYS_JTMS-SWDIO"},
            {"pin": "PA9", "signal": "USART1_TX"},
            {"pin": "PA9", "signal": "TIM1_CH2"},
        ],
    }
    with pytest.raises(ValueError, match="Duplicate pin"):
        compile_cubemx_script(dup_pin, base_ioc=None, out_dir=tmp_path)
