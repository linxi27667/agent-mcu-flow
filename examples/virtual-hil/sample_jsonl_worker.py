#!/usr/bin/env python3
"""Minimal stdlib-only JSON Lines virtual HIL worker example.

Implements the wire contract from `docs/VIRTUAL_HIL_INTERFACE.md` Section 2:
- Reads startup configuration JSON from stdin line 1.
- Processes command JSON objects on subsequent lines.
- Emits event JSON objects on stdout and diagnostics exclusively on stderr.
"""
from __future__ import annotations

import json
import sys


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    first_line = sys.stdin.readline()
    if not first_line.strip():
        _emit({"type": "error", "message": "Missing startup config on stdin line 1", "fatal": True})
        return 1

    cfg = json.loads(first_line)
    device = cfg.get("device", "STM32F407ZETx")
    sys.stderr.write(f"[sample-worker] booted virtual target={device}\n")
    sys.stderr.flush()

    virtual_ms = 0
    memory = {
        0x40023800: 0x03030000,
        0x40023804: 0x07405408,
        0x40023808: 0x0000940A,
        0x40023C00: 0x00000705,
    }
    state = "SAFETY_IDLE"

    _emit({"type": "system", "event": "booted", "virtual_ms": virtual_ms, "reason": "sample_worker"})
    _emit({
        "type": "rtt_tx",
        "channel": 0,
        "level": "I",
        "virtual_ms": 10,
        "message": f"[BOOT] {device} BOOT_OK",
    })
    state = "SAFETY_PRECHECK"
    _emit({"type": "state_change", "from_state": "SAFETY_IDLE", "state": state, "virtual_ms": 20, "reason": "selftest"})

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        cmd_obj = json.loads(line)
        cmd = cmd_obj.get("cmd")
        if cmd == "stop":
            _emit({"type": "system", "event": "stopped", "virtual_ms": virtual_ms, "reason": "stop_cmd"})
            return 0
        if cmd == "step_ms":
            virtual_ms += max(0, int(cmd_obj.get("duration_ms", 0)))
        elif cmd == "set_pin":
            virtual_ms += 10
            pin = str(cmd_obj.get("pin", "")).upper()
            val = 1 if int(cmd_obj.get("value", 0)) else 0
            _emit({"type": "gpio_change", "pin": pin, "state": val, "virtual_ms": virtual_ms})
            if pin == "PA0" and val == 1:
                state = "SAFETY_FAULT"
                _emit({"type": "state_change", "from_state": "SAFETY_PRECHECK", "state": state, "virtual_ms": virtual_ms + 5, "reason": "estop"})
                _emit({"type": "gpio_change", "pin": "PG13", "state": 1, "virtual_ms": virtual_ms + 5})
                _emit({
                    "type": "rtt_tx",
                    "channel": 0,
                    "level": "W",
                    "virtual_ms": virtual_ms + 6,
                    "message": "[FSM] SAFETY SAFETY_PRECHECK -> SAFETY_FAULT",
                })
        elif cmd == "read_mem":
            addr = int(str(cmd_obj["address"]), 0) if isinstance(cmd_obj["address"], str) else int(cmd_obj["address"])
            words = max(1, int(cmd_obj.get("words", 1)))
            vals = [memory.get(addr + i * 4, 0) for i in range(words)]
            _emit({
                "type": "mem_read_reply",
                "request_id": cmd_obj.get("request_id"),
                "address": addr,
                "words_u32": vals,
                "virtual_ms": virtual_ms,
            })
        elif cmd == "reset":
            virtual_ms = 0
            state = "SAFETY_IDLE"
            _emit({"type": "system", "event": "reboot", "virtual_ms": 0, "reason": cmd_obj.get("mode", "core")})

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
