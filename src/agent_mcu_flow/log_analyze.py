"""Structured MCU runtime log analyzer for [BOOT], [FSM] timelines/dwell times, and fault classification (stdlib only)."""
from __future__ import annotations

import re
from typing import Any

_FSM_PRIMARY_RE = re.compile(
    r"\[FSM\]\s+(\S+)\s+(\S+)\s*->\s*(\S+)(?:\s+reason=([^\s]+))?(?:\s+t=(\d+)(?:ms)?)?"
)
_FSM_ALT_REASON_RE = re.compile(r"\breason=([^\s]+)")
_FSM_ALT_TIME_RE = re.compile(r"\bt=(\d+)(?:ms)?\b")
_BOOT_RE = re.compile(r"\[BOOT\]")

# Ordered from highest specificity / severity to lowest
_ISSUE_RULES: list[tuple[str, str, str, re.Pattern[str]]] = [
    ("Guru Meditation", "ERROR", "crash", re.compile(r"Guru Meditation", re.IGNORECASE)),
    ("HardFault", "ERROR", "crash", re.compile(r"\b(?:HardFault|BusFault|UsageFault|MemManage)\b")),
    ("assert failed", "ERROR", "crash", re.compile(r"assert(?:ion)?\s+failed", re.IGNORECASE)),
    ("Brownout", "ERROR", "crash", re.compile(r"Brownout", re.IGNORECASE)),
    (
        "Stack overflow",
        "ERROR",
        "crash",
        re.compile(r"Stack canary watchpoint triggered|Stack overflow", re.IGNORECASE),
    ),
    ("Task watchdog", "ERROR", "watchdog", re.compile(r"Task watchdog", re.IGNORECASE)),
    (
        "Memory failure",
        "ERROR",
        "memory",
        re.compile(
            r"heap_caps_(?:malloc|calloc|realloc)\s+failed|Out of memory|CORRUPT HEAP|\bmalloc\s+failed\b",
            re.IGNORECASE,
        ),
    ),
    ("FAULT:", "ERROR", "fault_state", re.compile(r"FAULT:")),
    ("ERROR", "ERROR", "error", re.compile(r"(?:\[ERROR\]|\bERROR\b|^E\s*\(\d+\))")),
    ("WARN", "WARN", "warning", re.compile(r"(?:\[WARN(?:ING)?\]|\bWARN(?:ING)?\b|^W\s*\(\d+\))")),
]


def _context_window(lines: list[str], line_no: int, radius: int = 2) -> list[dict[str, Any]]:
    total = len(lines)
    start = max(1, line_no - radius)
    end = min(total, line_no + radius)
    return [{"line": idx, "text": lines[idx - 1]} for idx in range(start, end + 1)]


def analyze_log(log_text: str) -> dict[str, Any]:
    """Parse firmware serial/RTT logs into boot events, FSM timelines, fault entries, and primary issue category."""
    lines = log_text.splitlines()
    boot_lines: list[dict[str, Any]] = []

    all_transitions: list[dict[str, Any]] = []
    all_fault_transitions: list[dict[str, Any]] = []
    global_state_counts: dict[str, int] = {}
    modules_data: dict[str, dict[str, Any]] = {}
    last_ts_by_module: dict[str, int] = {}

    events: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    seen_categories: set[str] = set()

    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()

        if _BOOT_RE.search(raw_line):
            boot_lines.append({"line": line_no, "text": stripped})

        fsm_match = _FSM_PRIMARY_RE.search(raw_line)
        if fsm_match:
            module, from_state, to_state, reason, t_raw = fsm_match.groups()
            tail = raw_line[fsm_match.end() :]
            if reason is None:
                m_alt_r = _FSM_ALT_REASON_RE.search(tail)
                if m_alt_r:
                    reason = m_alt_r.group(1)
            if t_raw is None:
                m_alt_t = _FSM_ALT_TIME_RE.search(tail)
                if m_alt_t:
                    t_raw = m_alt_t.group(1)

            t_ms = int(t_raw) if t_raw is not None else None
            delta_ms: int | None = None
            prev_t = last_ts_by_module.get(module)
            if t_ms is not None:
                if prev_t is not None and t_ms >= prev_t:
                    delta_ms = t_ms - prev_t
                last_ts_by_module[module] = t_ms

            is_fault = "FAULT" in to_state.upper()
            tx = {
                "line": line_no,
                "module": module,
                "from_state": from_state,
                "to_state": to_state,
                "reason": reason,
                "t_ms": t_ms,
                "delta_ms": delta_ms,
                "is_fault": is_fault,
            }
            all_transitions.append(tx)
            global_state_counts[to_state] = global_state_counts.get(to_state, 0) + 1

            mod = modules_data.setdefault(
                module,
                {
                    "transitions": [],
                    "transition_count": 0,
                    "state_counts": {},
                    "dwell_ms_by_state": {},
                    "fault_transitions": [],
                    "last_state": None,
                },
            )
            mod["transitions"].append(tx)
            mod["transition_count"] += 1
            mod["state_counts"][to_state] = mod["state_counts"].get(to_state, 0) + 1
            mod["last_state"] = to_state
            if delta_ms is not None:
                mod["dwell_ms_by_state"][from_state] = (
                    mod["dwell_ms_by_state"].get(from_state, 0) + delta_ms
                )
            if is_fault:
                mod["fault_transitions"].append(tx)
                all_fault_transitions.append(tx)
                seen_categories.add("fault_state")

        for kind, severity, category, pattern in _ISSUE_RULES:
            if pattern.search(raw_line):
                entry = {
                    "line": line_no,
                    "severity": severity,
                    "kind": kind,
                    "category": category,
                    "text": stripped,
                    "context": _context_window(lines, line_no, radius=2),
                }
                events.append(entry)
                seen_categories.add(category)
                if severity == "ERROR":
                    errors.append(entry)
                else:
                    warnings.append(entry)
                break

    if "crash" in seen_categories:
        primary_issue = "crash"
    elif "watchdog" in seen_categories:
        primary_issue = "watchdog"
    elif "memory" in seen_categories:
        primary_issue = "memory"
    elif "fault_state" in seen_categories or "error" in seen_categories:
        primary_issue = "fault_state"
    elif "warning" in seen_categories:
        primary_issue = "warning_only"
    else:
        primary_issue = "clean"

    return {
        "line_count": len(lines),
        "boot_count": len(boot_lines),
        "boot_lines": boot_lines,
        "fsm": {
            "transition_count": len(all_transitions),
            "transitions": all_transitions,
            "modules": modules_data,
            "fault_transitions": all_fault_transitions,
            "state_counts": global_state_counts,
        },
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
        "events": events,
        "primary_issue": primary_issue,
        "passed": primary_issue in {"clean", "warning_only"},
    }
