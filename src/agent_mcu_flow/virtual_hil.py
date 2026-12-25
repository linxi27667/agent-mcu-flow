"""Zero-dependency virtual HIL simulation backends (`virtual` & `velxio`).

Implements the contract defined in `docs/VIRTUAL_HIL_INTERFACE.md` using Python
stdlib only:
1. `virtual`: deterministic local playbook/state-machine simulator and
   process-isolated JSON Lines worker runner (QEMU / Renode / custom plant).
2. `velxio`: optional external bridge adapter probing an external Velxio HTTP
   service (RFC 6455 stdlib WebSocket client) or CLI wrapper. Never fabricates
   connections when offline, and never copies AGPLv3 Velxio source code.

Honesty guarantee: every result emitted by this module keeps
`"hardware_verified": False` and reports `"virtual_verified"` separately.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Protocol

from agent_mcu_flow.log_analyze import analyze_log
from agent_mcu_flow.probe_rs import SUPPORTED_HW_BACKENDS
from agent_mcu_flow.rtt_bridge import audit_rtt_log
from agent_mcu_flow.svd import TargetBackend

SUPPORTED_VIRTUAL_BACKENDS = ("virtual", "velxio")
SUPPORTED_HIL_BACKENDS = (*SUPPORTED_HW_BACKENDS, *SUPPORTED_VIRTUAL_BACKENDS)

_VELXIO_OSS_SUPPORTED_FAMILIES = ("avr", "rp2040", "esp32", "esp32s3", "esp32c3")
_VELXIO_PRO_ONLY_FAMILIES = ("stm32", "rpi_linux")
_DEFAULT_VELXIO_LOCAL_URL = "http://127.0.0.1:3080"
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_ELF_MACHINES = {
    40: "arm",
    94: "xtensa",
    243: "riscv",
    3: "x86",
    62: "x86_64",
}
_TARGET_ARCH_COMPAT: dict[str, set[str]] = {
    "stm32": {"arm"},
    "mspm0": {"arm"},
    "rp2040": {"arm"},
    "esp32": {"xtensa", "riscv"},
    "ch32": {"riscv"},
}


class VirtualHilBackend(Protocol):
    """Protocol mirroring `docs/VIRTUAL_HIL_INTERFACE.md` Section 3."""

    name: str

    def start(self, config: dict[str, Any]) -> None: ...
    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]: ...
    def read_core_regs(self) -> dict[str, int]: ...
    def set_pin(self, pin: str | int, value: int) -> None: ...
    def send_uart(self, uart: int, payload: bytes) -> None: ...
    def drain_events(self, timeout_s: float = 0.5) -> list[dict[str, Any]]: ...
    def stop(self) -> None: ...


class VelxioOfflineError(RuntimeError):
    """Raised when an external Velxio service/CLI is unreachable or unconfigured."""

    def __init__(self, message: str, diagnostics: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


def _parse_int_key(value: int | str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Boolean is not a valid address/integer: {value!r}")
    if isinstance(value, int):
        return value
    s = str(value).strip()
    return int(s, 0)


def _normalize_pin_key(pin: str | int) -> str:
    return str(pin).strip().upper()


def _detect_level(message: str) -> str | None:
    if re.search(r"\[(?:E|ERR|ERROR|FATAL)\]|HardFault|BusFault|Guru Meditation|assert_failed", message, re.I):
        return "E"
    if re.search(r"\[(?:W|WRN|WARN|WARNING)\]", message, re.I):
        return "W"
    if re.search(r"\[(?:D|DBG|DEBUG|TRACE)\]", message, re.I):
        return "D"
    if re.search(r"\[(?:I|INF|INFO|BOOT|FSM)\]", message, re.I):
        return "I"
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_virtual_flash_image(
    image_path: str | Path | None,
    *,
    target: str = "stm32",
    base_address: str | int | None = None,
    allow_missing_image: bool = False,
) -> dict[str, Any]:
    """Validate firmware image headers/format without flashing physical silicon."""
    norm_target = (target or "stm32").strip().lower()
    if not image_path:
        if allow_missing_image:
            return {
                "passed": True,
                "image_present": False,
                "format": "none",
                "target": norm_target,
                "warnings": ["No firmware image provided; scenario executed in logic-only mode."],
                "errors": [],
                "virtual_flash_only": True,
            }
        return {
            "passed": False,
            "image_present": False,
            "format": "missing",
            "target": norm_target,
            "warnings": [],
            "errors": ["Firmware image path is required for virtual flash check (or pass allow_missing_image=True)."],
            "virtual_flash_only": True,
        }

    p = Path(image_path).resolve()
    if not p.is_file():
        if allow_missing_image:
            return {
                "passed": True,
                "image_present": False,
                "image_path": str(p),
                "format": "missing_allowed",
                "target": norm_target,
                "warnings": [f"Firmware image not found ({p.name}); continuing in scenario-only mode."],
                "errors": [],
                "virtual_flash_only": True,
            }
        return {
            "passed": False,
            "image_present": False,
            "image_path": str(p),
            "format": "missing",
            "target": norm_target,
            "warnings": [],
            "errors": [f"Firmware image not found: {p}"],
            "virtual_flash_only": True,
        }

    raw = p.read_bytes()
    size_bytes = len(raw)
    sha256 = _sha256_file(p)
    suffix = p.suffix.lower()
    warnings: list[str] = []
    errors: list[str] = []
    fmt = "unknown"
    arch: str | None = None
    entry_point: str | None = None

    if raw[:4] == b"\x7fELF":
        fmt = "elf32" if (len(raw) >= 5 and raw[4] == 1) else "elf"
        if len(raw) < 52:
            errors.append("Truncated ELF header (<52 bytes).")
        else:
            ei_class = raw[4]
            ei_data = raw[5]
            endian = "<" if ei_data == 1 else (">" if ei_data == 2 else None)
            if ei_class != 1:
                warnings.append(f"ELF class={ei_class} (expected ELF32 class=1 for typical MCU firmware).")
            if endian is None:
                errors.append(f"Invalid ELF endianness byte: {ei_data}")
            else:
                e_machine = struct.unpack_from(f"{endian}H", raw, 18)[0]
                e_entry = struct.unpack_from(f"{endian}I", raw, 24)[0]
                arch = _ELF_MACHINES.get(e_machine, f"machine_{e_machine}")
                entry_point = f"0x{e_entry:08X}"
                expected = _TARGET_ARCH_COMPAT.get(norm_target)
                if expected and arch not in expected:
                    errors.append(
                        f"ELF architecture '{arch}' does not match target '{norm_target}' "
                        f"(expected {', '.join(sorted(expected))})."
                    )
    elif suffix in {".hex", ".ihex"}:
        fmt = "hex"
        lines = [ln.strip() for ln in raw.decode("ascii", errors="replace").splitlines() if ln.strip()]
        if not lines or not all(ln.startswith(":") for ln in lines):
            errors.append("Invalid Intel HEX file: non-empty lines must start with ':'.")
        elif not any(ln.startswith(":00000001") for ln in lines):
            warnings.append("Intel HEX file is missing an EOF record (:00000001FF).")
    elif suffix == ".bin":
        fmt = "bin"
        if size_bytes == 0:
            errors.append("Raw .bin image is empty (0 bytes).")
        if base_address is None:
            errors.append("Raw .bin image requires base_address (e.g. 0x08000000 or 0x10000) for virtual flash check.")
    elif suffix == ".uf2":
        fmt = "uf2"
        if size_bytes < 512 or size_bytes % 512 != 0:
            errors.append("Invalid UF2 image: size must be a non-zero multiple of 512 bytes.")
        elif raw[:4] != b"UF2\n" or raw[4:8] != b"\x57\x51\x5d\x9e":
            errors.append("Invalid UF2 magic header.")
    else:
        errors.append(f"Unsupported firmware image format '{suffix or p.name}'; expected .elf/.hex/.bin/.uf2.")

    return {
        "passed": len(errors) == 0,
        "image_present": True,
        "image_path": str(p),
        "format": fmt,
        "target": norm_target,
        "arch": arch,
        "entry_point": entry_point,
        "base_address": f"0x{_parse_int_key(base_address):08X}" if base_address is not None else None,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "warnings": warnings,
        "errors": errors,
        "virtual_flash_only": True,
    }


def load_virtual_scenario(path_or_data: str | Path | dict[str, Any]) -> tuple[dict[str, Any], Path | None]:
    """Load a standalone scenario JSON or the `virtual_hardware` section of `mcu_flow.json`."""
    if isinstance(path_or_data, dict):
        data = dict(path_or_data)
        base_dir: Path | None = None
    else:
        p = Path(path_or_data).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Virtual HIL scenario/config file not found: {p}")
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("Virtual HIL scenario file must contain a JSON object.")
        base_dir = p.parent

    if isinstance(data.get("virtual_hardware"), dict):
        vh = dict(data["virtual_hardware"])
        merged: dict[str, Any] = {
            "project": data.get("project") or vh.get("project") or "virtual_mcu",
            "target": data.get("target") or vh.get("target") or "stm32",
            "device": data.get("device") or vh.get("device") or "",
            "build": data.get("build") or {},
            "hardware": data.get("hardware") or {},
            **vh,
        }
        return merged, base_dir
    return data, base_dir


def _extract_event_text(ev: dict[str, Any]) -> str | None:
    etype = ev.get("type")
    if etype == "rtt_tx":
        msg = ev.get("message")
        return str(msg) if msg is not None else None
    if etype == "uart_tx":
        if ev.get("text") is not None:
            return str(ev["text"])
        if ev.get("data_b64"):
            try:
                return base64.b64decode(str(ev["data_b64"])).decode("utf-8", errors="replace")
            except (ValueError, OSError):
                return None
    return None


def events_to_rtt_jsonl(events: list[dict[str, Any]], *, source: str = "virtual") -> tuple[list[dict[str, Any]], str, str]:
    """Convert virtual HIL events into Pyqt_Rtt_Viewer v2.0 JSONL records and combined log text."""
    records: list[dict[str, Any]] = []
    text_lines: list[str] = []

    for ev in events:
        etype = ev.get("type")
        if etype not in {"rtt_tx", "uart_tx"}:
            continue
        raw_text = _extract_event_text(ev)
        if not raw_text:
            continue
        ts_ms = int(ev.get("virtual_ms", 0))
        default_ch = int(ev.get("channel", 0)) if etype == "rtt_tx" else int(ev.get("uart", 0))
        ch_name = f"CH{default_ch}" if etype == "rtt_tx" else f"UART{default_ch}"
        explicit_lvl = ev.get("level")

        for line in raw_text.splitlines() or [raw_text]:
            clean = line.rstrip("\r\n")
            if not clean:
                continue
            lvl = str(explicit_lvl).upper() if explicit_lvl else _detect_level(clean)
            records.append(
                {
                    "ts_ms": ts_ms,
                    "timestamp": None,
                    "channel": default_ch,
                    "channel_name": ch_name,
                    "level": lvl,
                    "message": clean,
                    "bytes": len(clean.encode("utf-8")),
                    "source": source,
                }
            )
            text_lines.append(clean)

    jsonl_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if records else "")
    return records, jsonl_text, "\n".join(text_lines) + ("\n" if text_lines else "")


def evaluate_virtual_assertions(
    *,
    events: list[dict[str, Any]],
    combined_log: str,
    memory: dict[int, int] | None,
    pin_history: list[dict[str, Any]],
    state_history: list[dict[str, Any]],
    final_state: str | None,
    assertions: dict[str, Any],
) -> list[dict[str, Any]]:
    """Evaluate deterministic assertions across logs, GPIO history, FSM states, events, and memory."""
    results: list[dict[str, Any]] = []

    for pat in assertions.get("required_log_patterns") or []:
        ok = bool(re.search(str(pat), combined_log))
        results.append(
            {
                "kind": "required_log_pattern",
                "target": str(pat),
                "passed": ok,
                "message": f"Matched /{pat}/" if ok else f"Missing required log pattern: {pat}",
            }
        )

    for pat in assertions.get("forbidden_log_patterns") or []:
        matched = bool(re.search(str(pat), combined_log))
        results.append(
            {
                "kind": "forbidden_log_pattern",
                "target": str(pat),
                "passed": not matched,
                "message": f"Clean (no /{pat}/)" if not matched else f"Forbidden log pattern matched: {pat}",
            }
        )

    for exp in assertions.get("expect_gpio") or []:
        pin_key = _normalize_pin_key(exp["pin"])
        want_state = 1 if int(exp["state"]) else 0
        min_ms = exp.get("at_or_after_ms")
        max_ms = exp.get("at_or_before_ms")
        hits = [
            h
            for h in pin_history
            if _normalize_pin_key(h["pin"]) == pin_key
            and int(h["state"]) == want_state
            and (min_ms is None or int(h["virtual_ms"]) >= int(min_ms))
            and (max_ms is None or int(h["virtual_ms"]) <= int(max_ms))
        ]
        ok = len(hits) > 0
        results.append(
            {
                "kind": "expect_gpio",
                "target": f"{pin_key}={want_state}",
                "passed": ok,
                "message": (
                    f"{pin_key} reached {want_state} at {hits[0]['virtual_ms']} ms"
                    if ok
                    else f"{pin_key} never reached {want_state} within [{min_ms}, {max_ms}] ms"
                ),
            }
        )

    # Check ordered subsequence of expected FSM states
    exp_states = list(assertions.get("expect_states") or [])
    if exp_states:
        observed = [str(s["state"]) for s in state_history]
        idx = 0
        for st_name in observed:
            if idx < len(exp_states) and st_name == str(exp_states[idx]):
                idx += 1
        ok = idx == len(exp_states)
        results.append(
            {
                "kind": "expect_states",
                "target": " -> ".join(str(x) for x in exp_states),
                "passed": ok,
                "message": (
                    f"Observed expected state sequence: {observed}"
                    if ok
                    else f"Missing state '{exp_states[idx]}' in observed sequence: {observed}"
                ),
            }
        )

    if assertions.get("expect_final_state") is not None:
        want_final = str(assertions["expect_final_state"])
        ok = final_state == want_final
        results.append(
            {
                "kind": "expect_final_state",
                "target": want_final,
                "passed": ok,
                "message": f"Final state is '{final_state}'" if ok else f"Expected final state '{want_final}', got '{final_state}'",
            }
        )

    for exp_ev in assertions.get("expect_events") or []:
        ev_type = exp_ev.get("type")
        ok = any(
            ev.get("type") == ev_type and all(ev.get(k) == v for k, v in exp_ev.items() if k != "type")
            for ev in events
        )
        results.append(
            {
                "kind": "expect_event",
                "target": json.dumps(exp_ev, ensure_ascii=False, sort_keys=True),
                "passed": ok,
                "message": f"Observed matching '{ev_type}' event" if ok else f"No event matched: {exp_ev}",
            }
        )

    mem_map = memory or {}
    for addr_raw, want_raw in (assertions.get("expect_memory") or {}).items():
        addr = _parse_int_key(addr_raw)
        want = _parse_int_key(want_raw)
        actual = mem_map.get(addr)
        ok = actual == want
        actual_txt = f"0x{actual:08X}" if actual is not None else "missing"
        results.append(
            {
                "kind": "expect_memory",
                "target": f"0x{addr:08X}=0x{want:08X}",
                "passed": ok,
                "message": f"0x{addr:08X} == 0x{want:08X}" if ok else f"0x{addr:08X} expected 0x{want:08X}, got {actual_txt}",
            }
        )

    return results


class VirtualScenarioBackend(TargetBackend):
    """Pure-stdlib deterministic state-machine and playbook virtual MCU backend."""

    name = "virtual"

    def __init__(self, scenario: dict[str, Any] | str | Path | None = None):
        self._scenario: dict[str, Any] = {}
        self._memory: dict[int, int] = {}
        self._core_regs: dict[str, int] = {}
        self._pins: dict[str, int] = {}
        self._pin_history: list[dict[str, Any]] = []
        self._state: str | None = None
        self._state_history: list[dict[str, Any]] = []
        self._rules: list[dict[str, Any]] = []
        self._events: list[dict[str, Any]] = []
        self._pending: list[dict[str, Any]] = []
        self._virtual_ms: int = 0
        self._started: bool = False
        if scenario is not None:
            loaded, _ = load_virtual_scenario(scenario)
            self.start(loaded)

    def start(self, config: dict[str, Any]) -> None:
        self._scenario = dict(config)
        self._memory = {_parse_int_key(k): _parse_int_key(v) & 0xFFFFFFFF for k, v in (config.get("initial_memory") or {}).items()}
        self._core_regs = {str(k).upper(): _parse_int_key(v) & 0xFFFFFFFF for k, v in (config.get("initial_core_regs") or {}).items()}
        self._pins = {_normalize_pin_key(k): (1 if int(v) else 0) for k, v in (config.get("initial_pins") or {}).items()}
        self._pin_history = [
            {"pin": p, "state": val, "virtual_ms": 0, "source": "init"} for p, val in self._pins.items()
        ]
        self._state = str(config["initial_state"]) if config.get("initial_state") is not None else None
        self._state_history = (
            [{"state": self._state, "virtual_ms": 0, "reason": "init"}] if self._state is not None else []
        )
        self._rules = list(config.get("rules") or config.get("reactions") or [])
        self._events = []
        self._pending = []
        self._virtual_ms = 0
        self._started = True

        self._record_event({"type": "system", "event": "booted", "virtual_ms": 0, "reason": "virtual_start"})

        # Seed static timeline events sorted by virtual_ms
        timeline = sorted(
            list(config.get("events") or config.get("timeline") or []),
            key=lambda e: int(e.get("virtual_ms", 0)),
        )
        for ev in timeline:
            self._apply_event(dict(ev))

    def _record_event(self, ev: dict[str, Any]) -> None:
        self._events.append(ev)
        self._pending.append(ev)

    def _set_state(self, new_state: str, *, virtual_ms: int, reason: str = "rule") -> None:
        prev = self._state
        self._state = new_state
        self._state_history.append({"state": new_state, "from_state": prev, "virtual_ms": virtual_ms, "reason": reason})
        self._record_event(
            {
                "type": "state_change",
                "from_state": prev,
                "state": new_state,
                "virtual_ms": virtual_ms,
                "reason": reason,
            }
        )

    def _apply_event(self, ev: dict[str, Any]) -> None:
        ts = int(ev.get("virtual_ms", self._virtual_ms))
        if ts > self._virtual_ms:
            self._virtual_ms = ts
        ev["virtual_ms"] = ts
        etype = ev.get("type")
        if etype == "gpio_change":
            pin_key = _normalize_pin_key(ev["pin"])
            st_val = 1 if int(ev["state"]) else 0
            ev["pin"] = pin_key
            ev["state"] = st_val
            self._pins[pin_key] = st_val
            self._pin_history.append({"pin": pin_key, "state": st_val, "virtual_ms": ts, "source": "event"})
            self._record_event(ev)
        elif etype == "mem_write":
            addr = _parse_int_key(ev["address"])
            val = _parse_int_key(ev["value"]) & 0xFFFFFFFF
            self._memory[addr] = val
            self._record_event({"type": "mem_write", "address": addr, "value": val, "virtual_ms": ts})
        elif etype == "state_change":
            self._set_state(str(ev["state"]), virtual_ms=ts, reason=str(ev.get("reason", "timeline")))
        else:
            self._record_event(ev)

    def _rule_matches(self, rule: dict[str, Any], cmd_obj: dict[str, Any]) -> bool:
        when = rule.get("when") or {}
        if when.get("cmd") and str(when["cmd"]) != str(cmd_obj.get("cmd")):
            return False
        if when.get("from_state") is not None and str(when["from_state"]) != str(self._state):
            return False
        if when.get("pin") is not None and _normalize_pin_key(when["pin"]) != _normalize_pin_key(cmd_obj.get("pin", "")):
            return False
        if when.get("value") is not None and int(when["value"]) != int(cmd_obj.get("value", -1)):
            return False
        if when.get("uart") is not None and int(when["uart"]) != int(cmd_obj.get("uart", -1)):
            return False
        if when.get("channel") is not None and int(when["channel"]) != int(cmd_obj.get("channel", -1)):
            return False
        if when.get("min_mv") is not None and int(cmd_obj.get("millivolts", -1)) < int(when["min_mv"]):
            return False
        if when.get("max_mv") is not None and int(cmd_obj.get("millivolts", 10**9)) > int(when["max_mv"]):
            return False
        if when.get("bus") is not None and int(when["bus"]) != int(cmd_obj.get("bus", -1)):
            return False
        if when.get("addr") is not None and _parse_int_key(when["addr"]) != _parse_int_key(cmd_obj.get("addr", -1)):
            return False
        if when.get("contains") is not None:
            payload = str(cmd_obj.get("text", ""))
            if str(when["contains"]) not in payload:
                return False
        return True

    def _trigger_rules(self, cmd_obj: dict[str, Any], *, at_ms: int) -> None:
        if at_ms > self._virtual_ms:
            self._virtual_ms = at_ms
        for rule in self._rules:
            if not self._rule_matches(rule, cmd_obj):
                continue
            delay_ms = int(rule.get("delay_ms", 0))
            ev_ms = at_ms + max(0, delay_ms)
            if ev_ms > self._virtual_ms:
                self._virtual_ms = ev_ms
            if rule.get("to_state") is not None:
                self._set_state(str(rule["to_state"]), virtual_ms=ev_ms, reason=str(rule.get("name", "rule")))
            for pin_name, pin_val in (rule.get("set_pins") or {}).items():
                self._apply_event({"type": "gpio_change", "pin": pin_name, "state": pin_val, "virtual_ms": ev_ms})
            for addr_raw, val_raw in (rule.get("write_mem") or {}).items():
                self._apply_event({"type": "mem_write", "address": addr_raw, "value": val_raw, "virtual_ms": ev_ms})
            for emitted in rule.get("emit") or []:
                ev_copy = dict(emitted)
                ev_copy["virtual_ms"] = ev_ms + int(ev_copy.get("offset_ms", 0))
                ev_copy.pop("offset_ms", None)
                self._apply_event(ev_copy)
            if rule.get("stop_after"):
                break

    def set_pin(self, pin: str | int, value: int, *, pull: str = "none", at_ms: int | None = None) -> None:
        ts = self._virtual_ms if at_ms is None else int(at_ms)
        pin_key = _normalize_pin_key(pin)
        bit = 1 if int(value) else 0
        self._pins[pin_key] = bit
        self._pin_history.append({"pin": pin_key, "state": bit, "virtual_ms": ts, "source": "stimulus"})
        self._record_event({"type": "gpio_change", "pin": pin_key, "state": bit, "pull": pull, "virtual_ms": ts})
        self._trigger_rules({"cmd": "set_pin", "pin": pin_key, "value": bit, "pull": pull}, at_ms=ts)

    def set_adc(self, channel: int, millivolts: int, *, at_ms: int | None = None) -> None:
        ts = self._virtual_ms if at_ms is None else int(at_ms)
        self._trigger_rules({"cmd": "set_adc", "channel": int(channel), "millivolts": int(millivolts)}, at_ms=ts)

    def send_uart(self, uart: int, payload: bytes, *, at_ms: int | None = None) -> None:
        ts = self._virtual_ms if at_ms is None else int(at_ms)
        text = payload.decode("utf-8", errors="replace")
        self._trigger_rules(
            {"cmd": "uart_send", "uart": int(uart), "data_b64": base64.b64encode(payload).decode("ascii"), "text": text},
            at_ms=ts,
        )

    def apply_stimulus(self, stim: dict[str, Any]) -> None:
        ts = int(stim.get("at_ms", self._virtual_ms))
        if ts > self._virtual_ms:
            self._virtual_ms = ts
        cmd = str(stim.get("cmd", "")).strip()
        if cmd == "set_pin":
            self.set_pin(stim["pin"], int(stim["value"]), pull=str(stim.get("pull", "none")), at_ms=ts)
        elif cmd == "set_adc":
            self.set_adc(int(stim["channel"]), int(stim["millivolts"]), at_ms=ts)
        elif cmd == "uart_send":
            if stim.get("data_b64"):
                payload = base64.b64decode(str(stim["data_b64"]))
            else:
                payload = str(stim.get("text", "")).encode("utf-8")
            self.send_uart(int(stim.get("uart", 0)), payload, at_ms=ts)
        elif cmd == "i2c_response":
            self._trigger_rules(dict(stim), at_ms=ts)
        elif cmd == "spi_response":
            self._trigger_rules(dict(stim), at_ms=ts)
        elif cmd == "reset":
            self._record_event({"type": "system", "event": "reboot", "mode": stim.get("mode", "core"), "virtual_ms": ts})
            self._trigger_rules({"cmd": "reset", "mode": stim.get("mode", "core")}, at_ms=ts)
        elif cmd == "step_ms":
            self._virtual_ms = max(self._virtual_ms, ts + max(0, int(stim.get("duration_ms", 0))))
        elif cmd == "read_mem":
            addr = _parse_int_key(stim["address"])
            words = int(stim.get("words", 1))
            vals = [self._memory.get(addr + i * 4, 0) for i in range(max(1, words))]
            self._record_event(
                {
                    "type": "mem_read_reply",
                    "request_id": stim.get("request_id"),
                    "address": addr,
                    "words_u32": vals,
                    "virtual_ms": ts,
                }
            )
        elif cmd == "stop":
            self.stop()
        else:
            raise ValueError(f"Unsupported virtual HIL stimulus command: {cmd!r}")

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        _ = halt
        return {addr: self._memory.get(addr, 0) for addr in addresses}

    def read_core_regs(self) -> dict[str, int]:
        return dict(self._core_regs)

    def drain_events(self, timeout_s: float = 0.5) -> list[dict[str, Any]]:
        _ = timeout_s
        out = list(self._pending)
        self._pending.clear()
        return out

    def stop(self) -> None:
        if self._started:
            self._record_event({"type": "system", "event": "stopped", "virtual_ms": self._virtual_ms, "reason": "normal"})
            self._started = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "events": list(self._events),
            "memory": dict(self._memory),
            "pins": dict(self._pins),
            "pin_history": list(self._pin_history),
            "final_state": self._state,
            "state_history": list(self._state_history),
            "virtual_ms": self._virtual_ms,
        }


def run_jsonl_worker_session(
    worker_cmd: list[str],
    *,
    config: dict[str, Any],
    stimuli: list[dict[str, Any]] | None = None,
    virtual_ms: int = 2000,
    timeout_s: float = 15.0,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Run an isolated JSON Lines worker subprocess per `docs/VIRTUAL_HIL_INTERFACE.md` Section 2."""
    if not worker_cmd or not isinstance(worker_cmd, list):
        raise ValueError("worker_cmd must be a non-empty list of argv strings")

    events: list[dict[str, Any]] = []
    stderr_lines: list[str] = []
    ev_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    proc = subprocess.Popen(
        [str(x) for x in worker_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        cwd=str(cwd) if cwd else None,
    )

    def _read_stdout() -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    ev_queue.put(parsed)
            except json.JSONDecodeError:
                stderr_lines.append(f"[non-json stdout] {line}")
        ev_queue.put(None)

    def _read_stderr() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            stderr_lines.append(raw.rstrip("\r\n"))

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    memory: dict[int, int] = {}
    pin_history: list[dict[str, Any]] = []
    final_pins: dict[str, int] = {}
    state_history: list[dict[str, Any]] = []
    final_state: str | None = None
    fatal_errors: list[str] = []

    def _ingest_event(ev: dict[str, Any]) -> None:
        events.append(ev)
        et = ev.get("type")
        if et == "gpio_change" and "pin" in ev and "state" in ev:
            pk = _normalize_pin_key(ev["pin"])
            sv = 1 if int(ev["state"]) else 0
            final_pins[pk] = sv
            pin_history.append({"pin": pk, "state": sv, "virtual_ms": int(ev.get("virtual_ms", 0)), "source": "worker"})
        elif et == "state_change" and "state" in ev:
            final_state_local = str(ev["state"])
            nonlocal final_state
            final_state = final_state_local
            state_history.append(
                {
                    "state": final_state_local,
                    "from_state": ev.get("from_state"),
                    "virtual_ms": int(ev.get("virtual_ms", 0)),
                    "reason": str(ev.get("reason", "worker")),
                }
            )
        elif et == "mem_read_reply" and isinstance(ev.get("words_u32"), list) and "address" in ev:
            base = _parse_int_key(ev["address"])
            for idx, word in enumerate(ev["words_u32"]):
                memory[base + idx * 4] = int(word) & 0xFFFFFFFF
        elif et == "error" and ev.get("fatal", False):
            fatal_errors.append(str(ev.get("message", "worker fatal error")))

    def _drain_pending(wait_s: float = 0.05) -> None:
        deadline = time.monotonic() + wait_s
        while True:
            rem = max(0.0, deadline - time.monotonic())
            try:
                item = ev_queue.get(timeout=rem if rem > 0 else 0.01)
            except queue.Empty:
                break
            if item is None:
                ev_queue.put(None)
                break
            _ingest_event(item)

    try:
        assert proc.stdin is not None
        init_payload = {
            "schema_version": "1.0",
            "max_virtual_ms": int(virtual_ms),
            **config,
        }
        proc.stdin.write(json.dumps(init_payload, ensure_ascii=False) + "\n")
        proc.stdin.flush()

        ordered_stimuli = sorted(list(stimuli or []), key=lambda s: int(s.get("at_ms", 0)))
        for idx, stim in enumerate(ordered_stimuli):
            cmd_obj = {k: v for k, v in stim.items() if k != "at_ms"}
            if cmd_obj.get("cmd") == "read_mem" and "request_id" not in cmd_obj:
                cmd_obj["request_id"] = f"req-{idx}"
            proc.stdin.write(json.dumps(cmd_obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            _drain_pending(wait_s=0.05)

        proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
        proc.stdin.flush()
        proc.stdin.close()

        # Drain remaining events until worker exits and stdout closes
        eof_deadline = time.monotonic() + max(1.0, float(timeout_s))
        while time.monotonic() < eof_deadline:
            try:
                item = ev_queue.get(timeout=0.1)
            except queue.Empty:
                if proc.poll() is not None and not t_out.is_alive():
                    break
                continue
            if item is None:
                break
            _ingest_event(item)

        try:
            proc.wait(timeout=max(0.5, eof_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            fatal_errors.append(f"Worker timed out after {timeout_s}s and was terminated.")
    finally:
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)

    return {
        "returncode": proc.returncode,
        "events": events,
        "stderr": "\n".join(stderr_lines).strip(),
        "memory": memory,
        "pins": final_pins,
        "pin_history": pin_history,
        "final_state": final_state,
        "state_history": state_history,
        "fatal_errors": fatal_errors,
    }


def _finalize_virtual_report(
    *,
    backend: str,
    engine: str,
    project: str,
    target: str,
    device: str,
    flash_check: dict[str, Any],
    events: list[dict[str, Any]],
    memory: dict[int, int],
    pins: dict[str, int],
    pin_history: list[dict[str, Any]],
    final_state: str | None,
    state_history: list[dict[str, Any]],
    assertions: dict[str, Any],
    extra_errors: list[str] | None = None,
    stderr: str = "",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    rtt_records, rtt_jsonl, combined_log = events_to_rtt_jsonl(events, source=backend)
    log_analysis = analyze_log(combined_log)
    rtt_audit = audit_rtt_log(rtt_jsonl, fmt="jsonl") if rtt_jsonl.strip() else {
        "passed": True,
        "format": "jsonl",
        "record_count": 0,
        "panics": [],
        "boot_loop": False,
        "channels": {},
        "levels": {},
    }

    assertion_results = evaluate_virtual_assertions(
        events=events,
        combined_log=combined_log,
        memory=memory,
        pin_history=pin_history,
        state_history=state_history,
        final_state=final_state,
        assertions=assertions,
    )

    errors = list(extra_errors or [])
    if not flash_check["passed"]:
        errors.extend(flash_check.get("errors") or ["Virtual flash check failed"])
    for ar in assertion_results:
        if not ar["passed"]:
            errors.append(ar["message"])
    if log_analysis.get("primary_issue") in {"crash", "watchdog", "memory"}:
        errors.append(f"Log issue detected: {log_analysis['primary_issue']}")
    if not rtt_audit.get("passed", True):
        errors.append("RTT audit failed (panic or boot loop detected in simulated log).")

    passed = len(errors) == 0
    artifacts: dict[str, str] = {}
    if out_dir is not None:
        od = Path(out_dir).resolve()
        od.mkdir(parents=True, exist_ok=True)
        ev_p = od / "virtual_events.json"
        ev_p.write_text(json.dumps(events, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        rtt_p = od / "virtual_rtt.jsonl"
        rtt_p.write_text(rtt_jsonl, encoding="utf-8", newline="\n")
        log_p = od / "virtual_capture.log"
        log_p.write_text(combined_log, encoding="utf-8", newline="\n")
        artifacts = {
            "events_path": str(ev_p),
            "rtt_jsonl_path": str(rtt_p),
            "capture_log_path": str(log_p),
        }

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "project": project,
        "target": target,
        "device": device,
        "status": "passed" if passed else "failed",
        "passed": passed,
        "hardware_verified": False,
        "virtual_verified": passed,
        "simulation_backend": backend,
        "engine": engine,
        "flash_check": flash_check,
        "event_count": len(events),
        "events": events,
        "rtt_record_count": len(rtt_records),
        "rtt_jsonl": rtt_jsonl,
        "rtt_audit": rtt_audit,
        "log_analysis": log_analysis,
        "final_pins": pins,
        "pin_history": pin_history,
        "final_state": final_state,
        "state_history": state_history,
        "memory_hex": {f"0x{k:08X}": f"0x{v:08X}" for k, v in sorted(memory.items())},
        "assertions": assertion_results,
        "errors": errors,
        "stderr": stderr,
        "artifacts": artifacts,
    }
    if out_dir is not None:
        rep_p = Path(out_dir).resolve() / "virtual_report.json"
        rep_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        report["artifacts"]["report_path"] = str(rep_p)
    return report


def run_virtual_hil_scenario(
    scenario_or_path: dict[str, Any] | str | Path,
    *,
    firmware_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    allow_missing_image: bool | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute a local deterministic `virtual` HIL scenario (playbook or JSON Lines worker)."""
    cfg, loaded_base = load_virtual_scenario(scenario_or_path)
    root_dir = base_dir or loaded_base or Path.cwd()

    project = str(cfg.get("project") or "virtual_mcu")
    target = str(cfg.get("target") or "stm32").strip().lower()
    device = str(cfg.get("device") or "")

    # Resolve firmware image if provided directly or in scenario/build config
    fw_raw = firmware_path or cfg.get("firmware_path") or (cfg.get("build") or {}).get("elf") or (cfg.get("build") or {}).get("firmware")
    resolved_fw: Path | None = None
    if fw_raw:
        p = Path(fw_raw)
        resolved_fw = p.resolve() if p.is_absolute() else (root_dir / p).resolve()

    missing_ok = (
        bool(allow_missing_image)
        if allow_missing_image is not None
        else bool(cfg.get("allow_missing_image", True if firmware_path is None and not cfg.get("firmware_path") else False))
    )
    flash_check = check_virtual_flash_image(
        resolved_fw,
        target=target,
        base_address=cfg.get("base_address"),
        allow_missing_image=missing_ok,
    )

    assertions: dict[str, Any] = dict(cfg.get("assertions") or {})
    hw_cfg = cfg.get("hardware") or {}
    for key in ("required_log_patterns", "forbidden_log_patterns"):
        if key not in assertions:
            vals = cfg.get(key) or hw_cfg.get(key)
            if vals:
                assertions[key] = list(vals)

    stimuli = list(cfg.get("stimuli") or [])
    worker_cmd_raw = cfg.get("worker_cmd")
    if worker_cmd_raw:
        worker_cmd = [str(x) for x in worker_cmd_raw]
        session = run_jsonl_worker_session(
            worker_cmd,
            config={
                "target": target,
                "device": device,
                "firmware_path": str(resolved_fw) if resolved_fw else None,
                "machine": cfg.get("machine"),
                "clock_hz": cfg.get("clock_hz"),
                "peripherals": cfg.get("peripherals") or [],
            },
            stimuli=stimuli,
            virtual_ms=int(cfg.get("virtual_ms", 2000)),
            timeout_s=float(cfg.get("timeout_s", 15.0)),
            cwd=root_dir,
        )
        extra_errs = list(session["fatal_errors"])
        if session["returncode"] not in (0, None):
            extra_errs.append(f"Virtual worker exited with code {session['returncode']}")
        return _finalize_virtual_report(
            backend="virtual",
            engine="worker",
            project=project,
            target=target,
            device=device,
            flash_check=flash_check,
            events=session["events"],
            memory=session["memory"],
            pins=session["pins"],
            pin_history=session["pin_history"],
            final_state=session["final_state"],
            state_history=session["state_history"],
            assertions=assertions,
            extra_errors=extra_errs,
            stderr=session["stderr"],
            out_dir=out_dir,
        )

    # Built-in pure-stdlib deterministic state-machine / playbook simulator
    sim = VirtualScenarioBackend(cfg)
    for stim in sorted(stimuli, key=lambda s: int(s.get("at_ms", 0))):
        sim.apply_stimulus(stim)
    sim.stop()
    snap = sim.snapshot()
    return _finalize_virtual_report(
        backend="virtual",
        engine="playbook",
        project=project,
        target=target,
        device=device,
        flash_check=flash_check,
        events=snap["events"],
        memory=snap["memory"],
        pins=snap["pins"],
        pin_history=snap["pin_history"],
        final_state=snap["final_state"],
        state_history=snap["state_history"],
        assertions=assertions,
        out_dir=out_dir,
    )


# ==================== Velxio Optional External Bridge ====================


def velxio_setup_hints(configured_url: str | None = None) -> dict[str, Any]:
    """Return actionable configuration instructions for external Velxio self-hosting or CLI."""
    url_hint = configured_url or _DEFAULT_VELXIO_LOCAL_URL
    return {
        "service": "velxio",
        "license_boundary": "External AGPLv3 service/CLI only; never vendored into MIT agent-mcu-flow.",
        "docker_run": (
            "docker run -d --name velxio -p 3080:80 "
            "-v velxio-data:/app/data "
            "-v velxio-arduino-libs:/root/.arduino15 "
            "-v velxio-ccache:/var/cache/ccache "
            "-v velxio-build:/var/lib/velxio-build "
            "ghcr.io/davidmonterocrespo24/velxio:master"
        ),
        "env_vars": {
            "VELXIO_URL": f"Base URL of a running Velxio instance (e.g. {url_hint})",
            "VELXIO_CLI": "Optional path to a JSON-Lines compatible Velxio CLI wrapper executable",
            "VELXIO_MCP_SCRIPT": "Optional path to backend/mcp_server.py (compile/Wokwi tools only)",
        },
        "oss_supported_families": list(_VELXIO_OSS_SUPPORTED_FAMILIES),
        "pro_only_families": list(_VELXIO_PRO_ONLY_FAMILIES),
        "offline_fallback": "agent-mcu hil-run <mcu_flow.json> --backend virtual",
        "docs_url": "https://velxio.dev/docs/boards/overview/",
    }


def _validate_http_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Unsupported Velxio URL '{url}'; expected http:// or https:// base URL.")
    return cleaned


def _http_get_json(url: str, *, timeout_s: float = 1.5) -> tuple[int | None, dict[str, Any] | None, str | None]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(body)
                return status, data if isinstance(data, dict) else None, None
            except json.JSONDecodeError:
                return status, None, f"Non-JSON response from {url}"
    except urllib.error.HTTPError as exc:
        return int(exc.code), None, f"HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return None, None, str(exc)


def probe_velxio(
    *,
    url: str | None = None,
    cli_path: str | None = None,
    mcp_script: str | None = None,
    timeout_s: float = 1.5,
    probe_default_local: bool = True,
) -> dict[str, Any]:
    """Auto-detect an external Velxio HTTP server, CLI wrapper, or MCP script (never fabricates availability)."""
    env_url = url or os.environ.get("VELXIO_URL")
    env_cli = cli_path or os.environ.get("VELXIO_CLI")
    env_mcp = mcp_script or os.environ.get("VELXIO_MCP_SCRIPT")

    errors: list[str] = []
    detected_cli: str | None = None
    if env_cli:
        cand = Path(env_cli)
        if cand.is_file():
            detected_cli = str(cand.resolve())
        else:
            hit = shutil.which(env_cli)
            if hit:
                detected_cli = hit
            else:
                errors.append(f"Configured Velxio CLI not found: {env_cli}")
    else:
        detected_cli = shutil.which("velxio")

    detected_mcp: str | None = None
    if env_mcp:
        mcp_p = Path(env_mcp)
        if mcp_p.is_file():
            detected_mcp = str(mcp_p.resolve())
        else:
            errors.append(f"Configured VELXIO_MCP_SCRIPT not found: {env_mcp}")

    endpoint: str | None = None
    ws_endpoint: str | None = None
    edition = "unknown"
    api_info: dict[str, Any] | None = None

    candidate_urls: list[str] = []
    if env_url:
        candidate_urls.append(_validate_http_url(env_url))
    elif probe_default_local:
        candidate_urls.append(_DEFAULT_VELXIO_LOCAL_URL)

    for cand_url in candidate_urls:
        st, health_data, err = _http_get_json(f"{cand_url}/health", timeout_s=timeout_s)
        if st == 200 and isinstance(health_data, dict) and health_data.get("status") == "healthy":
            endpoint = cand_url
            parsed = urllib.parse.urlparse(cand_url)
            ws_scheme = "wss" if parsed.scheme == "https" else "ws"
            ws_endpoint = f"{ws_scheme}://{parsed.netloc}/api/simulation/ws"
            _, root_data, _ = _http_get_json(f"{cand_url}/", timeout_s=timeout_s)
            if isinstance(root_data, dict):
                api_info = root_data
            lc_st, lc_data, _ = _http_get_json(f"{cand_url}/health/libcache", timeout_s=timeout_s)
            if lc_st == 200 and isinstance(lc_data, dict):
                if lc_data.get("overlay") == "oss":
                    edition = "oss"
                elif lc_data.get("overlay"):
                    edition = str(lc_data["overlay"])
            break
        if env_url:
            errors.append(f"Velxio HTTP probe failed at {cand_url}/health: {err or f'status={st}'}")

    if endpoint:
        mode = "http"
        available = True
    elif detected_cli:
        mode = "cli"
        available = True
    elif detected_mcp:
        mode = "mcp_only"
        available = False
    else:
        mode = "offline"
        available = False

    return {
        "available": available,
        "mode": mode,
        "edition": edition,
        "endpoint": endpoint,
        "ws_endpoint": ws_endpoint,
        "api_info": api_info,
        "cli_path": detected_cli,
        "mcp_script": detected_mcp,
        "supported_families": list(_VELXIO_OSS_SUPPORTED_FAMILIES) if edition in {"oss", "unknown"} else list(_VELXIO_OSS_SUPPORTED_FAMILIES + _VELXIO_PRO_ONLY_FAMILIES),
        "pro_only_families": list(_VELXIO_PRO_ONLY_FAMILIES),
        "errors": errors,
        "setup_hints": velxio_setup_hints(env_url),
    }


class _StdlibWebSocketClient:
    """Minimal RFC 6455 WebSocket client built strictly with Python stdlib."""

    def __init__(self, url: str, timeout_s: float = 5.0):
        self.url = url
        self.timeout_s = timeout_s
        self._sock: socket.socket | None = None
        self._rx_buf = bytearray()

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
            raise ValueError(f"Invalid WebSocket URL: {self.url!r}")
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += f"?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=self.timeout_s)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            self._sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            self._sock = raw_sock
        self._sock.settimeout(self.timeout_s)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(req.encode("ascii"))

        while b"\r\n\r\n" not in self._rx_buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed before response headers completed.")
            self._rx_buf.extend(chunk)

        sep_idx = self._rx_buf.index(b"\r\n\r\n")
        header_bytes = bytes(self._rx_buf[:sep_idx])
        del self._rx_buf[: sep_idx + 4]

        lines = header_bytes.decode("iso-8859-1", errors="replace").split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raise ConnectionError(f"WebSocket handshake rejected: {lines[0] if lines else 'empty'}")
        hdrs: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if hdrs.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("WebSocket Sec-WebSocket-Accept validation failed.")

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._rx_buf)))
            if not chunk:
                raise EOFError("WebSocket connection closed.")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask_key = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_json(self, obj: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def recv_json(self, *, timeout_s: float | None = None) -> dict[str, Any] | str | None:
        """Return parsed JSON dict, `'__EOF__'` on peer close, or `None` on read timeout."""
        assert self._sock is not None
        if timeout_s is not None:
            self._sock.settimeout(timeout_s)
        fragments = bytearray()
        while True:
            try:
                b0, b1 = self._recv_exact(2)
            except TimeoutError:
                return None
            except EOFError:
                return "__EOF__"
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length) if length > 0 else b""
            if masked:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # close
                return "__EOF__"
            if opcode == 0x9:  # ping -> pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in {0x1, 0x0}:
                fragments.extend(data)
                if fin:
                    text = fragments.decode("utf-8", errors="replace")
                    parsed = json.loads(text)
                    return parsed if isinstance(parsed, dict) else None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def _map_velxio_event(msg: dict[str, Any], default_ms: int) -> dict[str, Any]:
    mtype = str(msg.get("type") or "")
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    ts = int(data.get("virtual_ms", data.get("ts", default_ms)))
    if mtype == "serial_output":
        return {
            "type": "uart_tx",
            "uart": int(data.get("uart", 0)),
            "text": str(data.get("data", "")),
            "virtual_ms": ts,
        }
    if mtype == "gpio_change":
        return {
            "type": "gpio_change",
            "pin": str(data.get("pin", "")),
            "state": 1 if data.get("state") else 0,
            "virtual_ms": ts,
        }
    if mtype == "system":
        return {
            "type": "system",
            "event": str(data.get("event", "unknown")),
            "virtual_ms": ts,
            "reason": str(data.get("reason", "")),
        }
    if mtype == "error":
        return {
            "type": "error",
            "message": str(data.get("message", "velxio error")),
            "fatal": True,
            "virtual_ms": ts,
        }
    return {"type": mtype or "unknown", "virtual_ms": ts, **data}


def _map_stimulus_to_velxio_ws(stim: dict[str, Any], *, target: str) -> dict[str, Any] | None:
    cmd = str(stim.get("cmd", "")).strip()
    is_esp = target.startswith("esp32")
    if cmd == "set_pin":
        return {
            "type": "esp32_gpio_in" if is_esp else "stm32_gpio_in",
            "data": {"pin": stim["pin"], "state": 1 if int(stim["value"]) else 0},
        }
    if cmd == "uart_send":
        if stim.get("data_b64"):
            raw = list(base64.b64decode(str(stim["data_b64"])))
        else:
            raw = list(str(stim.get("text", "")).encode("utf-8"))
        return {
            "type": "esp32_serial_input" if is_esp else "stm32_serial_input",
            "data": {"uart": int(stim.get("uart", 0)), "bytes": raw},
        }
    if cmd == "set_adc" and is_esp:
        return {
            "type": "esp32_adc_set",
            "data": {"channel": int(stim["channel"]), "millivolts": float(stim["millivolts"])},
        }
    if cmd == "i2c_response" and is_esp:
        raw = base64.b64decode(str(stim["data_b64"])) if stim.get("data_b64") else b"\x00"
        return {
            "type": "esp32_i2c_response",
            "data": {"addr": int(stim["addr"]), "response": raw[0] if raw else 0},
        }
    return None


def _velxio_unavailable_report(
    *,
    project: str,
    target: str,
    device: str,
    probe: dict[str, Any],
    flash_check: dict[str, Any],
    reason: str,
    status: str = "unavailable",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema_version": "1.0",
        "project": project,
        "target": target,
        "device": device,
        "status": status,
        "passed": False,
        "connected": probe["mode"] == "http" and probe["available"],
        "available": probe["available"],
        "hardware_verified": False,
        "virtual_verified": False,
        "simulation_backend": "velxio",
        "engine": f"velxio_{probe['mode']}",
        "velxio_probe": probe,
        "flash_check": flash_check,
        "event_count": 0,
        "events": [],
        "rtt_record_count": 0,
        "assertions": [],
        "errors": [reason, *probe.get("errors", [])],
        "setup_hints": probe["setup_hints"],
        "artifacts": {},
    }
    if out_dir is not None:
        od = Path(out_dir).resolve()
        od.mkdir(parents=True, exist_ok=True)
        rep_p = od / "virtual_report.json"
        rep_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        report["artifacts"]["report_path"] = str(rep_p)
    return report


def run_velxio_hil_session(
    scenario_or_path: dict[str, Any] | str | Path,
    *,
    firmware_path: str | Path | None = None,
    url: str | None = None,
    cli_path: str | None = None,
    mcp_script: str | None = None,
    timeout_s: float = 5.0,
    probe_default_local: bool = True,
    allow_missing_image: bool | None = None,
    out_dir: str | Path | None = None,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a virtual HIL session via an external Velxio HTTP service or CLI wrapper."""
    cfg, loaded_base = load_virtual_scenario(scenario_or_path)
    root_dir = base_dir or loaded_base or Path.cwd()

    project = str(cfg.get("project") or "velxio_virtual")
    target = str(cfg.get("target") or "esp32").strip().lower()
    device = str(cfg.get("device") or "")

    vel_cfg = cfg.get("velxio") if isinstance(cfg.get("velxio"), dict) else {}
    fw_raw = firmware_path or cfg.get("firmware_path") or (cfg.get("build") or {}).get("elf") or (cfg.get("build") or {}).get("firmware")
    resolved_fw: Path | None = None
    if fw_raw:
        p = Path(fw_raw)
        resolved_fw = p.resolve() if p.is_absolute() else (root_dir / p).resolve()

    missing_ok = (
        bool(allow_missing_image)
        if allow_missing_image is not None
        else bool(cfg.get("allow_missing_image", True if firmware_path is None and not cfg.get("firmware_path") else False))
    )
    flash_check = check_virtual_flash_image(
        resolved_fw,
        target=target,
        base_address=cfg.get("base_address"),
        allow_missing_image=missing_ok,
    )

    probe = probe_velxio(
        url=url or vel_cfg.get("url"),
        cli_path=cli_path or vel_cfg.get("cli_path"),
        mcp_script=mcp_script or vel_cfg.get("mcp_script"),
        timeout_s=min(float(timeout_s), 3.0),
        probe_default_local=probe_default_local,
    )

    if not probe["available"]:
        if probe["mode"] == "mcp_only":
            reason = (
                "Only VELXIO_MCP_SCRIPT was detected (compile/Wokwi tools only); "
                "live GPIO/UART simulation requires a running Velxio HTTP server (`VELXIO_URL`) "
                "or a JSON-Lines CLI wrapper (`VELXIO_CLI`). Use `--backend virtual` for offline CI."
            )
        else:
            reason = (
                "Velxio external simulator is offline (no reachable HTTP /health endpoint and no `velxio` CLI). "
                "Start the Docker container or set `VELXIO_URL` / `VELXIO_CLI`, or switch to `--backend virtual`."
            )
        return _velxio_unavailable_report(
            project=project,
            target=target,
            device=device,
            probe=probe,
            flash_check=flash_check,
            reason=reason,
            out_dir=out_dir,
        )

    assertions: dict[str, Any] = dict(cfg.get("assertions") or {})
    hw_cfg = cfg.get("hardware") or {}
    for key in ("required_log_patterns", "forbidden_log_patterns"):
        if key not in assertions:
            vals = cfg.get(key) or hw_cfg.get(key)
            if vals:
                assertions[key] = list(vals)

    stimuli = list(cfg.get("stimuli") or [])

    # Mode 1: External CLI speaking JSON Lines protocol
    if probe["mode"] == "cli" and probe["cli_path"]:
        cli_args = [probe["cli_path"], *[str(x) for x in (vel_cfg.get("cli_args") or [])]]
        session = run_jsonl_worker_session(
            cli_args,
            config={
                "target": target,
                "device": device,
                "firmware_path": str(resolved_fw) if resolved_fw else None,
                "board": vel_cfg.get("board") or device or target,
            },
            stimuli=stimuli,
            virtual_ms=int(cfg.get("virtual_ms", 2000)),
            timeout_s=float(cfg.get("timeout_s", timeout_s)),
            cwd=root_dir,
        )
        extra_errs = list(session["fatal_errors"])
        if session["returncode"] not in (0, None):
            extra_errs.append(f"Velxio CLI exited with code {session['returncode']}")
        rep = _finalize_virtual_report(
            backend="velxio",
            engine="velxio_cli",
            project=project,
            target=target,
            device=device,
            flash_check=flash_check,
            events=session["events"],
            memory=session["memory"],
            pins=session["pins"],
            pin_history=session["pin_history"],
            final_state=session["final_state"],
            state_history=session["state_history"],
            assertions=assertions,
            extra_errors=extra_errs,
            stderr=session["stderr"],
            out_dir=out_dir,
        )
        rep["connected"] = True
        rep["velxio_probe"] = probe
        return rep

    # Mode 2: External Velxio HTTP/WebSocket service
    is_esp = target.startswith("esp32")
    is_stm32_or_rpi = target in {"stm32", "mspm0", "rpi_linux"}
    if is_stm32_or_rpi and probe["edition"] == "oss":
        return _velxio_unavailable_report(
            project=project,
            target=target,
            device=device,
            probe=probe,
            flash_check=flash_check,
            reason=(
                f"Target '{target}' is not enabled in the self-hosted Velxio OSS image "
                "(only AVR, RP2040, and ESP32/S3/C3 are included in OSS). "
                "Use `--backend virtual` for offline CI or attach a Velxio Pro/Desktop/QEMU worker."
            ),
            status="unsupported_board",
            out_dir=out_dir,
        )

    client_id = f"amf-{uuid.uuid4().hex[:12]}"
    ws_url = f"{probe['ws_endpoint']}/{client_id}"
    ws = _StdlibWebSocketClient(ws_url, timeout_s=max(1.0, float(timeout_s)))

    events: list[dict[str, Any]] = []
    pin_history: list[dict[str, Any]] = []
    final_pins: dict[str, int] = {}
    extra_errs: list[str] = []

    fw_b64: str | None = None
    if resolved_fw and resolved_fw.is_file():
        fw_b64 = base64.b64encode(resolved_fw.read_bytes()).decode("ascii")

    try:
        ws.connect()
        start_msg_type = "start_esp32" if is_esp else "start_stm32"
        stop_msg_type = "stop_esp32" if is_esp else "stop_stm32"
        ws.send_json(
            {
                "type": start_msg_type,
                "data": {
                    "board": vel_cfg.get("board") or device or target,
                    "firmware_b64": fw_b64,
                    "sensors": vel_cfg.get("sensors") or [],
                    "wifi_enabled": bool(vel_cfg.get("wifi_enabled", False)),
                    "bus_map": vel_cfg.get("bus_map") or {},
                },
            }
        )

        # Dispatch stimuli mapped to Velxio WS message types
        for stim in sorted(stimuli, key=lambda s: int(s.get("at_ms", 0))):
            mapped = _map_stimulus_to_velxio_ws(stim, target=target)
            if mapped is not None:
                ws.send_json(mapped)

        # Read events until stopped/error/timeout window expires
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        t0 = time.monotonic()
        while time.monotonic() < deadline:
            rem = max(0.05, min(0.5, deadline - time.monotonic()))
            msg = ws.recv_json(timeout_s=rem)
            if msg is None:
                continue
            if msg == "__EOF__" or not isinstance(msg, dict):
                break
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            ev = _map_velxio_event(msg, default_ms=elapsed_ms)
            events.append(ev)
            if ev["type"] == "gpio_change":
                pk = _normalize_pin_key(ev["pin"])
                sv = 1 if int(ev["state"]) else 0
                final_pins[pk] = sv
                pin_history.append({"pin": pk, "state": sv, "virtual_ms": ev["virtual_ms"], "source": "velxio"})
            elif ev["type"] == "error":
                extra_errs.append(str(ev.get("message", "Velxio simulation error")))
                break
            elif ev["type"] == "system" and ev.get("event") in {"stopped", "halted", "fault"}:
                if ev.get("event") == "fault":
                    extra_errs.append(f"Velxio guest fault: {ev.get('reason', '')}")
                break

        ws.send_json({"type": stop_msg_type, "data": {}})
    except (OSError, ValueError, ConnectionError, json.JSONDecodeError) as exc:
        extra_errs.append(f"Velxio WebSocket bridge error at {ws_url}: {exc}")
    finally:
        ws.close()

    rep = _finalize_virtual_report(
        backend="velxio",
        engine="velxio_http_ws",
        project=project,
        target=target,
        device=device,
        flash_check=flash_check,
        events=events,
        memory={},
        pins=final_pins,
        pin_history=pin_history,
        final_state=None,
        state_history=[],
        assertions=assertions,
        extra_errors=extra_errs,
        out_dir=out_dir,
    )
    rep["connected"] = True
    rep["velxio_probe"] = probe
    return rep
