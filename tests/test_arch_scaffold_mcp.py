"""Tests for 3-layer architecture checker, 3-track scaffolder, pilot compliance, CLI, and stdio MCP server."""
from __future__ import annotations

import json
from pathlib import Path

from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.scaffold import scaffold_project

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pilot_both_tracks_pass_strict_arch_gate() -> None:
    for rel in (
        "examples/stm32f407-dual-track/track_a_cubemx_cmake",
        "examples/stm32f407-dual-track/track_b_baremetal_reg",
    ):
        rep = scan_architecture(REPO_ROOT / rel)
        assert rep["errors"] == 0, f"{rel}: {rep}"
        assert rep["warnings"] == 0, f"{rel}: {rep}"


def test_arch_checker_catches_reverse_driver_dependency(tmp_path: Path) -> None:
    (tmp_path / "application").mkdir()
    (tmp_path / "driver").mkdir()
    (tmp_path / "application/motor.h").write_text("#pragma once\nvoid Motor_Run(void);\n", encoding="utf-8")
    (tmp_path / "driver/drv_pwm.c").write_text('#include "motor.h"\nvoid Drv_Pwm_Init(void) {}\n', encoding="utf-8")
    rep = scan_architecture(tmp_path)
    assert rep["errors"] == 1
    assert rep["issues"][0]["code"] == "DEP001"


def test_scaffold_all_three_tracks(tmp_path: Path) -> None:
    for track, mcu in (
        ("stm32-cubemx-cmake", "STM32F407ZET6"),
        ("stm32-baremetal-reg", "STM32F407ZET6"),
        ("esp32-idf", "esp32s3"),
    ):
        out = tmp_path / track
        res = scaffold_project(track=track, out_dir=out, name="demo_fw", mcu=mcu)
        assert Path(res["out_dir"]).is_dir()
        rep = scan_architecture(out)
        assert rep["errors"] == 0, f"{track}: {rep}"


def test_mcp_protocol_initialize_list_and_call() -> None:
    init = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None and init["result"]["serverInfo"]["name"] == "agent-mcu-flow"

    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    names = {t["name"] for t in listed["result"]["tools"]}
    assert {
        "mcu_detect_env",
        "mcu_probe_list",
        "mcu_svd_query",
        "mcu_svd_read",
        "mcu_clock_check",
        "mcu_fault_decode",
        "mcu_ioc_audit",
        "mcu_cubemx_apply",
        "mcu_esp_pin_audit",
        "mcu_esp_fault_decode",
        "mcu_arch_check",
        "mcu_size_gate",
        "mcu_host_test",
        "mcu_log_analyze",
        "mcu_hil_run",
        "mcu_scaffold",
    } <= names

    called = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "mcu_arch_check",
            "arguments": {"root": str(REPO_ROOT / "examples/stm32f407-dual-track/track_b_baremetal_reg")},
        },
    })
    assert called is not None and called["result"]["isError"] is False
    payload = json.loads(called["result"]["content"][0]["text"])
    assert payload["errors"] == 0


def test_cli_detect_and_ioc_audit(capsys) -> None:
    rc = cli_main(["detect", str(REPO_ROOT), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert "tools" in out and "projects" in out

    rc2 = cli_main([
        "ioc-audit",
        str(REPO_ROOT / "examples/stm32f407-dual-track/track_a_cubemx_cmake/stm32f407_pilot.ioc"),
        "--hardware-spec",
        str(REPO_ROOT / "examples/stm32f407-dual-track/hardware_spec.json"),
        "--require-cmake",
        "--json",
    ])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["errors"] == 0
