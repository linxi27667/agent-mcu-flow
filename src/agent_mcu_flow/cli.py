"""Unified CLI entrypoint (`agent-mcu`) for agent-mcu-flow v0.8."""
from __future__ import annotations

import argparse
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
from agent_mcu_flow.mcp_server import serve_stdio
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


def _emit(payload: Any, as_json: bool = True) -> None:
    if as_json or not isinstance(payload, str):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(payload)


def _hw_backend(args: argparse.Namespace):
    if args.backend == "mock":
        if not args.mock_json:
            raise ValueError("--backend mock requires --mock-json")
        return MockBackend(args.mock_json)
    if args.backend == "virtual":
        if not getattr(args, "scenario", None):
            raise ValueError("--backend virtual requires --scenario <scenario.json>")
        return VirtualScenarioBackend(args.scenario)
    if not args.device:
        raise ValueError("Hardware backend requires --device")
    if args.backend == "probe-rs":
        return ProbeRsBackend(
            device=args.device,
            probe=getattr(args, "probe", None) or args.usb_serial,
            protocol=getattr(args, "protocol", None) or args.interface.lower(),
            speed_khz=args.speed,
            connect_under_reset=bool(getattr(args, "connect_under_reset", False)),
        )
    if args.backend == "gdb":
        return JLinkGdbBackend(
            device=args.device, interface=args.interface, speed=args.speed,
            usb_serial=args.usb_serial, elf_path=getattr(args, "elf", None),
        )
    return JLinkCommanderBackend(device=args.device, interface=args.interface, speed=args.speed, usb_serial=args.usb_serial)


def _add_hw_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--backend", choices=["jlink", "gdb", "probe-rs", "virtual", "mock"], default="jlink")
    p.add_argument("--device", help="Target MCU device (e.g. STM32F407ZE)")
    p.add_argument("--interface", choices=["SWD", "JTAG"], default="SWD")
    p.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS), help="Optional probe-rs wire protocol (swd|jtag|cjtag)")
    p.add_argument("--speed", type=int, default=4000)
    p.add_argument("--usb-serial", help="Explicit J-Link probe serial (or probe-rs fallback selector)")
    p.add_argument("--probe", help="Explicit probe-rs selector (VID:PID[:Serial] or dev://...)")
    p.add_argument("--connect-under-reset", action="store_true", help="Assert reset while attaching (probe-rs)")
    p.add_argument("--mock-json", help="Offline register snapshot JSON")
    p.add_argument("--scenario", help="Virtual HIL scenario JSON (for --backend virtual)")
    p.add_argument("--json", action="store_true", help="Emit JSON output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-mcu", description="AI-native multi-MCU workflow & HIL verification CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect MCU toolchains, probes, SVD files, and projects")
    p_det.add_argument("project_path", nargs="?", default=".")
    p_det.add_argument("--json", action="store_true")

    p_prb = sub.add_parser("probe-list", help="Enumerate connected J-Link/ST-Link/probe-rs probes and USB serial ports")
    p_prb.add_argument("--json", action="store_true")

    p_sq = sub.add_parser("svd-query", help="Query CMSIS-SVD register/bitfield layout offline")
    p_sq.add_argument("--svd")
    p_sq.add_argument("--device")
    p_sq.add_argument("-p", "--peripheral")
    p_sq.add_argument("-r", "--register")
    p_sq.add_argument("--json", action="store_true")

    p_sr = sub.add_parser("svd-read", help="Read hardware/snapshot registers and evaluate SVD assertions")
    _add_hw_args(p_sr)
    p_sr.add_argument("--svd")
    p_sr.add_argument("-r", "--registers", nargs="+", required=True)
    p_sr.add_argument("-e", "--expect", action="append", default=[])
    p_sr.add_argument("--halt", action="store_true")

    p_sd = sub.add_parser(
        "svd-diff",
        help="Compare two MCU register snapshots (healthy vs faulty board) via CMSIS-SVD bitfields & Bring-up diagnostics",
    )
    p_sd.add_argument("--svd", help="Path to CMSIS-SVD XML file")
    p_sd.add_argument("--device", help="MCU device name for automatic SVD discovery")
    p_sd.add_argument("--good", "--base", dest="good_snapshot", type=Path, required=True, help="Healthy/reference board register snapshot (JSON or text dump)")
    p_sd.add_argument("--bad", "--head", dest="bad_snapshot", type=Path, required=True, help="Faulty/target board register snapshot (JSON or text dump)")
    p_sd.add_argument("--good-label", default="good_board", help="Display label for reference snapshot")
    p_sd.add_argument("--bad-label", default="faulty_board", help="Display label for faulty/target snapshot")
    p_sd.add_argument("-p", "--peripherals", nargs="+", help="Optional peripheral filter list (e.g. RCC GPIOA DMA1)")
    p_sd.add_argument("-r", "--registers", nargs="+", help="Optional register filter list (e.g. RCC.CFGR GPIOA.MODER)")
    p_sd.add_argument("--ignore-field", action="append", default=[], help="Volatile bitfield to ignore (repeatable, e.g. USART1.SR.TXE)")
    p_sd.add_argument("--include-unchanged", action="store_true", help="Include unchanged registers in output")
    p_sd.add_argument("--fail-on-diff", action="store_true", help="Return exit code 2 when any register/bitfield differs")
    p_sd.add_argument("--out-md", type=Path, help="Optional Markdown diagnostic report path")
    p_sd.add_argument("--out-html", type=Path, help="Optional zero-CDN offline HTML+SVG diagnostic report path")
    p_sd.add_argument("--json", action="store_true")

    p_clk = sub.add_parser("clock-check", help="Verify STM32 RCC + FLASH_ACR real frequencies")
    _add_hw_args(p_clk)
    p_clk.add_argument("--family", help="STM32 family (STM32F4/F1/G4/L4/H7/F0)")
    p_clk.add_argument("--hse-mhz", type=float, default=8.0)
    p_clk.add_argument("--expect-sysclk-mhz", type=float)
    p_clk.add_argument("--tolerance-mhz", type=float, default=0.5)
    p_clk.add_argument("--strict-warnings", action="store_true")

    p_flt = sub.add_parser("fault-decode", help="Decode Cortex-M HardFault/BusFault/UsageFault (auto-adapts M0+/M4/M7/M33)")
    _add_hw_args(p_flt)
    p_flt.add_argument("--core", help="Optional explicit Cortex-M core (cortex-m0, cortex-m0+, cortex-m3, cortex-m4, cortex-m7, cortex-m23, cortex-m33)")
    p_flt.add_argument("--elf", help="Optional ELF path for addr2line source resolution")

    p_ioc = sub.add_parser("ioc-audit", help="Parse .ioc and cross-audit against hardware_spec.json")
    p_ioc.add_argument("ioc", type=Path)
    p_ioc.add_argument("--hardware-spec", type=Path)
    p_ioc.add_argument("--require-cmake", action="store_true")
    p_ioc.add_argument("--require-under-root", action="store_true")
    p_ioc.add_argument("--out-md", type=Path)
    p_ioc.add_argument("--json", action="store_true")

    p_cm = sub.add_parser("cubemx-apply", help="Compile hardware_spec.json into UM1718 CubeMX CLI script and optionally execute")
    p_cm.add_argument("spec", type=Path, help="Path to hardware_spec.json")
    p_cm.add_argument("--out-dir", type=Path, required=True)
    p_cm.add_argument("--base-ioc", type=Path)
    p_cm.add_argument("--toolchain", default="CMake")
    p_cm.add_argument("--execute", action="store_true", help="Invoke STM32CubeMX -q headlessly with backup/rollback")
    p_cm.add_argument("--diff", action="store_true", help="Include before/after .ioc diff")
    p_cm.add_argument("--cubemx-exe")
    p_cm.add_argument("--json", action="store_true")

    p_epin = sub.add_parser("esp-pin-audit", help="Audit ESP32/S2/S3/C3/C6/P4 pinmap JSON for hardware traps")
    p_epin.add_argument("pinmap", type=Path)
    p_epin.add_argument("--json", action="store_true")

    p_eflt = sub.add_parser("esp-fault-decode", help="Decode ESP32 serial crash / Guru Meditation / WDT log")
    p_eflt.add_argument("log_file", type=Path)
    p_eflt.add_argument("--chip", default="esp32s3")
    p_eflt.add_argument("--elf")
    p_eflt.add_argument("--json", action="store_true")

    p_arch = sub.add_parser("arch-check", help="Run 3-layer C architecture and embedded safety gate")
    p_arch.add_argument("root", nargs="?", default=".")
    p_arch.add_argument("--strict", action="store_true")
    p_arch.add_argument("--explicit-style", action="store_true", help="Warn on implicit !x or if(x) boolean checks")
    p_arch.add_argument("--bsp-layer-check", action="store_true", help="Forbid vendor HAL includes inside bsp_*.c/h files")
    p_arch.add_argument("--cppcheck", action="store_true", help="Also run cppcheck if installed")
    p_arch.add_argument("--json", action="store_true")

    p_sz = sub.add_parser("size-gate", help="Enforce ELF32 Flash/RAM budgets, -fstack-usage bounds, and DMA SRAM placement")
    p_sz.add_argument("--elf", type=Path)
    p_sz.add_argument("--build-dir", type=Path)
    p_sz.add_argument("--map", type=Path, help="Optional GNU ld or Keil armlink .map file for DMA placement audit")
    p_sz.add_argument("--mcu", help="Target MCU family (e.g. STM32F407ZET6, STM32H743VIT6) for default DMA SRAM rules")
    p_sz.add_argument("--hardware-spec", type=Path, help="Optional hardware_spec.json containing memory_budget")
    p_sz.add_argument("--flash-kb", type=float)
    p_sz.add_argument("--ram-kb", type=float)
    p_sz.add_argument("--max-flash-pct", type=float)
    p_sz.add_argument("--max-ram-pct", type=float)
    p_sz.add_argument("--max-func-stack", type=int)
    p_sz.add_argument("--allow-dynamic-stack", action="store_true")
    p_sz.add_argument("--dma-sram-range", action="append", nargs=2, metavar=("START", "END"), default=[])
    p_sz.add_argument("--forbidden-dma-range", action="append", nargs=2, metavar=("START", "END"), default=[])
    p_sz.add_argument("--dma-symbol", action="append", default=[])
    p_sz.add_argument("--json", action="store_true")

    p_pin = sub.add_parser("pin-audit", help="Bidirectionally audit firmware pin macros/.ioc against hardware truth")
    p_pin.add_argument("truth", type=Path, help="Path to hardware_spec.json, .enet, .ioc, or flat pinmap JSON")
    p_pin.add_argument("firmware", type=Path, help="Path to firmware directory, header, or .ioc")
    p_pin.add_argument("--strict-missing", action="store_true")
    p_pin.add_argument("--emit-header", type=Path, help="Optional path to write canonical board_pins.h")
    p_pin.add_argument("--json", action="store_true")

    p_pcg = sub.add_parser(
        "pin-codegen",
        help="Generate verified board_pins.h + BOARD_PINS_SPEC_SHA256 + static conflict report from hardware_spec.json, .enet, or .ioc",
    )
    p_pcg.add_argument("truth", type=Path, help="Path to hardware_spec.json, .enet, .ioc, or flat pinmap JSON")
    p_pcg.add_argument("--out", type=Path, help="Output path for generated board_pins.h (required for --check)")
    p_pcg.add_argument("--check", action="store_true", help="Verify committed board_pins.h matches hardware truth without modifying disk")
    p_pcg.add_argument("--dry-run", action="store_true", help="Return header content and conflict report without writing")
    p_pcg.add_argument("--allow-reserved", action="store_true", help="Downgrade reserved SWD/clock/reset pin conflicts to warnings")
    p_pcg.add_argument("--ignore-conflicts", action="store_true", help="Emit header even if static pin conflicts are detected")
    p_pcg.add_argument("--out-report", type=Path, help="Optional JSON conflict/provenance report output path")
    p_pcg.add_argument("--json", action="store_true")

    p_ed = sub.add_parser(
        "elf-diff",
        help="Compare two firmware builds (ELF32/.map + -fstack-usage dirs) for Flash/RAM/per-symbol & stack regressions",
    )
    p_ed.add_argument("--base-elf", type=Path, help="Baseline ELF32 firmware image")
    p_ed.add_argument("--head-elf", type=Path, help="Candidate/head ELF32 firmware image")
    p_ed.add_argument("--base-map", type=Path, help="Baseline GNU ld or Keil armlink .map file")
    p_ed.add_argument("--head-map", type=Path, help="Candidate/head GNU ld or Keil armlink .map file")
    p_ed.add_argument("--base-build-dir", type=Path, help="Baseline build directory containing GCC *.su stack files")
    p_ed.add_argument("--head-build-dir", type=Path, help="Candidate/head build directory containing GCC *.su stack files")
    p_ed.add_argument("--max-flash-delta-bytes", "--max-flash-delta", dest="max_flash_delta_bytes", type=int, help="Fail CI if Flash grows by more than N bytes")
    p_ed.add_argument("--max-ram-delta-bytes", "--max-ram-delta", dest="max_ram_delta_bytes", type=int, help="Fail CI if RAM grows by more than N bytes")
    p_ed.add_argument("--max-stack-delta-bytes", "--max-stack-delta", dest="max_stack_delta_bytes", type=int, help="Fail CI if any function stack grows by more than N bytes")
    p_ed.add_argument("--max-symbol-delta-bytes", "--max-symbol-delta", dest="max_symbol_delta_bytes", type=int, help="Fail CI if any single symbol grows by more than N bytes")
    p_ed.add_argument("--max-func-stack-bytes", "--max-func-stack", dest="max_func_stack_bytes", type=int, help="Fail CI if any function in head exceeds N stack bytes")
    p_ed.add_argument("--allow-new-dynamic-stack", action="store_true", help="Do not fail when a new dynamic-stack function is introduced")
    p_ed.add_argument("--top-n", type=int, default=15, help="Number of top symbol/stack deltas to report (default: 15)")
    p_ed.add_argument("--out-md", type=Path, help="Optional Markdown summary report output path")
    p_ed.add_argument("--out-html", type=Path, help="Optional zero-CDN offline HTML+SVG firmware health & diff report path")
    p_ed.add_argument("--json", action="store_true")

    p_bs = sub.add_parser("build-sync", help="Synchronize single-source build_sources.json with Keil5 .uvprojx and CMake")
    p_bs.add_argument("app_dir", nargs="?", type=Path, default=Path("app"))
    p_bs.add_argument("--sources", type=Path)
    p_bs.add_argument("--uvprojx", type=Path)
    p_bs.add_argument("--ioc", type=Path)
    p_bs.add_argument("--hardware-spec", type=Path)
    p_bs.add_argument("--snapshot-md", type=Path)
    p_bs.add_argument("--keep-mx-tmp", action="store_true")
    p_bs.add_argument("--json", action="store_true")

    p_kb = sub.add_parser("keil-build", help="Headlessly build Keil MDK-ARM .uvprojx via UV4.exe and parse errors/warnings")
    p_kb.add_argument("uvprojx", type=Path)
    p_kb.add_argument("--uv4-exe", type=Path)
    p_kb.add_argument("--target")
    p_kb.add_argument("--rebuild", action="store_true")
    p_kb.add_argument("--log", type=Path)
    p_kb.add_argument("--json", action="store_true")

    p_hyg = sub.add_parser("repo-hygiene", help="Verify single-.ioc invariant, zero duplicate compile items, and CubeMX hooks")
    p_hyg.add_argument("root", nargs="?", type=Path, default=Path("."))
    p_hyg.add_argument("--expected-ioc")
    p_hyg.add_argument("--allow-multiple-iocs", action="store_true")
    p_hyg.add_argument("--bridge", action="append", default=[], help="Check file=tok1,tok2 bridge tokens")
    p_hyg.add_argument("--json", action="store_true")

    p_ht = sub.add_parser("host-test", help="Compile and run pure-C host unit tests under tests/host/")
    p_ht.add_argument("root", nargs="?", default=".")
    p_ht.add_argument("--compiler")
    p_ht.add_argument("--test-dir", default="tests/host")
    p_ht.add_argument("--json", action="store_true")

    p_log = sub.add_parser("log-analyze", help="Analyze RTT/serial log for [BOOT], [FSM] timelines, and errors")
    p_log.add_argument("log_file", help="Path to log file or '-' for stdin")
    p_log.add_argument("--json", action="store_true")

    p_rtos = sub.add_parser("rtos-audit", help="Audit FreeRTOSConfig.h, task stack heap budget, NVIC FromISR priorities, and safety hooks")
    p_rtos.add_argument("root", nargs="?", default=".", help="Project root directory or path to FreeRTOSConfig.h")
    p_rtos.add_argument("--config", type=Path, help="Optional explicit path to FreeRTOSConfig.h")
    p_rtos.add_argument("--strict", action="store_true", help="Treat disabled stack overflow and malloc failed hooks as errors")
    p_rtos.add_argument("--json", action="store_true")

    p_rtt = sub.add_parser("rtt-audit", help="Audit raw RTT logs or Pyqt_Rtt_Viewer v2.0 JSONL logs for panics, boot loops, and channel stats")
    p_rtt.add_argument("log_file", help="Path to RTT raw/JSONL log file or '-' for stdin")
    p_rtt.add_argument("--format", choices=["auto", "raw", "jsonl"], default="auto")
    p_rtt.add_argument("--json", action="store_true")

    p_hil = sub.add_parser("hil-run", help="Execute declarative mcu_flow.json closed-loop HIL verification")
    p_hil.add_argument("config", type=Path, help="Path to mcu_flow.json")
    p_hil.add_argument("--backend", choices=list(SUPPORTED_HIL_BACKENDS), help="Override HIL backend (probe-rs|jlink|openocd|pyocd|virtual|velxio)")
    p_hil.add_argument("--confirm-output-safe", action="store_true")
    p_hil.add_argument("--dry-run", action="store_true")
    p_hil.add_argument("--skip-hardware", action="store_true")
    p_hil.add_argument("--evidence-dir", type=Path)
    p_hil.add_argument("--json", action="store_true")

    p_vhil = sub.add_parser("virtual-hil", help="Run boardless virtual HIL scenario (`virtual` playbook/worker or `velxio` bridge)")
    p_vhil.add_argument("scenario", type=Path, help="Path to scenario JSON or mcu_flow.json")
    p_vhil.add_argument("--backend", choices=list(SUPPORTED_VIRTUAL_BACKENDS), default="virtual")
    p_vhil.add_argument("--firmware", type=Path, help="Optional firmware image (.elf/.hex/.bin/.uf2) for virtual flash check")
    p_vhil.add_argument("--out-dir", type=Path, help="Directory to write virtual_events.json, virtual_rtt.jsonl, and virtual_report.json")
    p_vhil.add_argument("--velxio-url", help="External Velxio base URL (e.g. http://127.0.0.1:3080)")
    p_vhil.add_argument("--velxio-cli", help="Optional JSON-Lines compatible Velxio CLI executable")
    p_vhil.add_argument("--velxio-mcp-script", help="Optional path to Velxio backend/mcp_server.py")
    p_vhil.add_argument("--timeout", type=float, default=5.0)
    p_vhil.add_argument("--no-default-local", action="store_true", help="Do not probe http://127.0.0.1:3080 automatically")
    p_vhil.add_argument("--allow-missing-image", action="store_true")
    p_vhil.add_argument("--json", action="store_true")

    p_vp = sub.add_parser("velxio-probe", help="Probe external Velxio HTTP service, CLI wrapper, or MCP script")
    p_vp.add_argument("--url", help="Explicit Velxio base URL (defaults to VELXIO_URL or http://127.0.0.1:3080)")
    p_vp.add_argument("--cli", help="Explicit Velxio CLI path (defaults to VELXIO_CLI or PATH)")
    p_vp.add_argument("--mcp-script", help="Explicit Velxio MCP script path (defaults to VELXIO_MCP_SCRIPT)")
    p_vp.add_argument("--timeout", type=float, default=1.5)
    p_vp.add_argument("--no-default-local", action="store_true")
    p_vp.add_argument("--json", action="store_true")

    p_pri = sub.add_parser("probe-rs-info", help="Identify connected chip via probe-rs or query built-in chip registry")
    p_pri.add_argument("--chip", help="Query built-in probe-rs chip registry offline without attaching")
    p_pri.add_argument("--probe", help="Explicit probe-rs selector (VID:PID[:Serial] or dev://...)")
    p_pri.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS))
    p_pri.add_argument("--speed", type=int)
    p_pri.add_argument("--connect-under-reset", action="store_true")
    p_pri.add_argument("--verbose", action="store_true")
    p_pri.add_argument("--include-chip-details", action="store_true")
    p_pri.add_argument("--json", action="store_true")

    p_prf = sub.add_parser("probe-rs-flash", help="Flash firmware image safely via `probe-rs download`")
    p_prf.add_argument("image", type=Path, help="Firmware file (.elf/.hex/.bin/.uf2)")
    p_prf.add_argument("--chip", required=True, help="Target chip name (e.g. STM32F407ZETx)")
    p_prf.add_argument("--probe", help="Explicit probe-rs selector (VID:PID[:Serial] or dev://...)")
    p_prf.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS))
    p_prf.add_argument("--speed", type=int)
    p_prf.add_argument("--connect-under-reset", action="store_true")
    p_prf.add_argument("--binary-format", choices=list(SUPPORTED_BINARY_FORMATS))
    p_prf.add_argument("--base-address", help="Flash base address (required for raw .bin)")
    p_prf.add_argument("--no-verify", action="store_true")
    p_prf.add_argument("--preverify", action="store_true")
    p_prf.add_argument("--chip-erase", action="store_true")
    p_prf.add_argument("--restore-unwritten", action="store_true")
    p_prf.add_argument("--start", action="store_true", help="Start/reset firmware after download")
    p_prf.add_argument("--allow-erase-all", action="store_true")
    p_prf.add_argument("--confirm-output-safe", action="store_true")
    p_prf.add_argument("--dry-run", action="store_true")
    p_prf.add_argument("--json", action="store_true")

    p_prr = sub.add_parser("probe-rs-rtt", help="Capture/convert probe-rs RTT logs to Pyqt_Rtt_Viewer v2.0 JSONL and optionally audit")
    p_prr.add_argument("--mode", choices=["attach", "run"], default="attach")
    p_prr.add_argument("--chip", help="Target chip name")
    p_prr.add_argument("--elf", type=Path, help="Optional ELF path for RTT symbol/defmt decoding (required for --mode run)")
    p_prr.add_argument("--probe", help="Explicit probe-rs selector")
    p_prr.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS))
    p_prr.add_argument("--speed", type=int)
    p_prr.add_argument("--connect-under-reset", action="store_true")
    p_prr.add_argument("--scan-region", default="ram")
    p_prr.add_argument("--rtt-up-channel", type=int, action="append", default=[])
    p_prr.add_argument("--rtt-down-channel", type=int, default=0)
    p_prr.add_argument("--rtt-channel-mode", choices=list(SUPPORTED_RTT_CHANNEL_MODES), default="no-block-skip")
    p_prr.add_argument("--duration", type=float, default=5.0)
    p_prr.add_argument("--out-raw", type=Path)
    p_prr.add_argument("--out-jsonl", type=Path)
    p_prr.add_argument("--input-log", type=Path, help="Convert an existing raw probe-rs RTT log offline without hardware")
    p_prr.add_argument("--no-audit", action="store_true")
    p_prr.add_argument("--confirm-output-safe", action="store_true")
    p_prr.add_argument("--dry-run", action="store_true")
    p_prr.add_argument("--json", action="store_true")

    p_prrst = sub.add_parser("probe-rs-reset", help="Reset target via `probe-rs reset`")
    p_prrst.add_argument("--chip", help="Optional target chip name")
    p_prrst.add_argument("--probe", help="Explicit probe-rs selector")
    p_prrst.add_argument("--protocol", choices=list(SUPPORTED_PROTOCOLS))
    p_prrst.add_argument("--speed", type=int)
    p_prrst.add_argument("--connect-under-reset", action="store_true")
    p_prrst.add_argument("--method", choices=list(SUPPORTED_RESET_METHODS))
    p_prrst.add_argument("--core", type=int, default=0)
    p_prrst.add_argument("--dry-run", action="store_true")
    p_prrst.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("scaffold", help="Scaffold a standardized multi-MCU firmware project")
    p_sc.add_argument("--track", choices=list(SUPPORTED_TRACKS), required=True)
    p_sc.add_argument("--out", type=Path, required=True)
    p_sc.add_argument("--name", default="mcu_firmware")
    p_sc.add_argument("--mcu", default="STM32F407ZET6")
    p_sc.add_argument("--hse-mhz", type=float, default=8.0)
    p_sc.add_argument("--sysclk-mhz", type=float, default=168.0)
    p_sc.add_argument("--force", action="store_true")
    p_sc.add_argument("--json", action="store_true")

    p_ci = sub.add_parser(
        "init-ci",
        help="Generate GitHub Actions workflow, Makefile, and Justfile verification gates for STM32/ESP32/MSPM0/CH32V",
    )
    p_ci.add_argument("--target", choices=list(SUPPORTED_CI_TARGETS), required=True)
    p_ci.add_argument("--out", type=Path, help="Output project directory (omit or use --dry-run to preview JSON)")
    p_ci.add_argument("--name", default="mcu_firmware", help="Firmware project name")
    p_ci.add_argument("--mcu", help="Explicit MCU part number (defaults per target)")
    p_ci.add_argument(
        "--formats",
        action="append",
        default=[],
        help=f"Output formats (repeatable or comma-separated: {', '.join(SUPPORTED_CI_FORMATS)}; default: all)",
    )
    p_ci.add_argument("--firmware-dir", help="Firmware source directory to audit")
    p_ci.add_argument("--hardware-spec", help="Path to hardware_spec.json or ESP32 pinmap.json")
    p_ci.add_argument("--build-dir", help="Firmware build directory containing *.su stack files")
    p_ci.add_argument("--elf", help="Firmware ELF path for size-gate")
    p_ci.add_argument("--map", help="Linker .map path for DMA SRAM placement audit")
    p_ci.add_argument("--scenario", help="Boardless virtual HIL scenario JSON path")
    p_ci.add_argument("--with-rtos", action="store_true", help="Force-enable FreeRTOS rtos-audit gate")
    p_ci.add_argument("--no-rtos", action="store_true", help="Disable FreeRTOS rtos-audit gate")
    p_ci.add_argument("--no-virtual-hil", action="store_true", help="Disable virtual HIL smoke check gate")
    p_ci.add_argument("--no-bsp-check", action="store_true", help="Omit --bsp-layer-check on arch-check")
    p_ci.add_argument("--no-pin-audit", action="store_true", help="Disable pin-audit gate")
    p_ci.add_argument("--no-size-gate", action="store_true", help="Disable ELF32/stack size-gate")
    p_ci.add_argument("--max-flash-pct", type=float, default=85.0)
    p_ci.add_argument("--max-ram-pct", type=float, default=80.0)
    p_ci.add_argument("--max-func-stack", type=int, default=1024)
    p_ci.add_argument("--python-version", default="3.12")
    p_ci.add_argument("--workflow-filename", default="mcu-ci.yml")
    p_ci.add_argument("--dry-run", action="store_true", help="Render templates in JSON output without writing files")
    p_ci.add_argument("--force", action="store_true", help="Overwrite existing generated files")
    p_ci.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="Run zero-dependency stdio MCP server")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "mcp":
            return serve_stdio()
        if args.cmd == "detect":
            _emit(detect_environment(args.project_path), True)
            return 0
        if args.cmd == "probe-list":
            _emit(list_probes(), True)
            return 0
        if args.cmd == "svd-query":
            svd = discover_svd(args.device, args.svd)
            if not svd:
                raise FileNotFoundError("SVD file not found")
            _emit(query_svd_payload(svd, args.peripheral, args.register), True)
            return 0
        if args.cmd == "svd-read":
            svd = discover_svd(args.device, args.svd)
            if not svd:
                raise FileNotFoundError("SVD file not found")
            rep = read_and_assert_registers(svd, _hw_backend(args), args.registers, expectations=args.expect, halt=args.halt)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "svd-diff":
            svd = discover_svd(args.device, args.svd)
            if not svd:
                raise FileNotFoundError("SVD file not found")
            rep = diff_svd_snapshots(
                svd,
                args.good_snapshot,
                args.bad_snapshot,
                peripherals=args.peripherals,
                registers=args.registers,
                ignore_fields=args.ignore_field,
                include_unchanged=args.include_unchanged,
                good_label=args.good_label,
                bad_label=args.bad_label,
            )
            if args.out_md:
                md = render_svd_diff_markdown(rep)
                args.out_md.parent.mkdir(parents=True, exist_ok=True)
                args.out_md.write_text(md, encoding="utf-8", newline="\n")
                rep["out_md"] = str(args.out_md.resolve())
            if args.out_html:
                html_txt = render_svd_diff_html(rep)
                args.out_html.parent.mkdir(parents=True, exist_ok=True)
                args.out_html.write_text(html_txt, encoding="utf-8", newline="\n")
                rep["out_html"] = str(args.out_html.resolve())
            _emit(rep, True)
            if args.fail_on_diff and not rep["identical"]:
                return 2
            return 0
        if args.cmd == "clock-check":
            fam = args.family or args.device
            if not fam:
                raise ValueError("--family or --device required")
            rep = analyze_stm32_clock(fam, _hw_backend(args), hse_mhz=args.hse_mhz, expect_sysclk_mhz=args.expect_sysclk_mhz, tolerance_mhz=args.tolerance_mhz)
            _emit(rep, True)
            if args.strict_warnings and rep["warnings"]:
                return 2
            return 0 if rep["passed"] else 2
        if args.cmd == "fault-decode":
            rep = decode_cortex_m_fault(_hw_backend(args), elf_path=args.elf, core=args.core)
            _emit(rep, True)
            return 0
        if args.cmd == "ioc-audit":
            parsed = parse_ioc(args.ioc)
            spec = json.loads(args.hardware_spec.read_text(encoding="utf-8-sig")) if args.hardware_spec else None
            issues = audit_ioc(
                parsed,
                spec,
                require_cmake=args.require_cmake,
                require_under_root=args.require_under_root,
            )
            md = render_ioc_markdown(parsed, issues)
            if args.out_md:
                args.out_md.parent.mkdir(parents=True, exist_ok=True)
                args.out_md.write_text(md, encoding="utf-8")
            errors = sum(1 for i in issues if i["level"] == "E")
            if args.json:
                _emit({"parsed": parsed, "issues": issues, "errors": errors}, True)
            else:
                print(md)
            return 2 if errors > 0 else 0
        if args.cmd == "cubemx-apply":
            rep = apply_cubemx_spec(
                args.spec, args.out_dir, base_ioc=args.base_ioc, toolchain=args.toolchain,
                execute=args.execute, cubemx_exe=args.cubemx_exe, diff=args.diff,
            )
            _emit(rep, True)
            return 0
        if args.cmd == "esp-pin-audit":
            data = json.loads(args.pinmap.read_text(encoding="utf-8-sig"))
            rep = audit_esp32_pinmap(data)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "esp-fault-decode":
            text = args.log_file.read_text(encoding="utf-8-sig", errors="replace")
            rep = decode_esp32_fault(text, elf_path=args.elf, chip=args.chip)
            _emit(rep, True)
            return 0
        if args.cmd == "arch-check":
            rep = scan_architecture(
                args.root,
                check_explicit_style=args.explicit_style,
                bsp_layer_check=args.bsp_layer_check,
            )
            if args.cppcheck:
                rep["cppcheck"] = run_cppcheck(args.root)
            _emit(rep, True)
            return int(rep["errors"] > 0 or (args.strict and rep["warnings"] > 0))
        if args.cmd == "size-gate":
            budget: dict[str, Any] = {}
            spec_mcu: str | None = None
            if args.hardware_spec:
                spec = json.loads(args.hardware_spec.read_text(encoding="utf-8-sig"))
                budget = resolve_memory_budget(dict(spec.get("memory_budget") or {}))
                spec_mcu = spec.get("mcu")
            rep = evaluate_size_gate(
                elf_path=args.elf,
                build_dir=args.build_dir,
                map_path=args.map,
                mcu=args.mcu or spec_mcu,
                flash_kb=args.flash_kb if args.flash_kb is not None else budget.get("flash_kb"),
                ram_kb=args.ram_kb if args.ram_kb is not None else budget.get("ram_kb"),
                max_flash_pct=args.max_flash_pct if args.max_flash_pct is not None else float(budget.get("max_flash_pct", 85.0)),
                max_ram_pct=args.max_ram_pct if args.max_ram_pct is not None else float(budget.get("max_ram_pct", 85.0)),
                max_func_stack=args.max_func_stack if args.max_func_stack is not None else int(budget.get("max_func_stack_bytes", 512)),
                forbid_dynamic_stack=not args.allow_dynamic_stack,
                dma_allowed_ranges=args.dma_sram_range or budget.get("dma_allowed_ranges"),
                dma_forbidden_ranges=args.forbidden_dma_range or budget.get("dma_forbidden_ranges"),
                dma_symbols=args.dma_symbol or budget.get("dma_symbols"),
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "pin-audit":
            if args.emit_header:
                generate_board_pins_header(args.truth, out_path=args.emit_header)
            rep = audit_pin_contract(args.truth, args.firmware, strict_missing=args.strict_missing)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "pin-codegen":
            rep = codegen_board_pins(
                args.truth,
                out_path=args.out,
                check_only=args.check,
                dry_run=args.dry_run,
                allow_reserved=args.allow_reserved,
                fail_on_conflict=not args.ignore_conflicts,
                out_report=args.out_report,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "elf-diff":
            rep = diff_elf_builds(
                base_elf=args.base_elf,
                head_elf=args.head_elf,
                base_map=args.base_map,
                head_map=args.head_map,
                base_build_dir=args.base_build_dir,
                head_build_dir=args.head_build_dir,
                max_flash_delta_bytes=args.max_flash_delta_bytes,
                max_ram_delta_bytes=args.max_ram_delta_bytes,
                max_stack_delta_bytes=args.max_stack_delta_bytes,
                max_symbol_delta_bytes=args.max_symbol_delta_bytes,
                max_func_stack_bytes=args.max_func_stack_bytes,
                forbid_new_dynamic_stack=not args.allow_new_dynamic_stack,
                top_n=args.top_n,
            )
            if args.out_md:
                md = render_elf_diff_markdown(rep)
                args.out_md.parent.mkdir(parents=True, exist_ok=True)
                args.out_md.write_text(md, encoding="utf-8", newline="\n")
                rep["out_md"] = str(args.out_md.resolve())
            if args.out_html:
                html_txt = render_elf_diff_html(rep)
                args.out_html.parent.mkdir(parents=True, exist_ok=True)
                args.out_html.write_text(html_txt, encoding="utf-8", newline="\n")
                rep["out_html"] = str(args.out_html.resolve())
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "build-sync":
            rep = sync_dual_build(
                args.app_dir,
                sources_file=args.sources,
                uvprojx_path=args.uvprojx,
                ioc_path=args.ioc,
                hardware_spec=args.hardware_spec,
                snapshot_md=args.snapshot_md,
                clean_mx_tmp=not args.keep_mx_tmp,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "keil-build":
            rep = run_keil_build(
                args.uvprojx,
                uv4_exe=args.uv4_exe,
                target=args.target,
                rebuild=args.rebuild,
                log_path=args.log,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "repo-hygiene":
            bridge_map: dict[str, list[str]] = {}
            for item in args.bridge:
                if "=" in item:
                    fp, toks = item.split("=", 1)
                    bridge_map[fp.strip()] = [t.strip() for t in toks.split(",") if t.strip()]
            rep = check_repo_hygiene(
                args.root,
                expected_ioc=args.expected_ioc,
                allow_multiple_iocs=args.allow_multiple_iocs,
                bridge_checks=bridge_map or None,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "host-test":
            rep = run_host_tests(args.root, compiler=args.compiler, test_dir=args.test_dir)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "log-analyze":
            text = sys.stdin.read() if args.log_file == "-" else Path(args.log_file).read_text(encoding="utf-8-sig", errors="replace")
            rep = analyze_log(text)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "rtos-audit":
            rep = audit_rtos(args.root, config_path=args.config, strict=args.strict)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "rtt-audit":
            if args.log_file == "-":
                rep = audit_rtt_log(sys.stdin.read(), fmt=args.format)
            else:
                rep = audit_rtt_file(args.log_file, fmt=args.format)
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "hil-run":
            rep = run_hil_flow(
                args.config,
                confirm_output_safe=args.confirm_output_safe,
                dry_run=args.dry_run,
                skip_hardware=args.skip_hardware,
                evidence_dir=args.evidence_dir,
                backend=args.backend,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "virtual-hil":
            if args.backend == "velxio":
                rep = run_velxio_hil_session(
                    args.scenario,
                    firmware_path=args.firmware,
                    url=args.velxio_url,
                    cli_path=args.velxio_cli,
                    mcp_script=args.velxio_mcp_script,
                    timeout_s=args.timeout,
                    probe_default_local=not args.no_default_local,
                    allow_missing_image=True if args.allow_missing_image else None,
                    out_dir=args.out_dir,
                )
            else:
                rep = run_virtual_hil_scenario(
                    args.scenario,
                    firmware_path=args.firmware,
                    out_dir=args.out_dir,
                    allow_missing_image=True if args.allow_missing_image else None,
                )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "velxio-probe":
            rep = probe_velxio(
                url=args.url,
                cli_path=args.cli,
                mcp_script=args.mcp_script,
                timeout_s=args.timeout,
                probe_default_local=not args.no_default_local,
            )
            _emit(rep, True)
            return 0 if rep["available"] else 2
        if args.cmd == "probe-rs-info":
            if args.chip:
                rep = probe_rs_chip_info(args.chip)
            else:
                rep = probe_rs_info(
                    probe=args.probe,
                    protocol=args.protocol,
                    speed_khz=args.speed,
                    connect_under_reset=args.connect_under_reset,
                    verbose=args.verbose,
                    include_chip_details=args.include_chip_details,
                )
            _emit(rep, True)
            return 0
        if args.cmd == "probe-rs-flash":
            rep = probe_rs_download(
                args.image,
                args.chip,
                confirm_output_safe=args.confirm_output_safe,
                dry_run=args.dry_run,
                probe=args.probe,
                protocol=args.protocol,
                speed_khz=args.speed,
                connect_under_reset=args.connect_under_reset,
                verify=not args.no_verify,
                preverify=args.preverify,
                chip_erase=args.chip_erase,
                restore_unwritten=args.restore_unwritten,
                binary_format=args.binary_format,
                base_address=args.base_address,
                start=args.start,
                allow_erase_all=args.allow_erase_all,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "probe-rs-rtt":
            if args.input_log:
                raw_text = args.input_log.read_text(encoding="utf-8-sig", errors="replace")
                rep = convert_probe_rs_rtt_to_jsonl(
                    raw_text,
                    out_jsonl_path=args.out_jsonl,
                    default_channel=args.rtt_up_channel[0] if args.rtt_up_channel else 0,
                    run_audit=not args.no_audit,
                )
                _emit(rep, True)
                audit_ok = True if args.no_audit else bool(rep["audit"]["passed"])
                return 0 if audit_ok else 2
            rep = capture_probe_rs_rtt(
                mode=args.mode,
                chip=args.chip,
                elf_path=args.elf,
                probe=args.probe,
                protocol=args.protocol,
                speed_khz=args.speed,
                connect_under_reset=args.connect_under_reset,
                scan_region=args.scan_region,
                rtt_up_channels=args.rtt_up_channel or None,
                rtt_down_channel=args.rtt_down_channel,
                rtt_channel_mode=args.rtt_channel_mode,
                duration_s=args.duration,
                out_raw_path=args.out_raw,
                out_jsonl_path=args.out_jsonl,
                confirm_output_safe=args.confirm_output_safe,
                dry_run=args.dry_run,
                run_audit=not args.no_audit,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "probe-rs-reset":
            rep = probe_rs_reset(
                chip=args.chip,
                probe=args.probe,
                protocol=args.protocol,
                speed_khz=args.speed,
                connect_under_reset=args.connect_under_reset,
                method=args.method,
                core=args.core,
                dry_run=args.dry_run,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        if args.cmd == "scaffold":
            rep = scaffold_project(
                track=args.track, out_dir=args.out, name=args.name, mcu=args.mcu,
                hse_mhz=args.hse_mhz, sysclk_mhz=args.sysclk_mhz, force=args.force,
            )
            _emit(rep, True)
            return 0
        if args.cmd == "init-ci":
            if args.with_rtos and args.no_rtos:
                raise ValueError("--with-rtos and --no-rtos are mutually exclusive")
            include_rtos: bool | None = None
            if args.with_rtos:
                include_rtos = True
            elif args.no_rtos:
                include_rtos = False
            rep = generate_ci_templates(
                args.target,
                out_dir=args.out,
                project_name=args.name,
                mcu=args.mcu,
                formats=args.formats or None,
                firmware_dir=args.firmware_dir,
                hardware_spec=args.hardware_spec,
                build_dir=args.build_dir,
                elf_path=args.elf,
                map_path=args.map,
                scenario_path=args.scenario,
                include_rtos=include_rtos,
                include_virtual_hil=not args.no_virtual_hil,
                include_bsp_check=not args.no_bsp_check,
                include_pin_audit=not args.no_pin_audit,
                include_size_gate=not args.no_size_gate,
                max_flash_pct=args.max_flash_pct,
                max_ram_pct=args.max_ram_pct,
                max_func_stack=args.max_func_stack,
                python_version=args.python_version,
                workflow_filename=args.workflow_filename,
                force=args.force,
                dry_run=args.dry_run,
            )
            _emit(rep, True)
            return 0 if rep["passed"] else 2
        return 1
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
