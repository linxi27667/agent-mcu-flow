"""Tests for multi-MCU targets/, 5 golden .ioc bases, STM32 & ESP32-S3 pilots, and 4-track scaffolder."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cubemx import audit_ioc, find_golden_base_ioc, parse_ioc
from agent_mcu_flow.esp32 import audit_esp32_pinmap
from agent_mcu_flow.hil_runner import run_hil_flow
from agent_mcu_flow.host_test import is_pure_host_source, select_host_sources
from agent_mcu_flow.scaffold import SUPPORTED_TRACKS, scaffold_project

REPO_ROOT = Path(__file__).resolve().parents[1]
STM32_BASE_IOC_DIR = REPO_ROOT / "targets" / "stm32" / "base-ioc"
STM32_PILOT_ROOT = REPO_ROOT / "examples" / "stm32f407-dual-track"
STM32_TRACK_B = STM32_PILOT_ROOT / "track_b_baremetal_reg"
ESP32_PILOT = REPO_ROOT / "examples" / "esp32s3-idf-pilot"

GOLDEN_IOC_EXPECTATIONS = [
    ("STM32F407ZET6_HSE8_168MHz_CMake.ioc", "STM32F407ZET6", 8.0, 168.0, 42.0, 84.0),
    ("STM32F407ZET6_HSE25_168MHz_CMake.ioc", "STM32F407ZET6", 25.0, 168.0, 42.0, 84.0),
    ("STM32F103C8T6_HSE8_72MHz_CMake.ioc", "STM32F103C8T6", 8.0, 72.0, 36.0, 72.0),
    ("STM32G431CBU6_HSE8_170MHz_CMake.ioc", "STM32G431CBU6", 8.0, 170.0, 170.0, 170.0),
    ("STM32H743VIT6_HSE25_480MHz_CMake.ioc", "STM32H743VIT6", 25.0, 480.0, 120.0, 120.0),
]


def test_targets_directory_metadata_and_assets() -> None:
    for target_id in ("stm32", "esp32", "mspm0", "ch32_riscv"):
        tdir = REPO_ROOT / "targets" / target_id
        meta_path = tdir / "target.json"
        assert meta_path.is_file(), f"Missing {meta_path}"
        assert (tdir / "README.md").is_file(), f"Missing README for {target_id}"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["id"] == target_id
        assert meta["family"] and meta["arch"] and meta["toolchains"] and meta["probes"]

    assert (REPO_ROOT / "targets" / "esp32" / "scripts" / "serial-capture.py").is_file()
    assert (REPO_ROOT / "targets" / "esp32" / "scripts" / "espidf-cycle.ps1").is_file()
    mspm0_tpl = json.loads(
        (REPO_ROOT / "targets" / "mspm0" / "hardware_spec.template.json").read_text(encoding="utf-8")
    )
    assert mspm0_tpl["mcu"] == "MSPM0G3507"
    assert mspm0_tpl["memory_budget"]["flash_kb"] == 128

    # Keep templates/base-ioc intact for backward compatibility
    assert (REPO_ROOT / "templates" / "base-ioc" / "STM32F407ZET6_HSE8_168MHz_CMake.ioc").is_file()
    assert (REPO_ROOT / "templates" / "base-ioc" / "STM32F407ZET6_HSE25_168MHz_CMake.ioc").is_file()


@pytest.mark.parametrize(
    ("filename", "mcu", "hse_mhz", "sysclk_mhz", "apb1_mhz", "apb2_mhz"),
    GOLDEN_IOC_EXPECTATIONS,
)
def test_five_golden_iocs_parse_swd_and_cmake(
    filename: str,
    mcu: str,
    hse_mhz: float,
    sysclk_mhz: float,
    apb1_mhz: float,
    apb2_mhz: float,
) -> None:
    ioc_path = STM32_BASE_IOC_DIR / filename
    assert ioc_path.is_file(), f"Missing golden .ioc: {ioc_path}"

    parsed = parse_ioc(ioc_path)
    issues = audit_ioc(parsed, require_cmake=True)
    assert issues == [], f"{filename}: {issues}"
    assert parsed["swd_enabled"] is True
    assert "cmake" in parsed["mcu"]["toolchain"].lower()
    assert parsed["mcu"]["cubemx_version"] == "6.16.1"
    assert parsed["clock"]["hse_mhz"] == hse_mhz
    assert parsed["clock"]["sysclk_mhz"] == sysclk_mhz
    assert parsed["clock"]["apb1_mhz"] == apb1_mhz
    assert parsed["clock"]["apb2_mhz"] == apb2_mhz

    found = find_golden_base_ioc(mcu, hse_mhz, sysclk_mhz)
    assert found is not None and found.name == filename


def test_stm32_pilot_upgrade_and_strict_arch(tmp_path: Path) -> None:
    spec = json.loads((STM32_PILOT_ROOT / "hardware_spec.json").read_text(encoding="utf-8"))
    assert spec["memory_budget"] == {
        "flash_kb": 512,
        "ram_kb": 128,
        "max_flash_pct": 85.0,
        "max_ram_pct": 85.0,
        "max_func_stack_bytes": 512,
    }

    cmake_txt = (STM32_TRACK_B / "CMakeLists.txt").read_text(encoding="utf-8")
    assert "-fstack-usage" in cmake_txt
    assert "application/safety_fsm.c" in cmake_txt
    assert (STM32_TRACK_B / "application" / "fsm_base.h").is_file()
    assert is_pure_host_source(STM32_TRACK_B / "application" / "safety_fsm.c", STM32_TRACK_B)
    assert is_pure_host_source(STM32_TRACK_B / "application" / "heartbeat.c", STM32_TRACK_B)

    manifest = json.loads((STM32_TRACK_B / "tests" / "host" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sources"] == ["application/heartbeat.c", "application/safety_fsm.c"]
    sources, _, _ = select_host_sources(STM32_TRACK_B)
    assert {s.name for s in sources} == {"heartbeat.c", "safety_fsm.c"}
    assert (STM32_TRACK_B / "tests" / "host" / "test_safety_fsm.c").is_file()

    rep = scan_architecture(STM32_TRACK_B)
    assert rep["errors"] == 0, rep
    assert rep["warnings"] == 0, rep

    hil_cfg_path = STM32_TRACK_B / "mcu_flow.json"
    hil_cfg = json.loads(hil_cfg_path.read_text(encoding="utf-8"))
    assert hil_cfg["target"] == "stm32"
    assert hil_cfg["hardware"]["expect_sysclk_mhz"] == 168
    assert hil_cfg["gates"]["arch_check"] is True
    assert "size_gate" in hil_cfg["gates"]

    hil_rep = run_hil_flow(hil_cfg_path, dry_run=True, evidence_dir=tmp_path / "stm32_hil")
    assert hil_rep["passed"] is True, hil_rep
    assert hil_rep["software_gates_passed"] is True


def test_esp32s3_pilot_pinmap_arch_and_hil(tmp_path: Path) -> None:
    pinmap_path = ESP32_PILOT / "docs" / "pinmap.json"
    pinmap = json.loads(pinmap_path.read_text(encoding="utf-8"))
    assert pinmap["variant"] == "esp32s3"
    assert pinmap["wifi_enabled"] is True

    pin_rep = audit_esp32_pinmap(pinmap)
    assert pin_rep["passed"] is True, pin_rep
    assert pin_rep["errors"] == 0, pin_rep
    assert pin_rep["warnings"] == 0, pin_rep

    arch_rep = scan_architecture(ESP32_PILOT)
    assert arch_rep["errors"] == 0, arch_rep
    assert arch_rep["warnings"] == 0, arch_rep

    assert is_pure_host_source(ESP32_PILOT / "application" / "safety_fsm.c", ESP32_PILOT)
    manifest = json.loads((ESP32_PILOT / "tests" / "host" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["sources"] == ["application/safety_fsm.c"]
    assert (ESP32_PILOT / "tests" / "host" / "test_safety_fsm.c").is_file()

    hil_cfg_path = ESP32_PILOT / "mcu_flow.json"
    hil_cfg = json.loads(hil_cfg_path.read_text(encoding="utf-8"))
    assert hil_cfg["target"] == "esp32"
    assert hil_cfg["gates"]["pinmap_path"] == "docs/pinmap.json"

    hil_rep = run_hil_flow(hil_cfg_path, dry_run=True, evidence_dir=tmp_path / "esp32_hil")
    assert hil_rep["passed"] is True, hil_rep
    assert hil_rep["software_gates_passed"] is True


@pytest.mark.parametrize(
    ("track", "mcu", "hse_mhz", "sysclk_mhz", "cmake_rel"),
    [
        ("stm32-cubemx-cmake", "STM32F407ZET6", 8.0, 168.0, "cmake/user_app.cmake"),
        ("stm32-baremetal-reg", "STM32F407ZET6", 8.0, 168.0, "CMakeLists.txt"),
        ("esp32-idf", "esp32s3", 40.0, 240.0, "main/CMakeLists.txt"),
        ("mspm0-baremetal", "MSPM0G3507", 32.0, 80.0, "CMakeLists.txt"),
    ],
)
def test_scaffold_all_four_tracks(
    tmp_path: Path,
    track: str,
    mcu: str,
    hse_mhz: float,
    sysclk_mhz: float,
    cmake_rel: str,
) -> None:
    assert track in SUPPORTED_TRACKS
    out = tmp_path / track
    res = scaffold_project(
        track=track,
        out_dir=out,
        name="demo_fw",
        mcu=mcu,
        hse_mhz=hse_mhz,
        sysclk_mhz=sysclk_mhz,
    )
    assert Path(res["out_dir"]).is_dir()

    spec = json.loads((out / "docs" / "hardware_spec.json").read_text(encoding="utf-8"))
    assert "memory_budget" in spec
    assert spec["memory_budget"]["max_func_stack_bytes"] == 512

    assert (out / "application" / "fsm_base.h").is_file()
    assert (out / "tests" / "host" / "test_heartbeat.c").is_file()
    assert (out / "tests" / "host" / "manifest.json").is_file()
    assert "-fstack-usage" in (out / cmake_rel).read_text(encoding="utf-8")

    arch_rep = scan_architecture(out)
    assert arch_rep["errors"] == 0, f"{track}: {arch_rep}"
    assert arch_rep["warnings"] == 0, f"{track}: {arch_rep}"

    if track == "esp32-idf":
        pin_rep = audit_esp32_pinmap(json.loads((out / "docs" / "pinmap.json").read_text(encoding="utf-8")))
        assert pin_rep["passed"] is True and pin_rep["warnings"] == 0, pin_rep

    hil_rep = run_hil_flow(out / "mcu_flow.json", dry_run=True, evidence_dir=tmp_path / f"ev_{track}")
    assert hil_rep["passed"] is True, f"{track}: {hil_rep}"


def test_real_hardware_bringup_checklist_exists() -> None:
    checklist = REPO_ROOT / "docs" / "REAL_HARDWARE_BRINGUP_CHECKLIST.md"
    assert checklist.is_file()
    text = checklist.read_text(encoding="utf-8")
    for token in (
        "STM32F407",
        "probe-list",
        "clock-check",
        "svd-read",
        "fault-decode",
        "ESP32-S3",
        "esp-pin-audit",
        "esp-fault-decode",
        "MSPM0G3507",
        "Cortex-M0+",
    ):
        assert token in text, f"Checklist missing '{token}'"
