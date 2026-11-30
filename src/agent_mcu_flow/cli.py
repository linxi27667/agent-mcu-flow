"""Unified CLI entrypoint (`agent-mcu`) for agent-mcu-flow."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_mcu_flow import __version__
from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cubemx import apply_cubemx_spec, audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.env_detect import detect_environment
from agent_mcu_flow.mcp_server import serve_stdio
from agent_mcu_flow.scaffold import scaffold_project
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
    parser = argparse.ArgumentParser(prog="agent-mcu", description="AI-native MCU workflow & HIL verification CLI")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect MCU toolchains, probes, SVD files, and projects")
    p_det.add_argument("project_path", nargs="?", default=".")
    p_det.add_argument("--json", action="store_true")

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

    p_flt = sub.add_parser("fault-decode", help="Decode Cortex-M HardFault / BusFault / UsageFault")
    _add_hw_args(p_flt)
    p_flt.add_argument("--elf", help="Optional ELF path for addr2line source resolution")

    p_ioc = sub.add_parser("ioc-audit", help="Parse .ioc and cross-audit against hardware_spec.json")
    p_ioc.add_argument("ioc", type=Path)
    p_ioc.add_argument("--hardware-spec", type=Path)
    p_ioc.add_argument("--require-cmake", action="store_true")
    p_ioc.add_argument("--out-md", type=Path)
    p_ioc.add_argument("--json", action="store_true")

    p_cm = sub.add_parser("cubemx-apply", help="Compile hardware_spec.json into UM1718 CubeMX CLI script and optionally execute")
    p_cm.add_argument("spec", type=Path, help="Path to hardware_spec.json")
    p_cm.add_argument("--out-dir", type=Path, required=True)
    p_cm.add_argument("--base-ioc", type=Path)
    p_cm.add_argument("--toolchain", default="CMake")
    p_cm.add_argument("--execute", action="store_true", help="Invoke STM32CubeMX -q headlessly")
    p_cm.add_argument("--cubemx-exe")
    p_cm.add_argument("--json", action="store_true")

    p_arch = sub.add_parser("arch-check", help="Run 3-layer C architecture gate")
    p_arch.add_argument("root", nargs="?", default=".")
    p_arch.add_argument("--strict", action="store_true")
    p_arch.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("scaffold", help="Scaffold a 3-track MCU firmware project")
    p_sc.add_argument("--track", choices=["stm32-cubemx-cmake", "stm32-baremetal-reg", "esp32-idf"], required=True)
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
            rep = decode_cortex_m_fault(_hw_backend(args), elf_path=args.elf)
            _emit(rep, True)
            return 0
        if args.cmd == "ioc-audit":
            parsed = parse_ioc(args.ioc)
            spec = json.loads(args.hardware_spec.read_text(encoding="utf-8-sig")) if args.hardware_spec else None
            issues = audit_ioc(parsed, spec, require_cmake=args.require_cmake)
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
                args.spec, args.out_dir, base_ioc=args.base_ioc,
                toolchain=args.toolchain, execute=args.execute, cubemx_exe=args.cubemx_exe,
            )
            _emit(rep, True)
            return 0
        if args.cmd == "arch-check":
            rep = scan_architecture(args.root)
            _emit(rep, True)
            return int(rep["errors"] > 0 or (args.strict and rep["warnings"] > 0))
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
