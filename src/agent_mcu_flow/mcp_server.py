"""Zero-dependency stdio JSON-RPC 2.0 MCP Server exposing agent-mcu-flow tools."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from agent_mcu_flow import __version__
from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cubemx import apply_cubemx_spec, audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.env_detect import detect_environment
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

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mcu_detect_env",
        "description": "Detect installed MCU toolchains (STM32CubeMX, CubeCLT, CMake, ARM-GCC/GDB, Keil, J-Link, ESP-IDF, probe-rs) and project files.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string", "default": "."}},
        },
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
        "description": "Read peripheral registers from target hardware (J-Link/GDB) or mock snapshot, decode SVD bitfields, and evaluate assertions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["jlink", "gdb", "mock"], "default": "jlink"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "svd": {"type": "string"},
                "mock_json": {"type": "string"},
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
                "backend": {"type": "string", "enum": ["jlink", "gdb", "mock"], "default": "jlink"},
                "family": {"type": "string"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "mock_json": {"type": "string"},
                "hse_mhz": {"type": "number", "default": 8.0},
                "expect_sysclk_mhz": {"type": "number"},
            },
            "required": ["family"],
        },
    },
    {
        "name": "mcu_fault_decode",
        "description": "Decode ARM Cortex-M HardFault/BusFault/MemManage/UsageFault registers, PSP/MSP stacked frame, and optional ELF line symbols.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["jlink", "gdb", "mock"], "default": "jlink"},
                "device": {"type": "string"},
                "usb_serial": {"type": "string"},
                "mock_json": {"type": "string"},
                "elf": {"type": "string"},
            },
        },
    },
    {
        "name": "mcu_ioc_audit",
        "description": "Parse STM32CubeMX .ioc into a read-only hardware snapshot and cross-check against hardware_spec.json.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ioc_path": {"type": "string"},
                "hardware_spec": {"type": "string"},
                "require_cmake": {"type": "boolean", "default": False},
                "out_md": {"type": "string"},
            },
            "required": ["ioc_path"],
        },
    },
    {
        "name": "mcu_cubemx_apply",
        "description": "Compile declarative hardware_spec.json + golden base .ioc into an ST UM1718 CubeMX CLI script and optionally execute headlessly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec_path": {"type": "string"},
                "out_dir": {"type": "string"},
                "base_ioc": {"type": "string"},
                "toolchain": {"type": "string", "default": "CMake"},
                "execute": {"type": "boolean", "default": False},
            },
            "required": ["spec_path", "out_dir"],
        },
    },
    {
        "name": "mcu_arch_check",
        "description": "Verify 3-layer embedded C architecture boundaries (config/driver/application/task).",
        "inputSchema": {
            "type": "object",
            "properties": {"root": {"type": "string", "default": "."}},
        },
    },
    {
        "name": "mcu_scaffold",
        "description": "Scaffold a standardized STM32 CubeMX+CMake, STM32 Bare-Metal Register, or ESP-IDF project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "track": {"type": "string", "enum": ["stm32-cubemx-cmake", "stm32-baremetal-reg", "esp32-idf"]},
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
]


def _make_backend(args: dict[str, Any]):
    mode = args.get("backend", "jlink")
    if mode == "mock":
        return MockBackend(args["mock_json"])
    if mode == "gdb":
        return JLinkGdbBackend(device=args["device"], usb_serial=args.get("usb_serial"), elf_path=args.get("elf"))
    return JLinkCommanderBackend(device=args["device"], usb_serial=args.get("usb_serial"))


def dispatch_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "mcu_detect_env":
        return detect_environment(args.get("project_path", "."))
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
        return decode_cortex_m_fault(_make_backend(args), elf_path=args.get("elf"))
    if name == "mcu_ioc_audit":
        parsed = parse_ioc(args["ioc_path"])
        spec = json.loads(Path(args["hardware_spec"]).read_text(encoding="utf-8-sig")) if args.get("hardware_spec") else None
        issues = audit_ioc(parsed, spec, require_cmake=bool(args.get("require_cmake", False)))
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
        )
    if name == "mcu_arch_check":
        return scan_architecture(args.get("root", "."))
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
