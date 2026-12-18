"""SEGGER RTT raw text & Pyqt_Rtt_Viewer v2.0 JSONL log analyzer (stdlib only)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_CHANNEL_PREFIX_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*\[(?:CH|ch|Channel|channel)\s*(\d+)\]\s*"),
    re.compile(r"^\s*(?:CH|ch)(\d+)\s*[:|>]\s*"),
    re.compile(r"^\s*RTT\[(\d+)\]\s*[:|>]?\s*"),
    re.compile(r"^\s*Terminal\s*(\d+)\s*>\s*", re.IGNORECASE),
)

_LEVEL_MAP: dict[str, str] = {
    "E": "E",
    "ERR": "E",
    "ERROR": "E",
    "FATAL": "E",
    "CRIT": "E",
    "CRITICAL": "E",
    "W": "W",
    "WRN": "W",
    "WARN": "W",
    "WARNING": "W",
    "I": "I",
    "INF": "I",
    "INFO": "I",
    "D": "D",
    "DBG": "D",
    "DEBUG": "D",
    "V": "D",
    "TRACE": "D",
    "VERBOSE": "D",
}

_IDF_LVL_RE = re.compile(r"^\s*([EWIDV])\s*\(\d+\)\s*")
_SLASH_LVL_RE = re.compile(r"^\s*(?:\[)?([EWIDV])/[A-Za-z0-9_.-]+(?:\])?[:\s]")
_BRACKET_LVL_RE = re.compile(
    r"^\s*(?:\[[\d:.+\-\s]+\]\s*)?\[(ERROR|ERR|E|WARN|WARNING|WRN|W|INFO|INF|I|DEBUG|DBG|D)\](?:/[^\]]*)?",
    re.IGNORECASE,
)
_ZEPHYR_LVL_RE = re.compile(r"<(err|wrn|inf|dbg)>", re.IGNORECASE)
_COLON_LVL_RE = re.compile(r"^\s*(ERROR|ERR|FATAL|CRITICAL|WARN|WARNING|INFO|DEBUG)\s*:", re.IGNORECASE)
_FALLBACK_LVL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("E", re.compile(r"\[(?:ERROR|ERR|FATAL)\]|\b(?:ERROR|FATAL)\b", re.IGNORECASE)),
    ("W", re.compile(r"\[(?:WARN|WARNING)\]|\bWARN(?:ING)?\b", re.IGNORECASE)),
    ("I", re.compile(r"\[INFO\]", re.IGNORECASE)),
    ("D", re.compile(r"\[DEBUG\]", re.IGNORECASE)),
)

_PANIC_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HardFault", re.compile(r"\bHardFault(?:_Handler)?\b|\bHARD\s*FAULT\b")),
    ("BusFault", re.compile(r"\bBusFault(?:_Handler)?\b|\bBUS\s*FAULT\b")),
    ("MemManage", re.compile(r"\bMemManage(?:_Handler)?\b|\bMEMMANAGE\b")),
    ("UsageFault", re.compile(r"\bUsageFault(?:_Handler)?\b|\bUSAGE\s*FAULT\b")),
    ("assert_failed", re.compile(r"\bassert_failed\b|\bconfigASSERT\b|assert(?:ion)?\s+failed", re.IGNORECASE)),
    ("Guru Meditation", re.compile(r"Guru\s+Meditation(?:\s+Error)?", re.IGNORECASE)),
    ("Backtrace", re.compile(r"\bBacktrace\s*:")),
    ("StackOverflow", re.compile(r"\bvApplicationStackOverflowHook\b|Stack canary watchpoint triggered|Stack overflow", re.IGNORECASE)),
    ("MallocFailed", re.compile(r"\bvApplicationMallocFailedHook\b")),
)

_BOOT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[BOOT\]"),
    re.compile(r"\brst:0x[0-9a-fA-F]+\b"),
    re.compile(r"\b(?:System|Firmware|App(?:lication)?)\s+(?:Boot(?:ing)?|Started)\b", re.IGNORECASE),
    re.compile(r"===\s*BOOT\b", re.IGNORECASE),
    re.compile(r"\bReset\s+(?:cause|reason)\s*:", re.IGNORECASE),
)

_WDT_EXPLICIT_RE = re.compile(
    r"(?:\b(?:IWDG|WWDG|IWDT|WWDT)\b.*\b(?:reset|rst|timeout|triggered|fault|expired|flag|loop|reboot)\b|"
    r"\b(?:reset|rst|cause|reason|reboot|loop|flag)\b.*\b(?:IWDG|WWDG|IWDT|WWDT)\b|"
    r"\b(?:IWDG|WWDG)_(?:RST|RESET|FLAG)\b|"
    r"Task watchdog(?:\s+got\s+triggered)?|\b(?:RTCWDT|TG\dWDT|WDT_RST)\b|\bwatchdog\s+reset\b)",
    re.IGNORECASE,
)
_WDT_TOKEN_RE = re.compile(r"\b(?:IWDG|WWDG)\b")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _normalize_channel(raw_ch: Any) -> str:
    if raw_ch is None:
        return "0"
    if isinstance(raw_ch, int) and not isinstance(raw_ch, bool):
        return str(raw_ch)
    s = str(raw_ch).strip()
    if not s:
        return "0"
    m = re.match(r"^(?:ch|channel)\s*(\d+)$", s, re.IGNORECASE)
    if m:
        return str(int(m.group(1)))
    return s


def _normalize_level(raw_lvl: Any) -> str | None:
    if raw_lvl is None:
        return None
    s = str(raw_lvl).strip().upper()
    return _LEVEL_MAP.get(s)


def _detect_level_from_text(text: str) -> str | None:
    for rx in (_IDF_LVL_RE, _SLASH_LVL_RE, _BRACKET_LVL_RE, _ZEPHYR_LVL_RE, _COLON_LVL_RE):
        m = rx.search(text)
        if m:
            lvl = _normalize_level(m.group(1))
            if lvl is not None:
                return lvl
    for lvl, rx in _FALLBACK_LVL_PATTERNS:
        if rx.search(text):
            return lvl
    return None


def _extract_raw_channel(line: str) -> tuple[str, str]:
    for rx in _CHANNEL_PREFIX_RES:
        m = rx.match(line)
        if m:
            return str(int(m.group(1))), line[m.end() :]
    return "0", line


def _parse_jsonl_record(obj: dict[str, Any]) -> dict[str, Any]:
    channel = _normalize_channel(
        obj.get("channel")
        if "channel" in obj
        else obj.get("ch", obj.get("rtt_channel", obj.get("channel_id", 0)))
    )
    raw_msg = (
        obj.get("message")
        or obj.get("msg")
        or obj.get("text")
        or obj.get("line")
        or obj.get("payload")
        or obj.get("content")
        or obj.get("raw")
        or ""
    )
    text = _strip_ansi(str(raw_msg)).rstrip("\r\n")
    tag = str(obj.get("tag") or obj.get("module") or "").strip()
    search_text = f"[{tag}] {text}".strip() if tag and tag not in text else text

    lvl = _normalize_level(
        obj.get("level")
        or obj.get("lvl")
        or obj.get("severity")
        or obj.get("log_level")
    )
    if lvl is None:
        lvl = _detect_level_from_text(search_text)

    byte_cnt = obj.get("bytes")
    if not isinstance(byte_cnt, int):
        byte_cnt = obj.get("len") if isinstance(obj.get("len"), int) else len(text.encode("utf-8"))

    return {
        "channel": channel,
        "level": lvl,
        "text": text,
        "search_text": search_text,
        "bytes": max(0, int(byte_cnt)),
    }


def _parse_raw_record(raw_line: str) -> dict[str, Any]:
    cleaned = _strip_ansi(raw_line).rstrip("\r\n")
    channel, body = _extract_raw_channel(cleaned)
    lvl = _detect_level_from_text(body)
    return {
        "channel": channel,
        "level": lvl,
        "text": body,
        "search_text": body,
        "bytes": len(cleaned.encode("utf-8")),
    }


def _detect_format(lines: list[str], fmt: str) -> str:
    if fmt in {"raw", "jsonl"}:
        return fmt
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    if not non_empty:
        return "raw"
    json_hits = 0
    for sample in non_empty[:20]:
        if sample.startswith("{"):
            try:
                parsed = json.loads(sample)
                if isinstance(parsed, dict):
                    json_hits += 1
            except json.JSONDecodeError:
                pass
    return "jsonl" if json_hits > 0 and json_hits >= (len(non_empty[:20]) + 1) // 2 else "raw"


def _channel_sort_key(ch: str) -> tuple[int, int, str]:
    if ch.isdigit():
        return (0, int(ch), ch)
    return (1, 0, ch)


def audit_rtt_log(source: str | Path, *, fmt: str = "auto") -> dict[str, Any]:
    """Analyze raw RTT text or Pyqt_Rtt_Viewer v2.0 JSONL logs for panics, boot loops, and channel stats."""
    if isinstance(source, Path):
        if not source.is_file():
            raise FileNotFoundError(f"RTT log file not found: {source}")
        log_text = source.read_text(encoding="utf-8-sig", errors="replace")
    else:
        log_text = source

    raw_lines = log_text.splitlines()
    detected_format = _detect_format(raw_lines, fmt)

    records: list[tuple[int, dict[str, Any]]] = []
    for idx, raw_line in enumerate(raw_lines, start=1):
        if not raw_line.strip():
            continue
        if detected_format == "jsonl":
            try:
                obj = json.loads(raw_line)
                if isinstance(obj, dict):
                    records.append((idx, _parse_jsonl_record(obj)))
                    continue
            except json.JSONDecodeError:
                pass
        records.append((idx, _parse_raw_record(raw_line)))

    level_histogram: dict[str, int] = {"E": 0, "W": 0, "I": 0, "D": 0}
    channel_acc: dict[str, dict[str, Any]] = {}
    panics: list[dict[str, Any]] = []
    boot_lines: list[dict[str, Any]] = []
    raw_wdt_candidates: list[dict[str, Any]] = []

    error_count = 0
    warning_count = 0

    for line_no, rec in records:
        ch = rec["channel"]
        lvl = rec["level"]
        search_text = rec["search_text"]

        ch_entry = channel_acc.setdefault(
            ch,
            {
                "lines": 0,
                "bytes": 0,
                "error_count": 0,
                "warning_count": 0,
                "levels": {"E": 0, "W": 0, "I": 0, "D": 0},
                "panics": 0,
            },
        )
        ch_entry["lines"] += 1
        ch_entry["bytes"] += rec["bytes"]

        if lvl in level_histogram:
            level_histogram[lvl] += 1
            ch_entry["levels"][lvl] += 1

        line_has_panic = False
        for kind, rx in _PANIC_RULES:
            if rx.search(search_text):
                line_has_panic = True
                ch_entry["panics"] += 1
                panics.append({
                    "kind": kind,
                    "line": line_no,
                    "channel": ch,
                    "text": rec["text"],
                })

        if lvl == "E" or line_has_panic:
            error_count += 1
            ch_entry["error_count"] += 1
        elif lvl == "W":
            warning_count += 1
            ch_entry["warning_count"] += 1

        if any(rx.search(search_text) for rx in _BOOT_RES):
            boot_lines.append({"line": line_no, "channel": ch, "text": rec["text"]})

        explicit_wdt = bool(_WDT_EXPLICIT_RE.search(search_text))
        token_wdt = bool(_WDT_TOKEN_RE.search(search_text))
        if explicit_wdt or token_wdt:
            raw_wdt_candidates.append({
                "line": line_no,
                "channel": ch,
                "text": rec["text"],
                "level": lvl,
                "explicit": explicit_wdt,
            })

    boot_count = len(boot_lines)
    watchdog_resets = [
        {"line": item["line"], "channel": item["channel"], "text": item["text"]}
        for item in raw_wdt_candidates
        if item["explicit"] or item["level"] in {"E", "W"} or boot_count >= 2
    ]
    boot_loop = boot_count >= 2 or len(watchdog_resets) >= 2

    channel_stats = {
        ch: channel_acc[ch]
        for ch in sorted(channel_acc, key=_channel_sort_key)
    }

    panic_kinds = {p["kind"] for p in panics}
    recommended_actions: list[str] = []
    if panic_kinds & {"HardFault", "BusFault", "MemManage", "UsageFault"}:
        recommended_actions.append(
            "Cortex-M hardware fault detected: run `agent-mcu fault-decode --backend jlink --device <MCU> --elf <fw.elf>` to inspect stacked PC/LR/CFSR/BFAR/MMFAR."
        )
    if panic_kinds & {"Guru Meditation", "Backtrace"}:
        recommended_actions.append(
            "ESP32 panic/backtrace detected: run `agent-mcu esp-fault-decode <log> --elf <fw.elf>` to symbolize backtrace PCs and inspect EXCVADDR."
        )
    if "assert_failed" in panic_kinds:
        recommended_actions.append(
            "Firmware assertion triggered (`assert_failed`/`configASSERT`): inspect asserted file/line, null handles, and FreeRTOS ISR API usage via `agent-mcu rtos-audit`."
        )
    if panic_kinds & {"StackOverflow", "MallocFailed"}:
        recommended_actions.append(
            "RTOS stack overflow or heap allocation failure hook triggered: increase task stack depth / configTOTAL_HEAP_SIZE and run `agent-mcu rtos-audit --strict`."
        )
    if watchdog_resets:
        recommended_actions.append(
            "Watchdog reset/loop (`IWDG`/`WWDG`/`task_wdt`) detected: inspect blocking loops, ISR starvation, and reset cause registers (`RCC_CSR`)."
        )
    elif boot_loop:
        recommended_actions.append(
            f"Repeated boot banners detected ({boot_count}x): check brownout/power rail stability, early startup panic, and watchdog timeout."
        )
    if error_count > 0 and not panics and not watchdog_resets:
        recommended_actions.append(
            f"Logged {error_count} error line(s): inspect error entries across RTT channels and verify peripheral timeouts/ACKs."
        )

    passed = (
        len(panics) == 0
        and not boot_loop
        and len(watchdog_resets) == 0
        and error_count == 0
    )

    return {
        "passed": passed,
        "format": detected_format,
        "line_count": len(records),
        "panics": panics,
        "boot_count": boot_count,
        "boot_loop": boot_loop,
        "boot_lines": boot_lines,
        "watchdog_resets": watchdog_resets,
        "error_count": error_count,
        "warning_count": warning_count,
        "level_histogram": level_histogram,
        "channel_stats": channel_stats,
        "recommended_actions": recommended_actions,
    }


def audit_rtt_file(log_path: str | Path, *, fmt: str = "auto") -> dict[str, Any]:
    """Read an RTT log file (raw text or JSONL) and run audit_rtt_log()."""
    return audit_rtt_log(Path(log_path).resolve(), fmt=fmt)
