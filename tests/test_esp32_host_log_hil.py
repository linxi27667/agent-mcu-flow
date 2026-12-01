"""Tests for ESP32 pinmap/fault decoding, host C test runner, FSM log analyzer, and declarative HIL runner."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_mcu_flow.esp32 import audit_esp32_pinmap, decode_esp32_fault
from agent_mcu_flow.hil_runner import SafetyLockError, run_hil_flow
from agent_mcu_flow.host_test import is_pure_host_source, run_host_tests, select_host_sources
from agent_mcu_flow.log_analyze import analyze_log


def test_esp32_pinmap_all_variants_and_traps() -> None:
    # 1. Clean ESP32-S3 WROOM pinmap
    clean = audit_esp32_pinmap({
        "variant": "ESP32-S3",
        "module": "WROOM-1-N16",
        "wifi_enabled": True,
        "pins": [
            {"gpio": 4, "function": "ADC1_CH3", "protocol_bus": "adc", "direction": "input"},
            {"gpio": 8, "function": "I2C_SDA", "protocol_bus": "i2c", "direction": "inout"},
            {"gpio": 9, "function": "I2C_SCL", "protocol_bus": "i2c", "direction": "inout"},
        ],
    })
    assert clean["passed"] is True
    assert clean["errors"] == 0

    # 2. Classic ESP32 traps: GPIO12 pull-up bricking, GPIO34 output, GPIO6 flash, GPIO25 ADC2+WiFi, dup GPIO4
    bad_esp32 = audit_esp32_pinmap({
        "variant": "esp32",
        "module": "WROOM",
        "wifi_enabled": True,
        "pins": [
            {"gpio": 12, "function": "SPI_MISO", "pull": "pull_up"},
            {"gpio": 34, "function": "LED", "direction": "output"},
            {"gpio": 6, "function": "FLASH_CLK"},
            {"gpio": 25, "function": "VBAT_ADC", "protocol_bus": "adc"},
            {"gpio": 4, "function": "SIG_A"},
            {"gpio": 4, "function": "SIG_B"},
        ],
    })
    codes = {i["code"] for i in bad_esp32["issues"]}
    assert bad_esp32["passed"] is False
    assert {"PIN_GPIO12_TRAP", "PIN_INPUT_ONLY", "PIN_FLASH", "PIN_ADC2_WIFI", "PIN_DUP"} <= codes

    # 3. ESP32-S3 Octal PSRAM (R8) reserves GPIO33-37
    s3_psram = audit_esp32_pinmap({
        "variant": "esp32s3",
        "module": "ESP32-S3-WROOM-1-N16R8",
        "pins": [{"gpio": 35, "function": "SPI_MOSI"}],
    })
    assert s3_psram["passed"] is False
    assert any(i["code"] == "PIN_PSRAM" for i in s3_psram["issues"])

    # 4. C3 / C6 / P4 strapping & flash checks
    c3_bad = audit_esp32_pinmap({"variant": "esp32c3", "pins": [{"gpio": 14, "function": "BAD_FLASH"}, {"gpio": 9, "function": "BTN"}]})
    assert any(i["code"] == "PIN_FLASH" for i in c3_bad["issues"])
    assert any(i["code"] == "PIN_STRAPPING" for i in c3_bad["issues"])

    p4_ok = audit_esp32_pinmap({"variant": "esp32p4", "pins": [{"gpio": 35, "function": "STRAP_SIG"}, {"gpio": 50, "function": "LED"}]})
    assert p4_ok["passed"] is True
    assert any(i["code"] == "PIN_STRAPPING" for i in p4_ok["issues"])


def test_esp32_fault_decode_guru_wdt_brownout_bootloop() -> None:
    crash_log = """
rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)
E (1204) task_wdt: Task watchdog got triggered. The following tasks/users did not reset the watchdog in time:
E (1204) task_wdt:  - motor_ctrl (CPU 1)
Guru Meditation Error: Core  1 panic'ed (LoadProhibited). Exception was unhandled.
Core  1 register dump:
PC      : 0x42001234  PS      : 0x00060030  A0      : 0x82001100  A1      : 0x3fc91200
EXCCAUSE: 0x0000001c  EXCVADDR: 0x00000004
Backtrace: 0x42001231:0x3fc91200 0x420010fd:0x3fc91220
Brownout detector was triggered
rst:0x10 (RTCWDT_RTC_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)
"""
    rep = decode_esp32_fault(crash_log, chip="esp32s3")
    assert rep["has_fault"] is True
    assert {"guru_meditation", "task_watchdog", "brownout", "boot_loop"} <= set(rep["categories"])
    assert rep["guru_meditation"]["core"] == 1
    assert rep["guru_meditation"]["exception"] == "LoadProhibited"
    assert rep["guru_meditation"]["excvaddr"] == "0x00000004"
    assert rep["backtrace_pcs"] == ["0x42001231", "0x420010fd"]
    assert rep["watchdog_tasks"] == [{"task": "motor_ctrl", "cpu": "1"}]


def test_log_analyze_fsm_timeline_and_dwell_times() -> None:
    sample = """
[BOOT] STM32F407ZET6 SYSCLK=168MHz BOOT_OK
[FSM] SAFETY IDLE -> PRECHECK reason=CMD_START t=100ms
[FSM] SAFETY PRECHECK -> ACTIVE reason=SENSORS_OK t=350ms
[WARN] Current spike near threshold
[FSM] SAFETY ACTIVE -> FAULT_LATCHED reason=ESTOP t=1350ms
"""
    rep = analyze_log(sample)
    assert rep["boot_count"] == 1
    assert rep["fsm"]["transition_count"] == 3
    mod = rep["fsm"]["modules"]["SAFETY"]
    assert mod["dwell_ms_by_state"]["PRECHECK"] == 250
    assert mod["dwell_ms_by_state"]["ACTIVE"] == 1000
    assert len(mod["fault_transitions"]) == 1
    assert rep["primary_issue"] == "fault_state"
    assert rep["passed"] is False


def test_host_test_source_filtering_and_no_compiler_handling(tmp_path: Path) -> None:
    (tmp_path / "application").mkdir()
    (tmp_path / "driver").mkdir()
    (tmp_path / "tests/host").mkdir(parents=True)
    (tmp_path / "driver/drv_gpio.h").write_text("#pragma once\nvoid Drv_Gpio(void);\n", encoding="utf-8")
    pure_c = tmp_path / "application/fsm.c"
    pure_c.write_text("#include <stdint.h>\nint fsm_step(int x) { return x + 1; }\n", encoding="utf-8")
    hw_c = tmp_path / "application/board_glue.c"
    hw_c.write_text('#include "drv_gpio.h"\nvoid glue(void) { Drv_Gpio(); }\n', encoding="utf-8")
    entry_c = tmp_path / "application/app_entry.c"
    entry_c.write_text("int App_Init(void) { return 0; }\n", encoding="utf-8")

    assert is_pure_host_source(pure_c, tmp_path) is True
    assert is_pure_host_source(hw_c, tmp_path) is False
    assert is_pure_host_source(entry_c, tmp_path) is False

    srcs, _, _ = select_host_sources(tmp_path)
    assert [s.name for s in srcs] == ["fsm.c"]

    with patch("agent_mcu_flow.host_test.find_host_c_compiler", return_value=None):
        rep = run_host_tests(tmp_path)
        assert rep["available"] is False
        assert rep["passed"] is False


def test_hil_runner_dry_run_and_safety_lock(tmp_path: Path) -> None:
    (tmp_path / "application").mkdir()
    (tmp_path / "application/fsm.c").write_text("int fsm_ok(void) { return 1; }\n", encoding="utf-8")
    cfg = tmp_path / "mcu_flow.json"
    cfg.write_text(
        json.dumps({
            "project": "demo_hil",
            "target": "stm32",
            "device": "STM32F407ZE",
            "build": {"system": "cmake", "preset": "Debug"},
            "gates": {"arch_check": True},
            "hardware": {
                "probe_serial": "12345678",
                "hse_mhz": 8,
                "expect_sysclk_mhz": 168,
                "capture_seconds": 5,
                "required_log_patterns": ["BOOT_OK"],
            },
            "external_capture_cmd": ["sigrok-cli", "-d", "fx2lafw", "-o", "{evidence_dir}/bus.sr"],
        }),
        encoding="utf-8",
    )

    # Without confirm_output_safe=True in real mode, SafetyLockError must be raised!
    with pytest.raises(SafetyLockError):
        run_hil_flow(cfg, confirm_output_safe=False, dry_run=False, evidence_dir=tmp_path / "ev_lock")
    assert (tmp_path / "ev_lock/manifest.json").is_file()

    # Dry-run executes software gates and skips hardware honestly
    manifest = run_hil_flow(cfg, dry_run=True, evidence_dir=tmp_path / "ev_dry")
    assert manifest["status"] == "dry_run_passed"
    assert manifest["software_gates_passed"] is True
    assert manifest["hardware_verified"] is False
    assert Path(manifest["manifest_path"]).is_file()
    assert Path(manifest["report_path"]).is_file()
    stage_map = {s["name"]: s["status"] for s in manifest["stages"]}
    assert stage_map["arch_check"] == "passed"
    assert stage_map["flash"] == "skipped"
    assert stage_map["clock_check"] == "skipped"
    assert stage_map["external_capture"] == "skipped"
