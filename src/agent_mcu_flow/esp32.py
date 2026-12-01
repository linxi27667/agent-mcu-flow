"""ESP32 family pinmap validator and serial crash/watchdog/boot-loop decoder (stdlib only)."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

# Hardware specifications per ESP32 variant (from official Espressif datasheets/TRMs)
ESP32_VARIANT_SPECS: dict[str, dict[str, Any]] = {
    "esp32": {
        "valid_gpios": set(range(0, 20)) | {21, 22, 23, 25, 26, 27} | set(range(32, 40)),
        "flash_gpios": set(range(6, 12)),
        "input_only_gpios": set(range(34, 40)),
        "input_only_no_pull": set(range(34, 40)),
        "adc2_gpios": {0, 2, 4, 12, 13, 14, 15, 25, 26, 27},
        "strapping_gpios": {0, 2, 5, 12, 15},
        "octal_psram_gpios": set(),
        "addr2line_tools": ["xtensa-esp32-elf-addr2line", "xtensa-esp-elf-addr2line"],
    },
    "esp32s2": {
        "valid_gpios": set(range(0, 22)) | set(range(26, 47)),
        "flash_gpios": set(range(26, 33)),
        "input_only_gpios": {46},
        "input_only_no_pull": set(),
        "adc2_gpios": set(range(11, 21)),
        "strapping_gpios": {0, 45, 46},
        "octal_psram_gpios": set(),
        "addr2line_tools": ["xtensa-esp32s2-elf-addr2line", "xtensa-esp-elf-addr2line"],
    },
    "esp32s3": {
        "valid_gpios": set(range(0, 22)) | set(range(26, 49)),
        "flash_gpios": set(range(26, 33)),
        "input_only_gpios": set(),
        "input_only_no_pull": set(),
        "adc2_gpios": set(range(11, 21)),
        "strapping_gpios": {0, 3, 45, 46},
        "octal_psram_gpios": set(range(33, 38)),
        "addr2line_tools": ["xtensa-esp32s3-elf-addr2line", "xtensa-esp-elf-addr2line"],
    },
    "esp32c3": {
        "valid_gpios": set(range(0, 22)),
        "flash_gpios": set(range(12, 18)),
        "input_only_gpios": set(),
        "input_only_no_pull": set(),
        "adc2_gpios": set(),
        "strapping_gpios": {2, 8, 9},
        "octal_psram_gpios": set(),
        "addr2line_tools": ["riscv32-esp-elf-addr2line"],
    },
    "esp32c6": {
        "valid_gpios": set(range(0, 31)),
        "flash_gpios": set(range(24, 31)),
        "input_only_gpios": set(),
        "input_only_no_pull": set(),
        "adc2_gpios": set(),
        "strapping_gpios": {4, 5, 8, 9, 15},
        "octal_psram_gpios": set(),
        "addr2line_tools": ["riscv32-esp-elf-addr2line"],
    },
    "esp32p4": {
        "valid_gpios": set(range(0, 55)),
        "flash_gpios": set(),
        "input_only_gpios": set(),
        "input_only_no_pull": set(),
        "adc2_gpios": set(),
        "strapping_gpios": {34, 35, 36, 37, 38},
        "octal_psram_gpios": set(),
        "addr2line_tools": ["riscv32-esp-elf-addr2line"],
    },
}

_ADC2_WIFI_VARIANTS = {"esp32", "esp32s2", "esp32s3"}
_OUTPUT_DIRECTIONS = {
    "output",
    "out",
    "inout",
    "in_out",
    "input_output",
    "bidir",
    "bidirectional",
    "output_od",
    "open_drain",
    "gpio_output",
    "output_high",
    "output_low",
}
_PULL_UP_VALUES = {"up", "pullup", "pull_up", "gpio_pullup", "both", "up_down", "pull_up_down"}
_PULL_DOWN_VALUES = {"down", "pulldown", "pull_down", "gpio_pulldown", "both", "up_down", "pull_up_down"}
_HIGH_LEVEL_VALUES = {"1", "high", "true", "set", "gpio_pin_set", "on"}


def normalize_esp32_variant(raw: str | None) -> str:
    """Normalize chip variant names such as 'ESP32-S3' or 'esp32_c6' to canonical form."""
    if not raw:
        return ""
    return re.sub(r"[^a-z0-9]", "", raw.strip().lower())


def _parse_gpio_number(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip().upper()
        m = re.match(r"^(?:GPIO|IO)?(-?\d+)$", text)
        if m:
            return int(m.group(1))
    return None


def _is_pull_up(entry: dict[str, Any]) -> bool:
    if entry.get("pull_up") is True or entry.get("pullup") is True:
        return True
    pull = str(entry.get("pull") or entry.get("internal_pull") or "").strip().lower()
    return pull in _PULL_UP_VALUES


def _is_pull_down(entry: dict[str, Any]) -> bool:
    if entry.get("pull_down") is True or entry.get("pulldown") is True:
        return True
    pull = str(entry.get("pull") or entry.get("internal_pull") or "").strip().lower()
    return pull in _PULL_DOWN_VALUES


def _is_output_direction(entry: dict[str, Any]) -> bool:
    direction = str(entry.get("direction") or entry.get("dir") or entry.get("mode") or "").strip().lower()
    return direction in _OUTPUT_DIRECTIONS


def _is_initial_high(entry: dict[str, Any]) -> bool:
    direction = str(entry.get("direction") or entry.get("dir") or "").strip().lower()
    if direction == "output_high":
        return True
    for key in ("init_state", "initial_level", "default_level", "init_level", "level"):
        if key not in entry or entry[key] is None:
            continue
        val = entry[key]
        if isinstance(val, bool):
            return val
        if isinstance(val, int):
            return val != 0
        if str(val).strip().lower() in _HIGH_LEVEL_VALUES:
            return True
    return False


def _has_octal_psram(module: str, pinmap: dict[str, Any]) -> bool:
    if pinmap.get("octal_psram") is True:
        return True
    return bool(re.search(r"(?:R8|R16|OPI|OCTAL)", module, re.IGNORECASE))


def audit_esp32_pinmap(pinmap: dict[str, Any]) -> dict[str, Any]:
    """Audit an ESP32-family pinmap for hardware traps, bus conflicts, and strapping risks."""
    raw_variant = str(pinmap.get("variant") or pinmap.get("chip") or pinmap.get("mcu") or "")
    variant = normalize_esp32_variant(raw_variant)
    module = str(pinmap.get("module") or "")
    wifi_enabled = bool(pinmap.get("wifi_enabled", False))
    pins = list(pinmap.get("pins") or [])

    issues: list[dict[str, Any]] = []

    def add_issue(level: str, code: str, gpio: int | None, label: str, message: str) -> None:
        issues.append(
            {
                "level": level,
                "code": code,
                "gpio": gpio,
                "label": label,
                "message": message,
            }
        )

    spec = ESP32_VARIANT_SPECS.get(variant)
    if spec is None:
        supported = ", ".join(sorted(ESP32_VARIANT_SPECS))
        add_issue(
            "E",
            "PIN_VARIANT",
            None,
            raw_variant,
            f"Unsupported ESP32 variant '{raw_variant}'; expected one of: {supported}",
        )
        return {
            "variant": variant or raw_variant,
            "module": module,
            "wifi_enabled": wifi_enabled,
            "pin_count": len(pins),
            "errors": 1,
            "warnings": 0,
            "passed": False,
            "issues": issues,
        }

    octal_psram = variant == "esp32s3" and _has_octal_psram(module, pinmap)
    seen: dict[int, str] = {}

    for idx, entry in enumerate(pins):
        if not isinstance(entry, dict):
            add_issue("E", "PIN_RANGE", None, f"index:{idx}", f"Pin entry at index {idx} is not an object")
            continue

        raw_gpio = entry.get("gpio") if "gpio" in entry else entry.get("pin")
        gpio = _parse_gpio_number(raw_gpio)
        label = str(
            entry.get("name")
            or entry.get("label")
            or entry.get("signal")
            or entry.get("function")
            or f"pin[{idx}]"
        )

        if gpio is None or gpio not in spec["valid_gpios"]:
            add_issue(
                "E",
                "PIN_RANGE",
                gpio,
                label,
                f"GPIO {raw_gpio!r} ({label}) does not exist on {variant}",
            )
            continue

        if gpio in seen:
            add_issue(
                "E",
                "PIN_DUP",
                gpio,
                label,
                f"Duplicate GPIO{gpio} assignment: '{seen[gpio]}' conflicts with '{label}'",
            )
        else:
            seen[gpio] = label

        if gpio in spec["flash_gpios"]:
            add_issue(
                "E",
                "PIN_FLASH",
                gpio,
                label,
                f"GPIO{gpio} ({label}) is reserved for integrated SPI Flash on {variant}",
            )

        if octal_psram and gpio in spec["octal_psram_gpios"]:
            add_issue(
                "E",
                "PIN_PSRAM",
                gpio,
                label,
                f"GPIO{gpio} ({label}) is reserved for Octal PSRAM on module '{module}' (ESP32-S3 GPIO33-37)",
            )

        pull_up = _is_pull_up(entry)
        pull_down = _is_pull_down(entry)
        is_output = _is_output_direction(entry)
        init_high = _is_initial_high(entry)

        if variant == "esp32" and gpio == 12:
            if pull_up or (is_output and init_high):
                add_issue(
                    "E",
                    "PIN_GPIO12_TRAP",
                    gpio,
                    label,
                    "GPIO12 (MTDI) pulled HIGH or driven HIGH on ESP32 selects 1.8V VDD_SDIO flash voltage and can brick 3.3V flash boot",
                )
            else:
                add_issue(
                    "W",
                    "PIN_GPIO12_TRAP",
                    gpio,
                    label,
                    "GPIO12 (MTDI) controls VDD_SDIO flash voltage on ESP32; ensure external circuitry keeps it LOW at reset or burn flash-voltage eFuse",
                )

        if gpio in spec["input_only_gpios"]:
            if is_output:
                add_issue(
                    "E",
                    "PIN_INPUT_ONLY",
                    gpio,
                    label,
                    f"GPIO{gpio} ({label}) is input-only on {variant} and cannot be configured as output/inout",
                )
            elif gpio in spec["input_only_no_pull"] and (pull_up or pull_down):
                add_issue(
                    "E",
                    "PIN_INPUT_ONLY",
                    gpio,
                    label,
                    f"GPIO{gpio} ({label}) is input-only on {variant} and has no internal pull-up/pull-down resistors",
                )
            elif variant == "esp32s2" and gpio == 46 and pull_up:
                add_issue(
                    "E",
                    "PIN_INPUT_ONLY",
                    gpio,
                    label,
                    f"GPIO{gpio} ({label}) on esp32s2 is input-only with no internal pull-up resistor",
                )

        bus = str(entry.get("protocol_bus") or entry.get("bus") or "").strip().lower()
        if wifi_enabled and variant in _ADC2_WIFI_VARIANTS and gpio in spec["adc2_gpios"] and bus in {"adc", "adc2"}:
            add_issue(
                "E",
                "PIN_ADC2_WIFI",
                gpio,
                label,
                f"GPIO{gpio} ({label}) uses ADC2 while Wi-Fi is enabled on {variant}; move analog channel to ADC1",
            )

        if gpio in spec["strapping_gpios"]:
            add_issue(
                "W",
                "PIN_STRAPPING",
                gpio,
                label,
                f"GPIO{gpio} ({label}) is a boot strapping pin on {variant}; verify reset-time level does not alter boot mode",
            )

    errors = sum(1 for item in issues if item["level"] == "E")
    warnings = sum(1 for item in issues if item["level"] == "W")
    return {
        "variant": variant,
        "module": module,
        "wifi_enabled": wifi_enabled,
        "pin_count": len(pins),
        "errors": errors,
        "warnings": warnings,
        "passed": errors == 0,
        "issues": issues,
    }


def _find_esp_addr2line(chip: str, explicit: str | None = None) -> str | None:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p.resolve())
        return shutil.which(explicit)
    norm = normalize_esp32_variant(chip)
    candidates: list[str] = []
    spec = ESP32_VARIANT_SPECS.get(norm)
    if spec:
        candidates.extend(spec["addr2line_tools"])
    for fallback in (
        "xtensa-esp32s3-elf-addr2line",
        "xtensa-esp32s2-elf-addr2line",
        "xtensa-esp32-elf-addr2line",
        "xtensa-esp-elf-addr2line",
        "riscv32-esp-elf-addr2line",
    ):
        if fallback not in candidates:
            candidates.append(fallback)
    for name in candidates:
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def _resolve_esp_symbols(
    elf_path: str | None,
    addresses: list[str],
    chip: str,
    addr2line_exe: str | None = None,
) -> dict[str, str]:
    if not elf_path or not addresses:
        return {}
    elf = Path(elf_path)
    if not elf.is_file():
        return {}
    tool = _find_esp_addr2line(chip, explicit=addr2line_exe)
    if not tool:
        return {}

    unique_addrs: list[str] = []
    seen: set[str] = set()
    for addr in addresses:
        norm = addr.lower()
        if norm not in seen:
            seen.add(norm)
            unique_addrs.append(addr)

    try:
        proc = subprocess.run(
            [tool, "-f", "-C", "-e", str(elf.resolve()), *unique_addrs],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}

    raw_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    resolved: dict[str, str] = {}
    if len(raw_lines) >= 2 * len(unique_addrs):
        for idx, addr in enumerate(unique_addrs):
            func = raw_lines[2 * idx]
            loc = raw_lines[2 * idx + 1]
            resolved[addr] = f"{func} @ {loc}"
    elif len(raw_lines) == len(unique_addrs):
        for addr, line in zip(unique_addrs, raw_lines, strict=False):
            resolved[addr] = line
    return resolved


def _extract_watchdog_tasks(log_text: str) -> tuple[bool, list[dict[str, str]]]:
    lines = log_text.splitlines()
    triggered = False
    tasks: list[dict[str, str]] = []
    collecting = False

    for line in lines:
        if re.search(r"Task watchdog got triggered", line, re.IGNORECASE):
            triggered = True
            collecting = True
            continue
        if not collecting:
            continue
        if re.search(r"Tasks currently running|Aborted|Backtrace:|Guru Meditation", line, re.IGNORECASE):
            collecting = False
            continue
        m_cpu = re.search(r"-\s+([^\s(]+)\s*\(CPU\s*([0-9/]+)\)", line, re.IGNORECASE)
        if m_cpu:
            tasks.append({"task": m_cpu.group(1), "cpu": m_cpu.group(2)})
            continue
        m_nocpu = re.search(r"task_wdt:\s*-\s+([^\s(]+)", line, re.IGNORECASE)
        if m_nocpu:
            tasks.append({"task": m_nocpu.group(1), "cpu": ""})
            continue
        if line.strip() and "task_wdt" not in line.lower() and not line.lstrip().startswith("-"):
            collecting = False
    return triggered, tasks


def decode_esp32_fault(
    log_text: str,
    *,
    elf_path: str | None = None,
    chip: str = "esp32s3",
    addr2line_exe: str | None = None,
) -> dict[str, Any]:
    """Decode ESP32 serial crash logs (Guru Meditation, WDT, heap OOM, brownout, stack canary, boot loops)."""
    norm_chip = normalize_esp32_variant(chip) or chip
    categories: list[str] = []
    recommendations: list[str] = []

    def add_cat(cat: str) -> None:
        if cat not in categories:
            categories.append(cat)

    def add_rec(rec: str) -> None:
        if rec not in recommendations:
            recommendations.append(rec)

    # 1. Guru Meditation Error & register/backtrace dump
    guru_info: dict[str, Any] | None = None
    backtrace_pcs: list[str] = []
    guru_match = re.search(r"Guru Meditation Error:\s*Core\s+(\d+)\s+panic'ed\s*\(([^)]+)\)", log_text)
    if guru_match:
        add_cat("guru_meditation")
        core = int(guru_match.group(1))
        exception = guru_match.group(2).strip()
        tail = log_text[guru_match.start() :]

        excvaddr_m = re.search(r"\b(?:EXCVADDR|MTVAL)\s*:\s*(0x[0-9a-fA-F]+)", tail)
        pc_m = re.search(r"\b(?:PC|MEPC)\s*:\s*(0x[0-9a-fA-F]+)", tail)
        a0_m = re.search(r"\b(?:A0|RA)\s*:\s*(0x[0-9a-fA-F]+)", tail)
        exccause_m = re.search(r"\b(?:EXCCAUSE|MCAUSE)\s*:\s*(0x[0-9a-fA-F]+)", tail)

        bt_pairs: list[dict[str, str]] = []
        bt_line_m = re.search(r"Backtrace:\s*([^\r\n]+)", tail)
        if bt_line_m:
            for pc_hex, sp_hex in re.findall(r"(0x[0-9a-fA-F]+):(0x[0-9a-fA-F]+)", bt_line_m.group(1)):
                bt_pairs.append({"pc": pc_hex, "sp": sp_hex})
                backtrace_pcs.append(pc_hex)
        else:
            for reg_m in (pc_m, a0_m):
                if reg_m:
                    backtrace_pcs.append(reg_m.group(1))

        excvaddr = excvaddr_m.group(1) if excvaddr_m else None
        pc = pc_m.group(1) if pc_m else None
        a0_ra = a0_m.group(1) if a0_m else None
        guru_info = {
            "core": core,
            "exception": exception,
            "excvaddr": excvaddr,
            "pc": pc,
            "a0_ra": a0_ra,
            "exccause": exccause_m.group(1) if exccause_m else None,
            "backtrace": bt_pairs,
        }

        exc_low = exception.lower()
        if "loadprohibited" in exc_low or "storeprohibited" in exc_low:
            if excvaddr and int(excvaddr, 16) < 0x1000:
                add_rec(
                    f"{exception} at EXCVADDR={excvaddr} indicates a NULL/near-NULL pointer dereference; inspect caller at PC={pc}."
                )
            else:
                add_rec(
                    f"{exception} at EXCVADDR={excvaddr or 'unknown'} indicates an invalid memory access; verify pointer lifetime and buffer bounds."
                )
        elif "instrfetchprohibited" in exc_low:
            add_rec("InstrFetchProhibited: likely NULL/corrupted function pointer or corrupted return address on stack.")
        elif "cache disabled" in exc_low:
            add_rec("ISR accessed Flash while SPI Flash cache was disabled; mark ISR and callees with IRAM_ATTR and keep accessed data in DRAM.")
        elif "dividebyzero" in exc_low:
            add_rec("IntegerDivideByZero: add explicit zero-divisor guards before integer division or modulo.")
        else:
            add_rec(f"Core {core} panic'ed ({exception}); resolve PC/Backtrace against firmware ELF to locate the faulting frame.")

    # Even if no Guru line matched, still capture standalone Backtrace lines if present
    if not backtrace_pcs:
        bt_standalone = re.search(r"Backtrace:\s*([^\r\n]+)", log_text)
        if bt_standalone:
            backtrace_pcs = [pc_hex for pc_hex, _ in re.findall(r"(0x[0-9a-fA-F]+):(0x[0-9a-fA-F]+)", bt_standalone.group(1))]

    # 2. Task Watchdog
    wdt_triggered, watchdog_tasks = _extract_watchdog_tasks(log_text)
    if wdt_triggered:
        add_cat("task_watchdog")
        names = ", ".join(t["task"] for t in watchdog_tasks) if watchdog_tasks else "unknown task"
        add_rec(
            f"Task watchdog triggered ({names}): avoid tight busy-wait loops, yield with vTaskDelay(), or call esp_task_wdt_reset() inside long operations."
        )

    # 3. Heap / OOM failures
    if re.search(
        r"heap_caps_(?:malloc|calloc|realloc)\s+failed|CORRUPT\s+HEAP|Out\s+of\s+memory",
        log_text,
        re.IGNORECASE,
    ):
        add_cat("heap_failure")
        add_rec(
            "Heap allocation failure detected: audit large allocations with heap_caps_get_largest_free_block(), avoid runtime fragmentation, or move buffers to static/PSRAM."
        )

    # 4. Brownout detector
    if re.search(r"Brownout detector was triggered", log_text, re.IGNORECASE):
        add_cat("brownout")
        add_rec(
            "Brownout detector triggered: check 3.3V power rail drop during Wi-Fi/BLE TX peaks, add bulk decoupling capacitance (>=100uF), and verify USB cable/regulator current limit."
        )

    # 5. Stack canary watchpoint
    stack_canary_tasks = [
        m.group(1).strip() if m.group(1) else "unknown"
        for m in re.finditer(r"Stack canary watchpoint triggered(?:\s*\(([^)]+)\))?", log_text, re.IGNORECASE)
    ]
    if stack_canary_tasks:
        add_cat("stack_overflow")
        add_rec(
            f"Stack overflow in task(s) {', '.join(stack_canary_tasks)}: increase task stack size in xTaskCreate() / CONFIG_ESP_MAIN_TASK_STACK_SIZE and avoid large stack-allocated arrays."
        )

    # 6. Boot loops (invalid header or repeated rst:0x)
    invalid_headers = re.findall(r"invalid header:\s*(0x[0-9a-fA-F]+)", log_text, re.IGNORECASE)
    rst_matches = re.findall(r"\brst:(0x[0-9a-fA-F]+)(?:\s*\(([^)]+)\))?", log_text)
    boot_loop_details: dict[str, Any] | None = None
    if invalid_headers or len(rst_matches) >= 2:
        add_cat("boot_loop")
        boot_loop_details = {
            "invalid_headers": invalid_headers,
            "reset_count": len(rst_matches),
            "reset_codes": [
                {"code": code, "reason": reason} for code, reason in rst_matches
            ],
        }
        if invalid_headers:
            add_rec(
                f"Boot loop with invalid flash header ({', '.join(invalid_headers[:3])}): verify flash mode (DIO/QIO), flash size, bootloader offset, and strapping pin states."
            )
        else:
            add_rec(
                f"Repeated resets detected ({len(rst_matches)}x rst:0x...): inspect the first reset reason, power stability, and early boot panic/WDT before the loop."
            )

    # 7. Optional addr2line resolution
    addrs_to_resolve: list[str] = []
    if guru_info:
        if guru_info.get("pc"):
            addrs_to_resolve.append(guru_info["pc"])
        if guru_info.get("a0_ra"):
            addrs_to_resolve.append(guru_info["a0_ra"])
    addrs_to_resolve.extend(backtrace_pcs)

    resolved_symbols = _resolve_esp_symbols(
        elf_path,
        addrs_to_resolve,
        norm_chip,
        addr2line_exe=addr2line_exe,
    )

    return {
        "chip": norm_chip,
        "has_fault": bool(categories),
        "categories": categories,
        "guru_meditation": guru_info,
        "backtrace_pcs": backtrace_pcs,
        "watchdog_tasks": watchdog_tasks,
        "stack_canary_tasks": stack_canary_tasks,
        "boot_loop_details": boot_loop_details,
        "resolved_symbols": resolved_symbols,
        "recommendations": recommendations,
    }
