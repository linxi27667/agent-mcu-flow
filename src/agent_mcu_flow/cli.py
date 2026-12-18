"""Unified CLI entrypoint (`agent-mcu`) for agent-mcu-flow v0.4."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_mcu_flow import __version__
from agent_mcu_flow.arch_check import run_cppcheck, scan_architecture
from agent_mcu_flow.cubemx import apply_cubemx_spec, audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.dual_build import run_keil_build, sync_dual_build
from agent_mcu_flow.env_detect import detect_environment
from agent_mcu_flow.esp32 import audit_esp32_pinmap, decode_esp32_fault
from agent_mcu_flow.hil_runner import run_hil_flow
from agent_mcu_flow.host_test import run_host_tests
from agent_mcu_flow.hygiene import check_repo_hygiene
from agent_mcu_flow.log_analyze import analyze_log
from agent_mcu_flow.mcp_server import serve_stdio
from agent_mcu_flow.pin_contract import audit_pin_contract, generate_board_pins_header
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
    if not args.device:
        raise ValueError("Hardware backend requires --device")
    if args.backend == "gdb":
        return JLinkGdbBackend(
            device=args.device, interface=args.interface, speed=args.speed,
            usb_serial=args.usb_serial, elf_path=getattr(args, "elf", None),
        )
    return JLinkCommanderBackend(device=args.device, interface=args.interface, speed=args.speed, usb_serial=args.usb_serial)


def _add_hw_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--backend", choices=["jlink", "gdb", "mock"], default="jlink")
    p.add_argument("--device", help="Target MCU device (e.g. STM32F407ZE)")
    p.add_argument("--interface", choices=["SWD", "JTAG"], default="SWD")
    p.add_argument("--speed", type=int, default=4000)
    p.add_argument("--usb-serial", help="Explicit J-Link probe serial")
    p.add_argument("--mock-json", help="Offline register snapshot JSON")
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
    p_pin.add_argument("truth", type=Path, help="Path to hardware_spec.json, .enet, or flat pinmap JSON")
    p_pin.add_argument("firmware", type=Path, help="Path to firmware directory, header, or .ioc")
    p_pin.add_argument("--strict-missing", action="store_true")
    p_pin.add_argument("--emit-header", type=Path, help="Optional path to write canonical board_pins.h")
    p_pin.add_argument("--json", action="store_true")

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
    p_hil.add_argument("--confirm-output-safe", action="store_true")
    p_hil.add_argument("--dry-run", action="store_true")
    p_hil.add_argument("--skip-hardware", action="store_true")
    p_hil.add_argument("--evidence-dir", type=Path)
    p_hil.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("scaffold", help="Scaffold a standardized multi-MCU firmware project")
    p_sc.add_argument("--track", choices=list(SUPPORTED_TRACKS), required=True)
    p_sc.add_argument("--out", type=Path, required=True)
    p_sc.add_argument("--name", default="mcu_firmware")
    p_sc.add_argument("--mcu", default="STM32F407ZET6")
    p_sc.add_argument("--hse-mhz", type=float, default=8.0)
    p_sc.add_argument("--sysclk-mhz", type=float, default=168.0)
    p_sc.add_argument("--force", action="store_true")
    p_sc.add_argument("--json", action="store_true")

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
        return 1
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
