"""Zero-dependency stdio JSON-RPC 2.0 MCP Server exposing agent-mcu-flow v0.8 tools."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from agent_mcu_flow import __version__
from agent_mcu_flow.arch_check import run_cppcheck, scan_architecture
from agent_mcu_flow.ci_gen import (
    SUPPORTED_CI_FORMATS,
    SUPPORTED_CI_TARGETS,
    generate_ci_templates,
)
from agent_mcu_flow.cubemx import apply_cubemx_spec, audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.dual_build import run_keil_build, sync_dual_build
from agent_mcu_flow.elf_diff import diff_elf_builds, render_elf_diff_html, render_elf_diff_markdown
from agent_mcu_flow.env_detect import detect_environment
from agent_mcu_flow.esp32 import audit_esp32_pinmap, decode_esp32_fault
from agent_mcu_flow.hil_runner import run_hil_flow
from agent_mcu_flow.host_test import run_host_tests
from agent_mcu_flow.hygiene import check_repo_hygiene
from agent_mcu_flow.log_analyze import analyze_log
from agent_mcu_flow.pin_contract import (
    audit_pin_contract,
    codegen_board_pins,
    generate_board_pins_header,
)
from agent_mcu_flow.probe_rs import (
    SUPPORTED_BINARY_FORMATS,
    SUPPORTED_PROTOCOLS,
    SUPPORTED_RESET_METHODS,
    SUPPORTED_RTT_CHANNEL_MODES,
    ProbeRsBackend,
    capture_probe_rs_rtt,
    convert_probe_rs_rtt_to_jsonl,
    probe_rs_chip_info,
    probe_rs_download,
    probe_rs_info,
    probe_rs_reset,
)
from agent_mcu_flow.probes import list_probes
from agent_mcu_flow.rtos_audit import audit_rtos
from agent_mcu_flow.rtt_bridge import audit_rtt_file, audit_rtt_log
from agent_mcu_flow.scaffold import SUPPORTED_TRACKS, scaffold_project
from agent_mcu_flow.size_gate import evaluate_size_gate, resolve_memory_budget
from agent_mcu_flow.svd import (
    JLinkCommanderBackend,
    JLinkGdbBackend,
    MockBackend,
    analyze_stm32_clock,
    decode_cortex_m_fault,
    discover_svd,
    query_svd_payload,
    read_and_assert_registers,
)
from agent_mcu_flow.svd_diff import (
    diff_svd_snapshots,
    render_svd_diff_html,
    render_svd_diff_markdown,
)
from agent_mcu_flow.virtual_hil import (
    SUPPORTED_HIL_BACKENDS,
    SUPPORTED_VIRTUAL_BACKENDS,
    VirtualScenarioBackend,
    probe_velxio,
    run_velxio_hil_session,
    run_virtual_hil_scenario,
)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mcu_detect_env",
        "description": "Detect installed MCU toolchains (STM32CubeMX, CubeCLT, CMake, ARM-GCC/GDB, Keil, J-Link, ESP-IDF, probe-rs) and project files.",
        "inputSchema": {"type": "object", "properties": {"project_path": {"type": "string", "default": "."}}},
    },
    {
        "name": "mcu_probe_list",
        "description": "Enumerate connected J-Link probes (USB serials), ST-Link, probe-rs debuggers, and serial COM/tty ports with VID/PID classification.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "mcu_svd_query",
        "description": "Query official CMSIS-SVD peripheral/register/bitfield definitions offline before writing register code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "svd": {"type": "string"},
                "device": {"type": "string"},
                "peripheral": {"type": "string"},
                "register": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_svd_read",
        "description": "Read peripheral registers from target hardware (J-Link/GDB/probe-rs) or mock snapshot, decode SVD bitfields, and evaluate assertions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["jlink", "gdb", "probe-rs", "virtual", "mock"], "default": "jlink"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "svd": {"type": "string"},
                "mock_json": {"type": "string"},
                "scenario_path": {"type": "string"},
                "registers": {"type": "array", "items": {"type": "string"}},
                "expectations": {"type": "array", "items": {"type": "string"}},
                "halt": {"type": "boolean", "default": False},
            },
            "required": ["registers"],
        },
    },
    {
        "name": "mcu_clock_check",
        "description": "Read STM32 RCC & FLASH_ACR registers to verify real SYSCLK/HCLK/PCLK1/PCLK2 MHz and Flash wait states.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["jlink", "gdb", "probe-rs", "virtual", "mock"], "default": "jlink"},
                "family": {"type": "string"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "mock_json": {"type": "string"},
                "scenario_path": {"type": "string"},
                "hse_mhz": {"type": "number", "default": 8.0},
                "expect_sysclk_mhz": {"type": "number"},
            },
            "required": ["family"],
        },
    },
    {
        "name": "mcu_fault_decode",
        "description": "Decode ARM Cortex-M HardFault/BusFault/MemManage/UsageFault (auto-adapts Cortex-M0/M0+/M23 vs M3/M4/M7/M33 via CPUID) with PSP/MSP stacked frame and optional ELF line resolution.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["jlink", "gdb", "probe-rs", "virtual", "mock"], "default": "jlink"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "mock_json": {"type": "string"},
                "scenario_path": {"type": "string"},
                "core": {"type": "string"},
                "elf": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_ioc_audit",
        "description": "Parse STM32CubeMX .ioc (pins, clocks, DMA streams, FreeRTOS NVIC priorities & hooks) and cross-check against hardware_spec.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ioc_path": {"type": "string"},
                "hardware_spec": {"type": "string"},
                "require_cmake": {"type": "boolean", "default": False},
                "require_under_root": {"type": "boolean", "default": False},
                "out_md": {"type": "string"},
            },
            "required": ["ioc_path"],
        },
    },
    {
        "name": "mcu_cubemx_apply",
        "description": "Compile declarative hardware_spec.json + golden base .ioc into an ST UM1718 CubeMX CLI script and optionally execute headlessly with backup/rollback and diff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "base_ioc": {"type": "string"},
                "toolchain": {"type": "string", "default": "CMake"},
                "execute": {"type": "boolean", "default": False},
                "diff": {"type": "boolean", "default": False},
            },
            "required": ["spec_path", "out_dir"],
        },
    },
    {
        "name": "mcu_esp_pin_audit",
        "description": "Audit ESP32/S2/S3/C3/C6/P4 pinmap JSON for GPIO12 bricking traps, SPI Flash/PSRAM collisions, input-only misuse, ADC2+Wi-Fi conflicts, and strapping risks.",
        "inputSchema": {
            "type": "object",
            "properties": {"pinmap_path": {"type": "string"}, "pinmap": {"type": "object"}},
        },
    },
    {
        "name": "mcu_esp_fault_decode",
        "description": "Decode ESP32 serial crash logs (Guru Meditation, Backtrace, Task Watchdog, Brownout, heap failure, stack canary, boot loops) with optional ELF addr2line.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_path": {"type": "string"},
                "log_text": {"type": "string"},
                "chip": {"type": "string", "default": "esp32s3"},
                "elf": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_arch_check",
        "description": "Verify 3-layer embedded C architecture boundaries and embedded safety rules (SAFE001/MEM001/LOOP001 + optional explicit style, BSP-APP-TASK check & cppcheck).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "explicit_style": {"type": "boolean", "default": False},
                "bsp_layer_check": {"type": "boolean", "default": False},
                "cppcheck": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mcu_size_gate",
        "description": "Enforce Flash/RAM memory budgets from ELF32 sections, GCC -fstack-usage (*.su) bounds, and DMA SRAM vs CCMRAM/DTCM placement from ELF/.map.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "elf_path": {"type": "string"},
                "build_dir": {"type": "string"},
                "map_path": {"type": "string"},
                "mcu": {"type": "string"},
                "hardware_spec": {"type": "string"},
                "flash_kb": {"type": "number"},
                "ram_kb": {"type": "number"},
                "max_flash_pct": {"type": "number", "default": 85.0},
                "max_ram_pct": {"type": "number", "default": 85.0},
                "max_func_stack": {"type": "integer", "default": 512},
                "forbid_dynamic_stack": {"type": "boolean", "default": True},
                "dma_symbols": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "mcu_host_test",
        "description": "Compile and run native PC C11 unit tests under tests/host/ against pure-business application/ FSM sources.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_root": {"type": "string", "default": "."},
                "compiler": {"type": "string"},
                "test_dir": {"type": "string", "default": "tests/host"},
            },
        },
    },
    {
        "name": "mcu_log_analyze",
        "description": "Analyze RTT/serial logs to extract [BOOT] metadata, reconstruct [FSM] transition timelines/dwell times, and classify crashes/errors.",
        "inputSchema": {
            "type": "object",
            "properties": {"log_path": {"type": "string"}, "log_text": {"type": "string"}},
        },
    },
    {
        "name": "mcu_hil_run",
        "description": "Run a declarative mcu_flow.json closed-loop HIL verification pipeline and generate manifest.json + report.md.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "config_path": {"type": "string"},
                "backend": {"type": "string", "enum": list(SUPPORTED_HIL_BACKENDS)},
                "confirm_output_safe": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
                "skip_hardware": {"type": "boolean", "default": False},
                "evidence_dir": {"type": "string"},
            },
            "required": ["config_path"],
        },
    },
    {
        "name": "mcu_scaffold",
        "description": "Scaffold a standardized multi-MCU firmware project (STM32 CubeMX+CMake, STM32 CubeMX Dual-Build, STM32 Bare-Metal, ESP-IDF, or MSPM0 Bare-Metal).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "track": {"type": "string", "enum": list(SUPPORTED_TRACKS)},
                "out_dir": {"type": "string"},
                "name": {"type": "string", "default": "mcu_firmware"},
                "mcu": {"type": "string", "default": "STM32F407ZET6"},
                "hse_mhz": {"type": "number", "default": 8.0},
                "sysclk_mhz": {"type": "number", "default": 168.0},
                "force": {"type": "boolean", "default": False},
            },
            "required": ["track", "out_dir"],
        },
    },
    {
        "name": "mcu_pin_audit",
        "description": "Bidirectionally audit firmware pin macros and .ioc labels against hardware_spec.json/.enet truth to catch pin drift, duplicates, and reserved-pin misuse.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "truth_path": {"type": "string"},
                "firmware_path": {"type": "string"},
                "strict_missing": {"type": "boolean", "default": False},
                "emit_header": {"type": "string"},
            },
            "required": ["truth_path", "firmware_path"],
        },
    },
    {
        "name": "mcu_build_sync",
        "description": "Synchronize single-source build_sources.json with Keil5 .uvprojx (AC6/C11/MicroLIB) and CMake fragments (including multi-variant .hex outputs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_dir": {"type": "string", "default": "app"},
                "sources_file": {"type": "string"},
                "uvprojx_path": {"type": "string"},
                "ioc_path": {"type": "string"},
                "hardware_spec": {"type": "string"},
                "snapshot_md": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_keil_build",
        "description": "Headlessly invoke Keil UV4.exe on a .uvprojx file and return structured Error(s)/Warning(s) diagnostics.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "uvprojx_path": {"type": "string"},
                "uv4_exe": {"type": "string"},
                "target": {"type": "string"},
                "rebuild": {"type": "boolean", "default": False},
                "log_path": {"type": "string"},
            },
            "required": ["uvprojx_path"],
        },
    },
    {
        "name": "mcu_repo_hygiene",
        "description": "Verify repository hygiene: single-.ioc invariant, zero stray MXTmpFiles/nested CubeMX dirs, zero duplicate compile items, and intact USER CODE hooks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "expected_ioc": {"type": "string"},
                "allow_multiple_iocs": {"type": "boolean", "default": False},
                "bridge_checks": {"type": "object"},
            },
        },
    },
    {
        "name": "mcu_rtos_audit",
        "description": "Audit FreeRTOSConfig.h macros, dynamic task stack heap budget, NVIC preemption priorities for FromISR calls, and stack/malloc safety hooks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "default": "."},
                "config_path": {"type": "string"},
                "strict": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mcu_rtt_audit",
        "description": "Audit raw RTT logs or Pyqt_Rtt_Viewer v2.0 decode-log JSONL files for panics, boot/watchdog reset loops, log-level histograms, and channel stats.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "log_path": {"type": "string"},
                "log_text": {"type": "string"},
                "format": {"type": "string", "enum": ["auto", "raw", "jsonl"], "default": "auto"},
            },
        },
    },
    {
        "name": "mcu_probe_rs_info",
        "description": "Identify a connected target chip via `probe-rs mi info` / `info [--verbose]` or inspect built-in probe-rs chip metadata offline (`chip`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chip": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed_khz": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "verbose": {"type": "boolean", "default": False},
                "include_chip_details": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mcu_probe_rs_flash",
        "description": "Flash firmware via `probe-rs download` with safety-lock enforcement (requires confirm_output_safe=True or dry_run=True).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image_path": {"type": "string"},
                "chip": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed_khz": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "binary_format": {"type": "string", "enum": list(SUPPORTED_BINARY_FORMATS)},
                "base_address": {"type": "string"},
                "verify": {"type": "boolean", "default": True},
                "preverify": {"type": "boolean", "default": False},
                "chip_erase": {"type": "boolean", "default": False},
                "restore_unwritten": {"type": "boolean", "default": False},
                "start": {"type": "boolean", "default": False},
                "allow_erase_all": {"type": "boolean", "default": False},
                "confirm_output_safe": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["image_path", "chip"],
        },
    },
    {
        "name": "mcu_probe_rs_rtt",
        "description": "Capture RTT via `probe-rs attach`/`run` (or convert offline raw RTT text/file) into Pyqt_Rtt_Viewer v2.0 JSONL and optionally run rtt-audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["attach", "run"], "default": "attach"},
                "chip": {"type": "string"},
                "elf_path": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed_khz": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "scan_region": {"type": "string", "default": "ram"},
                "rtt_up_channels": {"type": "array", "items": {"type": "integer"}},
                "rtt_down_channel": {"type": "integer", "default": 0},
                "rtt_channel_mode": {"type": "string", "enum": list(SUPPORTED_RTT_CHANNEL_MODES), "default": "no-block-skip"},
                "duration_s": {"type": "number", "default": 5.0},
                "raw_text": {"type": "string"},
                "input_log_path": {"type": "string"},
                "out_raw_path": {"type": "string"},
                "out_jsonl_path": {"type": "string"},
                "run_audit": {"type": "boolean", "default": True},
                "confirm_output_safe": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mcu_probe_rs_reset",
        "description": "Reset target via `probe-rs reset` (pin or core method; supports dry_run).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chip": {"type": "string"},
                "probe": {"type": "string"},
                "protocol": {"type": "string", "enum": list(SUPPORTED_PROTOCOLS)},
                "speed_khz": {"type": "integer"},
                "connect_under_reset": {"type": "boolean", "default": False},
                "method": {"type": "string", "enum": list(SUPPORTED_RESET_METHODS)},
                "core": {"type": "integer", "default": 0},
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "mcu_virtual_hil_run",
        "description": "Execute a boardless virtual HIL scenario (`virtual` deterministic playbook/JSONL worker or `velxio` external bridge). Always keeps hardware_verified=false.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scenario_path": {"type": "string"},
                "scenario": {"type": "object"},
                "backend": {"type": "string", "enum": list(SUPPORTED_VIRTUAL_BACKENDS), "default": "virtual"},
                "firmware_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "velxio_url": {"type": "string"},
                "velxio_cli": {"type": "string"},
                "velxio_mcp_script": {"type": "string"},
                "timeout_s": {"type": "number", "default": 5.0},
                "probe_default_local": {"type": "boolean", "default": True},
                "allow_missing_image": {"type": "boolean"},
            },
        },
    },
    {
        "name": "mcu_velxio_probe",
        "description": "Probe external Velxio HTTP /health service, JSON-Lines CLI wrapper, or MCP script (never fabricates connectivity when offline).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "cli_path": {"type": "string"},
                "mcp_script": {"type": "string"},
                "timeout_s": {"type": "number", "default": 1.5},
                "probe_default_local": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "mcu_init_ci",
        "description": "Generate GitHub Actions workflow, Makefile, and Justfile firmware verification gates (size-gate, pin-audit, rtos-audit, arch-check, host-test, virtual-hil) for stm32, esp32, mspm0, or ch32v projects.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": list(SUPPORTED_CI_TARGETS)},
                "out_dir": {"type": "string"},
                "project_name": {"type": "string", "default": "mcu_firmware"},
                "mcu": {"type": "string"},
                "formats": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(SUPPORTED_CI_FORMATS)},
                },
                "firmware_dir": {"type": "string"},
                "hardware_spec": {"type": "string"},
                "build_dir": {"type": "string"},
                "elf_path": {"type": "string"},
                "map_path": {"type": "string"},
                "scenario_path": {"type": "string"},
                "include_rtos": {"type": "boolean"},
                "include_virtual_hil": {"type": "boolean", "default": True},
                "include_bsp_check": {"type": "boolean", "default": True},
                "include_pin_audit": {"type": "boolean", "default": True},
                "include_size_gate": {"type": "boolean", "default": True},
                "max_flash_pct": {"type": "number", "default": 85.0},
                "max_ram_pct": {"type": "number", "default": 80.0},
                "max_func_stack": {"type": "integer", "default": 1024},
                "python_version": {"type": "string", "default": "3.12"},
                "workflow_filename": {"type": "string", "default": "mcu-ci.yml"},
                "force": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["target"],
        },
    },
    {
        "name": "mcu_elf_diff",
        "description": "Compare two firmware builds (ELF32/.map + GCC -fstack-usage dirs) for Flash/RAM/per-symbol footprint deltas and stack regressions with CI failure budgets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "base_elf": {"type": "string"},
                "head_elf": {"type": "string"},
                "base_map": {"type": "string"},
                "head_map": {"type": "string"},
                "base_build_dir": {"type": "string"},
                "head_build_dir": {"type": "string"},
                "max_flash_delta_bytes": {"type": "integer"},
                "max_ram_delta_bytes": {"type": "integer"},
                "max_stack_delta_bytes": {"type": "integer"},
                "max_symbol_delta_bytes": {"type": "integer"},
                "max_func_stack_bytes": {"type": "integer"},
                "forbid_new_dynamic_stack": {"type": "boolean", "default": True},
                "top_n": {"type": "integer", "default": 15},
                "out_md": {"type": "string"},
                "out_html": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_svd_diff",
        "description": "Compare two MCU register snapshots (healthy vs faulty board) via CMSIS-SVD bitfield decoding with Bring-up root-cause diagnostics (RCC/NVIC/GPIO/DMA) and optional zero-CDN HTML+SVG report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "svd": {"type": "string"},
                "device": {"type": "string"},
                "good_snapshot": {"type": "string"},
                "bad_snapshot": {"type": "string"},
                "good_label": {"type": "string", "default": "good_board"},
                "bad_label": {"type": "string", "default": "faulty_board"},
                "peripherals": {"type": "array", "items": {"type": "string"}},
                "registers": {"type": "array", "items": {"type": "string"}},
                "ignore_fields": {"type": "array", "items": {"type": "string"}},
                "include_unchanged": {"type": "boolean", "default": False},
                "out_md": {"type": "string"},
                "out_html": {"type": "string"},
            },
            "required": ["good_snapshot", "bad_snapshot"],
        },
    },
    {
        "name": "mcu_pin_codegen",
        "description": "Generate verified C11 board_pins.h (with BOARD_PINS_SPEC_SHA256 provenance) and static pin-conflict report directly from hardware_spec.json, .enet, or CubeMX .ioc (supports check_only drift verification).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "truth_path": {"type": "string"},
                "out_path": {"type": "string"},
                "check_only": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
                "allow_reserved": {"type": "boolean", "default": False},
                "fail_on_conflict": {"type": "boolean", "default": True},
                "out_report": {"type": "string"},
            },
            "required": ["truth_path"],
        },
    },
]


def _make_backend(args: dict[str, Any]):
    mode = args.get("backend", "jlink")
    if mode == "mock":
        return MockBackend(args["mock_json"])
    if mode == "virtual":
        if not args.get("scenario_path"):
            raise ValueError("backend='virtual' requires scenario_path")
        return VirtualScenarioBackend(args["scenario_path"])
    if mode == "probe-rs":
        return ProbeRsBackend(
            device=args["device"],
            probe=args.get("probe") or args.get("usb_serial"),
            protocol=args.get("protocol", "swd"),
            speed_khz=args.get("speed"),
            connect_under_reset=bool(args.get("connect_under_reset", False)),
        )
    if mode == "gdb":
        return JLinkGdbBackend(device=args["device"], usb_serial=args.get("usb_serial"), elf_path=args.get("elf"))
    return JLinkCommanderBackend(device=args["device"], usb_serial=args.get("usb_serial"))


def dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "mcu_detect_env":
        return detect_environment(args.get("project_path", "."))
    if name == "mcu_probe_list":
        return list_probes()
    if name == "mcu_svd_query":
        svd = discover_svd(args.get("device"), args.get("svd"))
        if not svd:
            raise FileNotFoundError("SVD file not found")
        return query_svd_payload(svd, args.get("peripheral"), args.get("register"))
    if name == "mcu_svd_read":
        svd = discover_svd(args.get("device"), args.get("svd"))
        if not svd:
            raise FileNotFoundError("SVD file not found")
        return read_and_assert_registers(
            svd, _make_backend(args), args["registers"], expectations=args.get("expectations"), halt=bool(args.get("halt", False))
        )
    if name == "mcu_clock_check":
        return analyze_stm32_clock(
            args["family"], _make_backend(args), hse_mhz=float(args.get("hse_mhz", 8.0)), expect_sysclk_mhz=args.get("expect_sysclk_mhz")
        )
    if name == "mcu_fault_decode":
        return decode_cortex_m_fault(_make_backend(args), elf_path=args.get("elf"), core=args.get("core"))
    if name == "mcu_ioc_audit":
        parsed = parse_ioc(args["ioc_path"])
        spec = json.loads(Path(args["hardware_spec"]).read_text(encoding="utf-8-sig")) if args.get("hardware_spec") else None
        issues = audit_ioc(
            parsed,
            spec,
            require_cmake=bool(args.get("require_cmake", False)),
            require_under_root=bool(args.get("require_under_root", False)),
        )
        if args.get("out_md"):
            out_p = Path(args["out_md"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(render_ioc_markdown(parsed, issues), encoding="utf-8")
        return {"parsed": parsed, "issues": issues, "errors": sum(1 for i in issues if i["level"] == "E")}
    if name == "mcu_cubemx_apply":
        return apply_cubemx_spec(
            args["spec_path"],
            args["out_dir"],
            base_ioc=args.get("base_ioc"),
            toolchain=args.get("toolchain", "CMake"),
            execute=bool(args.get("execute", False)),
            diff=bool(args.get("diff", False)),
        )
    if name == "mcu_esp_pin_audit":
        pinmap = args.get("pinmap")
        if pinmap is None and args.get("pinmap_path"):
            pinmap = json.loads(Path(args["pinmap_path"]).read_text(encoding="utf-8-sig"))
        if not isinstance(pinmap, dict):
            raise ValueError("Provide pinmap_path or pinmap object")
        return audit_esp32_pinmap(pinmap)
    if name == "mcu_esp_fault_decode":
        text = args.get("log_text")
        if text is None and args.get("log_path"):
            text = Path(args["log_path"]).read_text(encoding="utf-8-sig", errors="replace")
        if text is None:
            raise ValueError("Provide log_path or log_text")
        return decode_esp32_fault(text, elf_path=args.get("elf"), chip=args.get("chip", "esp32s3"))
    if name == "mcu_arch_check":
        rep = scan_architecture(
            args.get("root", "."),
            check_explicit_style=bool(args.get("explicit_style", False)),
            bsp_layer_check=bool(args.get("bsp_layer_check", False)),
        )
        if args.get("cppcheck"):
            rep["cppcheck"] = run_cppcheck(args.get("root", "."))
        return rep
    if name == "mcu_size_gate":
        budget: dict[str, Any] = {}
        spec_mcu: str | None = None
        if args.get("hardware_spec"):
            spec = json.loads(Path(args["hardware_spec"]).read_text(encoding="utf-8-sig"))
            budget = resolve_memory_budget(dict(spec.get("memory_budget") or {}))
            spec_mcu = spec.get("mcu")
        return evaluate_size_gate(
            elf_path=args.get("elf_path"),
            build_dir=args.get("build_dir"),
            map_path=args.get("map_path"),
            mcu=args.get("mcu") or spec_mcu,
            flash_kb=args.get("flash_kb", budget.get("flash_kb")),
            ram_kb=args.get("ram_kb", budget.get("ram_kb")),
            max_flash_pct=float(args.get("max_flash_pct", budget.get("max_flash_pct", 85.0))),
            max_ram_pct=float(args.get("max_ram_pct", budget.get("max_ram_pct", 85.0))),
            max_func_stack=int(args.get("max_func_stack", budget.get("max_func_stack_bytes", 512))),
            forbid_dynamic_stack=bool(args.get("forbid_dynamic_stack", True)),
            dma_allowed_ranges=budget.get("dma_allowed_ranges"),
            dma_forbidden_ranges=budget.get("dma_forbidden_ranges"),
            dma_symbols=args.get("dma_symbols") or budget.get("dma_symbols"),
        )
    if name == "mcu_host_test":
        return run_host_tests(args.get("project_root", "."), compiler=args.get("compiler"), test_dir=args.get("test_dir", "tests/host"))
    if name == "mcu_log_analyze":
        text = args.get("log_text")
        if text is None and args.get("log_path"):
            text = Path(args["log_path"]).read_text(encoding="utf-8-sig", errors="replace")
        if text is None:
            raise ValueError("Provide log_path or log_text")
        return analyze_log(text)
    if name == "mcu_hil_run":
        return run_hil_flow(
            args["config_path"],
            confirm_output_safe=bool(args.get("confirm_output_safe", False)),
            dry_run=bool(args.get("dry_run", False)),
            skip_hardware=bool(args.get("skip_hardware", False)),
            evidence_dir=args.get("evidence_dir"),
            backend=args.get("backend"),
        )
    if name == "mcu_scaffold":
        return scaffold_project(
            track=args["track"],
            out_dir=args["out_dir"],
            name=args.get("name", "mcu_firmware"),
            mcu=args.get("mcu", "STM32F407ZET6"),
            hse_mhz=float(args.get("hse_mhz", 8.0)),
            sysclk_mhz=float(args.get("sysclk_mhz", 168.0)),
            force=bool(args.get("force", False)),
        )
    if name == "mcu_pin_audit":
        if args.get("emit_header"):
            generate_board_pins_header(args["truth_path"], out_path=args["emit_header"])
        return audit_pin_contract(
            args["truth_path"],
            args["firmware_path"],
            strict_missing=bool(args.get("strict_missing", False)),
        )
    if name == "mcu_build_sync":
        return sync_dual_build(
            args.get("app_dir", "app"),
            sources_file=args.get("sources_file"),
            uvprojx_path=args.get("uvprojx_path"),
            ioc_path=args.get("ioc_path"),
            hardware_spec=args.get("hardware_spec"),
            snapshot_md=args.get("snapshot_md"),
        )
    if name == "mcu_keil_build":
        return run_keil_build(
            args["uvprojx_path"],
            uv4_exe=args.get("uv4_exe"),
            target=args.get("target"),
            rebuild=bool(args.get("rebuild", False)),
            log_path=args.get("log_path"),
        )
    if name == "mcu_repo_hygiene":
        return check_repo_hygiene(
            args.get("root", "."),
            expected_ioc=args.get("expected_ioc"),
            allow_multiple_iocs=bool(args.get("allow_multiple_iocs", False)),
            bridge_checks=args.get("bridge_checks"),
        )
    if name == "mcu_rtos_audit":
        return audit_rtos(
            args.get("root", "."),
            config_path=args.get("config_path"),
            strict=bool(args.get("strict", False)),
        )
    if name == "mcu_rtt_audit":
        text = args.get("log_text")
        fmt = str(args.get("format", "auto"))
        if text is None and args.get("log_path"):
            return audit_rtt_file(args["log_path"], fmt=fmt)
        if text is None:
            raise ValueError("Provide log_path or log_text")
        return audit_rtt_log(text, fmt=fmt)
    if name == "mcu_probe_rs_info":
        if args.get("chip"):
            return probe_rs_chip_info(args["chip"])
        return probe_rs_info(
            probe=args.get("probe"),
            protocol=args.get("protocol"),
            speed_khz=args.get("speed_khz"),
            connect_under_reset=bool(args.get("connect_under_reset", False)),
            verbose=bool(args.get("verbose", False)),
            include_chip_details=bool(args.get("include_chip_details", False)),
        )
    if name == "mcu_probe_rs_flash":
        return probe_rs_download(
            args["image_path"],
            args["chip"],
            confirm_output_safe=bool(args.get("confirm_output_safe", False)),
            dry_run=bool(args.get("dry_run", False)),
            probe=args.get("probe"),
            protocol=args.get("protocol"),
            speed_khz=args.get("speed_khz"),
            connect_under_reset=bool(args.get("connect_under_reset", False)),
            verify=bool(args.get("verify", True)),
            preverify=bool(args.get("preverify", False)),
            chip_erase=bool(args.get("chip_erase", False)),
            restore_unwritten=bool(args.get("restore_unwritten", False)),
            binary_format=args.get("binary_format"),
            base_address=args.get("base_address"),
            start=bool(args.get("start", False)),
            allow_erase_all=bool(args.get("allow_erase_all", False)),
        )
    if name == "mcu_probe_rs_rtt":
        raw_text = args.get("raw_text")
        if raw_text is None and args.get("input_log_path"):
            raw_text = Path(args["input_log_path"]).read_text(encoding="utf-8-sig", errors="replace")
        if raw_text is not None:
            up_chs = args.get("rtt_up_channels")
            default_ch = int(up_chs[0]) if up_chs else 0
            return convert_probe_rs_rtt_to_jsonl(
                raw_text,
                out_jsonl_path=args.get("out_jsonl_path"),
                default_channel=default_ch,
                run_audit=bool(args.get("run_audit", True)),
            )
        return capture_probe_rs_rtt(
            mode=str(args.get("mode", "attach")),
            chip=args.get("chip"),
            elf_path=args.get("elf_path"),
            probe=args.get("probe"),
            protocol=args.get("protocol"),
            speed_khz=args.get("speed_khz"),
            connect_under_reset=bool(args.get("connect_under_reset", False)),
            scan_region=args.get("scan_region", "ram"),
            rtt_up_channels=args.get("rtt_up_channels"),
            rtt_down_channel=int(args.get("rtt_down_channel", 0)),
            rtt_channel_mode=str(args.get("rtt_channel_mode", "no-block-skip")),
            duration_s=float(args.get("duration_s", 5.0)),
            out_raw_path=args.get("out_raw_path"),
            out_jsonl_path=args.get("out_jsonl_path"),
            confirm_output_safe=bool(args.get("confirm_output_safe", False)),
            dry_run=bool(args.get("dry_run", False)),
            run_audit=bool(args.get("run_audit", True)),
        )
    if name == "mcu_probe_rs_reset":
        return probe_rs_reset(
            chip=args.get("chip"),
            probe=args.get("probe"),
            protocol=args.get("protocol"),
            speed_khz=args.get("speed_khz"),
            connect_under_reset=bool(args.get("connect_under_reset", False)),
            method=args.get("method"),
            core=int(args.get("core", 0)),
            dry_run=bool(args.get("dry_run", False)),
        )
    if name == "mcu_virtual_hil_run":
        target_input = args.get("scenario") if args.get("scenario") is not None else args.get("scenario_path")
        if target_input is None:
            raise ValueError("Provide scenario_path or scenario object")
        bk = str(args.get("backend", "virtual")).strip().lower()
        if bk == "velxio":
            return run_velxio_hil_session(
                target_input,
                firmware_path=args.get("firmware_path"),
                url=args.get("velxio_url"),
                cli_path=args.get("velxio_cli"),
                mcp_script=args.get("velxio_mcp_script"),
                timeout_s=float(args.get("timeout_s", 5.0)),
                probe_default_local=bool(args.get("probe_default_local", True)),
                allow_missing_image=args.get("allow_missing_image"),
                out_dir=args.get("out_dir"),
            )
        return run_virtual_hil_scenario(
            target_input,
            firmware_path=args.get("firmware_path"),
            out_dir=args.get("out_dir"),
            allow_missing_image=args.get("allow_missing_image"),
        )
    if name == "mcu_velxio_probe":
        return probe_velxio(
            url=args.get("url"),
            cli_path=args.get("cli_path"),
            mcp_script=args.get("mcp_script"),
            timeout_s=float(args.get("timeout_s", 1.5)),
            probe_default_local=bool(args.get("probe_default_local", True)),
        )
    if name == "mcu_init_ci":
        return generate_ci_templates(
            args["target"],
            out_dir=args.get("out_dir"),
            project_name=str(args.get("project_name", "mcu_firmware")),
            mcu=args.get("mcu"),
            formats=args.get("formats"),
            firmware_dir=args.get("firmware_dir"),
            hardware_spec=args.get("hardware_spec"),
            build_dir=args.get("build_dir"),
            elf_path=args.get("elf_path"),
            map_path=args.get("map_path"),
            scenario_path=args.get("scenario_path"),
            include_rtos=args.get("include_rtos"),
            include_virtual_hil=bool(args.get("include_virtual_hil", True)),
            include_bsp_check=bool(args.get("include_bsp_check", True)),
            include_pin_audit=bool(args.get("include_pin_audit", True)),
            include_size_gate=bool(args.get("include_size_gate", True)),
            max_flash_pct=float(args.get("max_flash_pct", 85.0)),
            max_ram_pct=float(args.get("max_ram_pct", 80.0)),
            max_func_stack=int(args.get("max_func_stack", 1024)),
            python_version=str(args.get("python_version", "3.12")),
            workflow_filename=str(args.get("workflow_filename", "mcu-ci.yml")),
            force=bool(args.get("force", False)),
            dry_run=bool(args.get("dry_run", False)),
        )
    if name == "mcu_elf_diff":
        rep = diff_elf_builds(
            base_elf=args.get("base_elf"),
            head_elf=args.get("head_elf"),
            base_map=args.get("base_map"),
            head_map=args.get("head_map"),
            base_build_dir=args.get("base_build_dir"),
            head_build_dir=args.get("head_build_dir"),
            max_flash_delta_bytes=args.get("max_flash_delta_bytes", args.get("max_flash_delta")),
            max_ram_delta_bytes=args.get("max_ram_delta_bytes", args.get("max_ram_delta")),
            max_stack_delta_bytes=args.get("max_stack_delta_bytes", args.get("max_stack_delta")),
            max_symbol_delta_bytes=args.get("max_symbol_delta_bytes", args.get("max_symbol_delta")),
            max_func_stack_bytes=args.get("max_func_stack_bytes", args.get("max_func_stack")),
            forbid_new_dynamic_stack=bool(args.get("forbid_new_dynamic_stack", True)),
            top_n=int(args.get("top_n", 15)),
        )
        if args.get("out_md"):
            out_p = Path(args["out_md"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(render_elf_diff_markdown(rep), encoding="utf-8", newline="\n")
            rep["out_md"] = str(out_p.resolve())
        if args.get("out_html"):
            out_h = Path(args["out_html"])
            out_h.parent.mkdir(parents=True, exist_ok=True)
            out_h.write_text(render_elf_diff_html(rep), encoding="utf-8", newline="\n")
            rep["out_html"] = str(out_h.resolve())
        return rep
    if name == "mcu_svd_diff":
        svd = discover_svd(args.get("device"), args.get("svd"))
        if not svd:
            raise FileNotFoundError("SVD file not found")
        rep = diff_svd_snapshots(
            svd,
            args["good_snapshot"],
            args["bad_snapshot"],
            peripherals=args.get("peripherals"),
            registers=args.get("registers"),
            ignore_fields=args.get("ignore_fields"),
            include_unchanged=bool(args.get("include_unchanged", False)),
            good_label=str(args.get("good_label", "good_board")),
            bad_label=str(args.get("bad_label", "faulty_board")),
        )
        if args.get("out_md"):
            out_p = Path(args["out_md"])
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(render_svd_diff_markdown(rep), encoding="utf-8", newline="\n")
            rep["out_md"] = str(out_p.resolve())
        if args.get("out_html"):
            out_h = Path(args["out_html"])
            out_h.parent.mkdir(parents=True, exist_ok=True)
            out_h.write_text(render_svd_diff_html(rep), encoding="utf-8", newline="\n")
            rep["out_html"] = str(out_h.resolve())
        return rep
    if name == "mcu_pin_codegen":
        return codegen_board_pins(
            args["truth_path"],
            out_path=args.get("out_path"),
            check_only=bool(args.get("check_only", False)),
            dry_run=bool(args.get("dry_run", False)),
            allow_reserved=bool(args.get("allow_reserved", False)),
            fail_on_conflict=bool(args.get("fail_on_conflict", True)),
            out_report=args.get("out_report"),
        )
    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-mcu-flow", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params", {})
        tname = params.get("name", "")
        targs = params.get("arguments", {}) or {}
        try:
            payload = dispatch_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": f"[ERROR] {exc}"}], "isError": True},
            }
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
