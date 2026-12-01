#!/usr/bin/env python3
"""Clean-room generic timed UART logger for ESP32 / MCU bring-up and HIL verification.

Requires optional `pyserial` (`pip install pyserial` or `uv pip install pyserial`).
Zero external runtime dependencies are required by the core `agent_mcu_flow` package.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any


def _import_serial() -> Any:
    try:
        import serial  # type: ignore[import-not-found]
    except ImportError:
        sys.stderr.write(
            "[ERROR] Optional dependency 'pyserial' is not installed.\n"
            "Install it in your environment with:\n"
            "  pip install pyserial\n"
            "or with uv:\n"
            "  uv pip install pyserial\n"
        )
        raise SystemExit(1) from None
    return serial


def _pulse_esp_reset(port_handle: Any) -> None:
    """Toggle RTS/DTR to trigger a clean normal boot reset on standard ESP32 USB-UART boards."""
    port_handle.dtr = False
    port_handle.rts = True
    time.sleep(0.1)
    port_handle.rts = False
    time.sleep(0.05)


def capture_serial(
    *,
    port: str,
    baud: int = 115200,
    seconds: float = 15.0,
    out_path: Path | None = None,
    reset: bool = False,
    required_patterns: list[str] | None = None,
    forbidden_patterns: list[str] | None = None,
    encoding: str = "utf-8",
    echo: bool = True,
) -> dict[str, Any]:
    serial = _import_serial()
    req = required_patterns or []
    forb = forbidden_patterns or []

    chunks: list[str] = []
    start_ts = time.monotonic()
    deadline = start_ts + max(0.5, float(seconds))

    try:
        with serial.Serial(port=port, baudrate=baud, timeout=0.2) as ser:
            if reset:
                _pulse_esp_reset(ser)
            while time.monotonic() < deadline:
                raw = ser.read(ser.in_waiting or 1)
                if not raw:
                    continue
                text = raw.decode(encoding, errors="replace")
                chunks.append(text)
                if echo:
                    sys.stdout.write(text)
                    sys.stdout.flush()
    except serial.SerialException as exc:
        raise RuntimeError(f"Failed to open/read serial port '{port}' at {baud} baud: {exc}") from exc

    captured = "".join(chunks)
    elapsed_s = round(time.monotonic() - start_ts, 2)

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(captured, encoding="utf-8", newline="\n")

    missing_required = [pat for pat in req if not re.search(pat, captured, re.MULTILINE)]
    matched_forbidden = [pat for pat in forb if re.search(pat, captured, re.MULTILINE)]
    passed = not missing_required and not matched_forbidden

    return {
        "port": port,
        "baud": baud,
        "seconds": seconds,
        "elapsed_s": elapsed_s,
        "bytes_captured": len(captured.encode("utf-8")),
        "lines_captured": len(captured.splitlines()),
        "out_file": str(out_path.resolve()) if out_path else None,
        "missing_required": missing_required,
        "matched_forbidden": matched_forbidden,
        "passed": passed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generic timed UART logger with optional regex acceptance checks."
    )
    parser.add_argument("--port", required=True, help="Serial port (e.g. COM6, /dev/ttyACM0, /dev/ttyUSB0)")
    parser.add_argument("--baud", type=int, default=115200, help="Baud rate (default: 115200)")
    parser.add_argument("--seconds", type=float, default=15.0, help="Capture duration in seconds (default: 15)")
    parser.add_argument("--out", type=Path, help="Optional file path to save captured UART text")
    parser.add_argument("--reset", action="store_true", help="Pulse RTS to reset ESP32 target upon open")
    parser.add_argument("--required", action="append", default=[], help="Regex pattern that MUST appear (repeatable)")
    parser.add_argument(
        "--forbidden",
        action="append",
        default=[],
        help="Regex pattern that MUST NOT appear (repeatable)",
    )
    parser.add_argument("--encoding", default="utf-8", help="Decode charset (default: utf-8)")
    parser.add_argument("--quiet", action="store_true", help="Do not echo live UART output to stdout")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary to stdout on exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        report = capture_serial(
            port=args.port,
            baud=args.baud,
            seconds=args.seconds,
            out_path=args.out,
            reset=args.reset,
            required_patterns=args.required,
            forbidden_patterns=args.forbidden,
            encoding=args.encoding,
            echo=not args.quiet and not args.json,
        )
    except RuntimeError as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        sys.stderr.write(
            f"\n[SERIAL] {status} port={report['port']} bytes={report['bytes_captured']} "
            f"lines={report['lines_captured']} elapsed={report['elapsed_s']}s\n"
        )
        if report["missing_required"]:
            sys.stderr.write(f"[SERIAL] Missing required patterns: {report['missing_required']}\n")
        if report["matched_forbidden"]:
            sys.stderr.write(f"[SERIAL] Matched forbidden patterns: {report['matched_forbidden']}\n")

    return 0 if report["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
