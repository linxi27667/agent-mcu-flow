"""Zero-dependency native probe-rs CLI backend (aligned with probe-rs 0.32.0 CLI contract)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from agent_mcu_flow.rtt_bridge import audit_rtt_log
from agent_mcu_flow.svd import TargetBackend

SUPPORTED_HW_BACKENDS = ("probe-rs", "jlink", "openocd", "pyocd")
SUPPORTED_PROTOCOLS = ("swd", "jtag", "cjtag")
SUPPORTED_BINARY_FORMATS = ("target", "bin", "hex", "elf", "idf", "uf2")
SUPPORTED_RTT_CHANNEL_MODES = ("no-block-skip", "no-block-trim", "block-if-full")
SUPPORTED_RESET_METHODS = ("pin", "core")

_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_HEX_NUM_RE = re.compile(r"^(?:0[xX][0-9A-Fa-f]+|0[oO][0-7]+|\d+)$")
_VID_PID_SEL_RE = re.compile(r"^[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}(?:-\d+)?(?::[^\s]+)?$")
_SERIAL_SEL_RE = re.compile(r"^[A-Za-z0-9._:/@=,-]+$")

_LIST_ENTRY_RE = re.compile(
    r"^\s*\[(\d+)\]\s*:\s*(.+?)\s*--\s*(.+?)(?:\s+\((inaccessible)\))?\s*$"
)
_USB_TRANSPORT_RE = re.compile(
    r"^([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})(?:-(\d+))?(?::(.*))?$"
)
_PROBE_FACTORY_TAIL_RE = re.compile(r"^(.*?)\s*\(([^()]+)\)\s*$")

_RTT_TS_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})\.(\d{3})\s+(.*)$")
_RTT_NAMED_CH_RE = re.compile(r"^\[([^\]]+?)\s*\]\s+(.*)$")
_RTT_NUM_CH_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*\[(?:CH|ch|Channel|channel)\s*(\d+)\]\s*(.*)$"),
    re.compile(r"^\s*(?:CH|ch)(\d+)\s*[:|>]\s*(.*)$"),
    re.compile(r"^\s*RTT\[(\d+)\]\s*[:|>]?\s*(.*)$"),
    re.compile(r"^\s*Terminal\s*(\d+)\s*>\s*(.*)$", re.IGNORECASE),
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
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
_RTT_LEVEL_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*([EWIDV])\s*\(\d+\)\s*"),
    re.compile(r"^\s*(?:\[)?([EWIDV])/[A-Za-z0-9_.-]+(?:\])?[:\s]"),
    re.compile(r"^\s*\[(ERROR|ERR|E|WARN|WARNING|WRN|W|INFO|INF|I|DEBUG|DBG|D)\](?:/[^\]]*)?", re.I),
    re.compile(r"^\s*(ERROR|WARN|WARNING|INFO|DEBUG|TRACE)\s+(?:[^\s]+:\d+\s+)?", re.I),
    re.compile(r"^\s*(ERROR|ERR|FATAL|CRITICAL|WARN|WARNING|INFO|DEBUG)\s*:", re.I),
    re.compile(r"<(err|wrn|inf|dbg)>", re.I),
)


class SafetyLockError(PermissionError):
    """Raised when a hardware flash/run operation is requested without confirm_output_safe=True."""


class ProbeRsNotFoundError(FileNotFoundError):
    """Raised when the `probe-rs` CLI binary is not installed or not locatable."""

    def __init__(self, message: str | None = None):
        hints = probe_rs_install_hints()
        detail = message or f"probe-rs CLI not found (checked: {', '.join(hints['checked_locations'])})"
        super().__init__(
            f"{detail}. Recommended install: `{hints['recommended_cmd']}` "
            f"(or `{hints['cargo_install']}`). "
            f"Verify with `{hints['verify_cmd']}`. "
            f"Docs: {hints['docs_url']} | Boardless CI: {hints['boardless_fallback']}."
        )
        self.hints = hints


def probe_rs_install_hints() -> dict[str, Any]:
    """Return structured cross-platform installation, diagnostics, and boardless fallback hints for probe-rs."""
    cargo_install = "cargo install probe-rs-tools --locked"
    win_ps = "irm https://github.com/probe-rs/probe-rs/releases/latest/download/probe-rs-tools-installer.ps1 | iex"
    unix_sh = "curl --proto '=https' --tlsv1.2 -LsSf https://github.com/probe-rs/probe-rs/releases/latest/download/probe-rs-tools-installer.sh | sh"
    if os.name == "nt":
        recommended = win_ps
    else:
        recommended = unix_sh
    checked = ["PATH"]
    if os.environ.get("CARGO_HOME"):
        checked.append("$CARGO_HOME/bin")
    checked.append("~/.cargo/bin")
    return {
        "tool": "probe-rs",
        "os": os.name,
        "recommended_cmd": recommended,
        "cargo_install": cargo_install,
        "windows_powershell": win_ps,
        "unix_shell": unix_sh,
        "homebrew": "brew install probe-rs/probe-rs/probe-rs",
        "verify_cmd": "probe-rs --version && probe-rs list",
        "checked_locations": checked,
        "linux_udev_hint": "Linux users need udev rules to access USB debug probes without sudo; see linux_udev_url.",
        "boardless_fallback": "agent-mcu hil-run <mcu_flow.json> --backend virtual",
        "docs_url": "https://probe.rs/docs/getting-started/installation/",
        "linux_udev_url": "https://probe.rs/docs/getting-started/probe-setup/",
        "supported_probes": [
            "DAPLink / CMSIS-DAP",
            "ST-LINK (V2/V2-1/V3)",
            "SEGGER J-Link",
            "FTDI (FT2232H/FT4232H)",
            "ESP32 USB-JTAG",
            "WCH-Link (CH32V)",
            "Black Magic Probe",
        ],
    }


def find_probe_rs(explicit: str | None = None) -> str | None:
    """Locate the `probe-rs` CLI executable across PATH and default Cargo install directories."""
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p.resolve())
        return None
    hit = shutil.which("probe-rs")
    if hit:
        return hit
    exe_names = ("probe-rs.exe", "probe-rs") if os.name == "nt" else ("probe-rs",)
    cargo_home = os.environ.get("CARGO_HOME")
    search_dirs: list[Path] = []
    if cargo_home:
        search_dirs.append(Path(cargo_home) / "bin")
    search_dirs.append(Path.home() / ".cargo" / "bin")
    for folder in search_dirs:
        for name in exe_names:
            cand = folder / name
            if cand.is_file():
                return str(cand.resolve())
    return None


def _require_probe_rs(explicit: str | None = None) -> str:
    exe = find_probe_rs(explicit)
    if not exe:
        raise ProbeRsNotFoundError()
    return exe


def validate_chip_name(chip: str) -> str:
    """Validate a probe-rs `--chip` identifier against injection or blank values."""
    cleaned = (chip or "").strip()
    if not cleaned:
        raise ValueError("chip name must not be empty")
    if cleaned.startswith("-") or _CTRL_OR_WS_RE.search(cleaned):
        raise ValueError(f"Invalid chip name: {chip!r}")
    if not re.fullmatch(r"[A-Za-z0-9._+-]+", cleaned):
        raise ValueError(f"Invalid characters in chip name: {chip!r}")
    return cleaned


def validate_probe_selector(selector: str | None) -> str | None:
    """Validate a probe-rs `--probe` selector (`VID:PID`, `VID:PID:Serial`, `VID:PID-IF:Serial`, `dev://...`, or serial)."""
    if selector is None:
        return None
    cleaned = str(selector).strip()
    if not cleaned:
        return None
    if cleaned.startswith("-") or _CTRL_OR_WS_RE.search(cleaned):
        raise ValueError(f"Invalid probe selector: {selector!r}")
    if _VID_PID_SEL_RE.fullmatch(cleaned) or cleaned.startswith(("dev://", "tcp://", "unix://")):
        return cleaned
    if _SERIAL_SEL_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(f"Unsupported probe selector format: {selector!r}")


def validate_protocol(protocol: str | None) -> str | None:
    """Validate and normalize wire protocol (`swd`, `jtag`, `cjtag`)."""
    if protocol is None:
        return None
    cleaned = str(protocol).strip().lower()
    if not cleaned:
        return None
    if cleaned not in SUPPORTED_PROTOCOLS:
        raise ValueError(
            f"Unsupported protocol '{protocol}'; expected one of: {', '.join(SUPPORTED_PROTOCOLS)}"
        )
    return cleaned


def validate_speed_khz(speed_khz: int | None) -> int | None:
    """Validate SWD/JTAG clock frequency in kHz."""
    if speed_khz is None:
        return None
    if isinstance(speed_khz, bool) or not isinstance(speed_khz, int):
        raise ValueError(f"speed_khz must be an integer, got {type(speed_khz).__name__}")
    if speed_khz < 1 or speed_khz > 100000:
        raise ValueError(f"speed_khz out of safe range (1..100000): {speed_khz}")
    return speed_khz


def validate_scan_region(scan_region: str | None) -> str | None:
    """Validate `--scan-region` aligned with probe-rs `cmd/run.rs:parse_scan_region`."""
    if scan_region is None:
        return None
    cleaned = str(scan_region).strip()
    if not cleaned:
        return ""
    if cleaned.lower() == "ram":
        return "ram"
    parts = cleaned.split("..")
    if len(parts) == 1 and _HEX_NUM_RE.fullmatch(parts[0]):
        return parts[0]
    if len(parts) == 2 and all(_HEX_NUM_RE.fullmatch(p) for p in parts):
        start_val, end_val = int(parts[0], 0), int(parts[1], 0)
        if end_val <= start_val:
            raise ValueError(f"scan_region end must exceed start: {scan_region!r}")
        return f"{parts[0]}..{parts[1]}"
    raise ValueError(
        f"Invalid scan_region '{scan_region}'; expected 'ram', an address (e.g. 0x20000000), or 'start..end'"
    )


def validate_binary_format(binary_format: str | None) -> str | None:
    """Validate `--binary-format` aligned with probe-rs `util/cli/format.rs:FormatKind`."""
    if binary_format is None:
        return None
    cleaned = str(binary_format).strip().lower()
    if not cleaned or cleaned == "target":
        return "target" if cleaned == "target" else None
    aliases = {"binary": "bin", "ihex": "hex", "intelhex": "hex", "esp-idf": "idf", "espidf": "idf"}
    norm = aliases.get(cleaned, cleaned)
    if norm not in SUPPORTED_BINARY_FORMATS:
        raise ValueError(
            f"Unsupported binary_format '{binary_format}'; expected one of: {', '.join(SUPPORTED_BINARY_FORMATS)}"
        )
    return norm


def _build_common_probe_args(
    *,
    chip: str | None = None,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    non_interactive: bool = True,
    allow_erase_all: bool = False,
    include_chip: bool = True,
) -> list[str]:
    args: list[str] = []
    if include_chip and chip:
        args += ["--chip", validate_chip_name(chip)]
    sel = validate_probe_selector(probe)
    if sel:
        args += ["--probe", sel]
    proto = validate_protocol(protocol)
    if proto:
        args += ["--protocol", proto]
    spd = validate_speed_khz(speed_khz)
    if spd is not None:
        args += ["--speed", str(spd)]
    if connect_under_reset:
        args.append("--connect-under-reset")
    if non_interactive:
        args.append("--non-interactive")
    if allow_erase_all:
        args.append("--allow-erase-all")
    return args


def _looks_like_unknown_subcommand(text: str) -> bool:
    low = (text or "").lower()
    return any(
        tok in low
        for tok in (
            "unrecognized subcommand",
            "unknown subcommand",
            "invalid subcommand",
            "found argument 'mi' which wasn't expected",
        )
    )


def parse_probe_rs_list(output: str) -> list[dict[str, Any]]:
    """Parse `probe-rs list` output matching DebugProbeInfo Display format."""
    probes: list[dict[str, Any]] = []
    for line in (output or "").splitlines():
        m = _LIST_ENTRY_RE.match(line)
        if not m:
            continue
        idx = int(m.group(1))
        name = m.group(2).strip()
        tail = m.group(3).strip()
        accessible = m.group(4) is None

        interface = ""
        m_fac = _PROBE_FACTORY_TAIL_RE.match(tail)
        if m_fac:
            transport_raw = m_fac.group(1).strip()
            interface = m_fac.group(2).strip()
        else:
            transport_raw = tail

        vid = ""
        pid = ""
        usb_interface: int | None = None
        serial = ""
        selector = transport_raw

        m_usb = _USB_TRANSPORT_RE.match(transport_raw)
        if m_usb:
            vid = m_usb.group(1).upper()
            pid = m_usb.group(2).upper()
            usb_interface = int(m_usb.group(3)) if m_usb.group(3) is not None else None
            serial = (m_usb.group(4) or "").strip()
            # Drop trailing colon when probe has no serial number so selector stays valid for --probe
            if not serial:
                selector = f"{vid.lower()}:{pid.lower()}" + (f"-{usb_interface}" if usb_interface is not None else "")
            else:
                selector = f"{vid.lower()}:{pid.lower()}" + (f"-{usb_interface}" if usb_interface is not None else "") + f":{serial}"

        probes.append(
            {
                "index": idx,
                "name": name,
                "vid": vid,
                "pid": pid,
                "usb_interface": usb_interface,
                "serial": serial,
                "interface": interface,
                "transport": transport_raw,
                "selector": selector,
                "accessible": accessible,
                "raw": line.strip(),
            }
        )
    return probes


def list_probe_rs_probes(probe_rs_exe: str | None = None, *, timeout_s: int = 5) -> list[dict[str, Any]]:
    """Enumerate probes using `probe-rs list`, returning [] gracefully when not installed."""
    exe = find_probe_rs(probe_rs_exe)
    if not exe:
        return []
    try:
        proc = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_probe_rs_list(proc.stdout)


def probe_rs_version(probe_rs_exe: str | None = None, *, timeout_s: int = 5) -> dict[str, Any]:
    """Query probe-rs version via `probe-rs mi meta` (falling back to `--version`)."""
    exe = _require_probe_rs(probe_rs_exe)
    proc = subprocess.run([exe, "mi", "meta"], capture_output=True, text=True, timeout=timeout_s)
    if proc.returncode == 0:
        try:
            data = json.loads(proc.stdout.strip())
            if isinstance(data, dict):
                return {"executable": exe, "source": "mi_meta", **data}
        except json.JSONDecodeError:
            pass
    ver_proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=timeout_s)
    if ver_proc.returncode != 0:
        raise RuntimeError(f"Failed to query probe-rs version: {(ver_proc.stderr or ver_proc.stdout).strip()}")
    raw = (ver_proc.stdout or ver_proc.stderr).strip()
    m = re.search(r"(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?)", raw)
    return {
        "executable": exe,
        "source": "version_flag",
        "version": m.group(1) if m else raw,
        "raw": raw,
    }


def parse_chip_info_text(output: str) -> dict[str, Any]:
    """Parse human-readable `probe-rs chip info` / `probe-rs info` output into structured JSON."""
    lines = [ln.rstrip() for ln in (output or "").splitlines() if ln.strip()]
    chip = ""
    cores: list[dict[str, str]] = []
    memory_map: list[dict[str, Any]] = []
    current_nvm: dict[str, Any] | None = None

    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("For more detailed information"):
            continue
        if stripped.startswith("Detected chip:"):
            chip = stripped.split(":", 1)[1].strip()
            continue
        if not chip and not stripped.startswith(("Cores (", "NVM:", "RAM:", "Generic:", "-")):
            chip = stripped
            continue
        m_core = re.match(r"^\s*-\s*([^\s(]+)\s*\(([^)]+)\)", raw)
        if m_core and current_nvm is None:
            cores.append({"name": m_core.group(1), "core_type": m_core.group(2).lower()})
            continue
        m_mem = re.match(r"^(RAM|NVM|Generic):\s*0x([0-9A-Fa-f]+)\.\.0x([0-9A-Fa-f]+)(?:\s*\(([^)]+)\))?", stripped)
        if m_mem:
            kind = m_mem.group(1).lower()
            entry: dict[str, Any] = {
                "kind": kind,
                "start": int(m_mem.group(2), 16),
                "end": int(m_mem.group(3), 16),
                "size_text": m_mem.group(4) or "",
            }
            if kind == "nvm":
                entry["flash_algorithms"] = []
                current_nvm = entry
            else:
                current_nvm = None
            memory_map.append(entry)
            continue
        if current_nvm is not None:
            m_algo = re.match(r"^\s{8}-\s*(.+?)(\s+\(default\))?$", raw)
            if m_algo:
                current_nvm["flash_algorithms"].append(
                    {"name": m_algo.group(1).strip(), "default": bool(m_algo.group(2))}
                )

    return {"chip": chip, "cores": cores, "memory_map": memory_map}


def parse_info_verbose_text(output: str) -> dict[str, Any]:
    """Extract IDCODE, DP version, RISC-V DM, and WCH chip identifiers from `probe-rs info --verbose`."""
    idcodes = [
        m.group(1).lower()
        for m in re.finditer(r"\bIDCODE[:\s]+(?:0x)?([0-9A-Fa-f]{8,10})\b", output or "", re.I)
    ]
    debug_ports = re.findall(r"Debug Port:\s*([^\r\n]+)", output or "")
    riscv_dms = re.findall(r"RISC-V Debug Module\s*\(([^)]+)\)", output or "")
    wch_match = re.search(r"Family:\s*(0x[0-9A-Fa-f]+)\s*\(([^)]+)\).*?Chip ID:\s*(0x[0-9A-Fa-f]+)", output or "", re.S)
    wch_chip = (
        {"family": wch_match.group(1), "family_name": wch_match.group(2), "chip_id": wch_match.group(3)}
        if wch_match
        else None
    )
    return {
        "idcodes": idcodes,
        "debug_ports": debug_ports,
        "riscv_debug_modules": riscv_dms,
        "wch_chip": wch_chip,
    }


def probe_rs_chip_info(
    chip: str,
    *,
    probe_rs_exe: str | None = None,
    timeout_s: int = 15,
) -> dict[str, Any]:
    """Query chip cores, memory map, and flash algorithms from the probe-rs built-in registry (no probe required)."""
    exe = _require_probe_rs(probe_rs_exe)
    safe_chip = validate_chip_name(chip)
    mi_proc = subprocess.run([exe, "mi", "chip-info", safe_chip], capture_output=True, text=True, timeout=timeout_s)
    if mi_proc.returncode == 0:
        data = json.loads(mi_proc.stdout.strip())
        if isinstance(data, dict):
            return {"source": "mi_chip_info", **data}
    if not _looks_like_unknown_subcommand(f"{mi_proc.stdout}\n{mi_proc.stderr}"):
        raise RuntimeError(
            f"probe-rs chip-info failed for '{safe_chip}': {(mi_proc.stderr or mi_proc.stdout).strip()}"
        )
    fb_proc = subprocess.run([exe, "chip", "info", safe_chip], capture_output=True, text=True, timeout=timeout_s)
    if fb_proc.returncode != 0:
        raise RuntimeError(
            f"probe-rs chip info failed for '{safe_chip}': {(fb_proc.stderr or fb_proc.stdout).strip()}"
        )
    parsed = parse_chip_info_text(fb_proc.stdout)
    return {"source": "chip_info_text", **parsed, "raw_output": fb_proc.stdout}


def probe_rs_info(
    *,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    verbose: bool = False,
    include_chip_details: bool = False,
    probe_rs_exe: str | None = None,
    timeout_s: int = 20,
) -> dict[str, Any]:
    """Identify the connected target chip via `probe-rs mi info` (or `probe-rs info [--verbose]`)."""
    exe = _require_probe_rs(probe_rs_exe)
    common = _build_common_probe_args(
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        non_interactive=True,
        include_chip=False,
    )

    if verbose:
        cmd = [exe, "info", *common, "--verbose"]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        if proc.returncode != 0:
            raise RuntimeError(f"probe-rs info --verbose failed: {combined.strip()}")
        details = parse_info_verbose_text(proc.stdout)
        return {
            "source": "info_verbose",
            "command": cmd,
            **details,
            "raw_output": proc.stdout,
        }

    mi_cmd = [exe, "mi", "info", *common]
    mi_proc = subprocess.run(mi_cmd, capture_output=True, text=True, timeout=timeout_s)
    result: dict[str, Any]
    if mi_proc.returncode == 0:
        payload = json.loads(mi_proc.stdout.strip())
        if not isinstance(payload, dict) or not payload.get("chip"):
            raise RuntimeError(f"Unexpected `probe-rs mi info` JSON payload: {mi_proc.stdout.strip()}")
        result = {"source": "mi_info", "command": mi_cmd, "chip": str(payload["chip"])}
    elif _looks_like_unknown_subcommand(f"{mi_proc.stdout}\n{mi_proc.stderr}"):
        fb_cmd = [exe, "info", *common]
        fb_proc = subprocess.run(fb_cmd, capture_output=True, text=True, timeout=timeout_s)
        if fb_proc.returncode != 0:
            raise RuntimeError(
                f"probe-rs info failed: {(fb_proc.stderr or fb_proc.stdout).strip()}"
            )
        parsed = parse_chip_info_text(fb_proc.stdout)
        result = {"source": "info_text", "command": fb_cmd, **parsed, "raw_output": fb_proc.stdout}
    else:
        raise RuntimeError(
            f"probe-rs mi info failed: {(mi_proc.stderr or mi_proc.stdout).strip()}"
        )

    if include_chip_details and result.get("chip") and "memory_map" not in result:
        result["chip_info"] = probe_rs_chip_info(result["chip"], probe_rs_exe=exe, timeout_s=timeout_s)
    return result


def plan_probe_rs_download(
    image_path: str | Path,
    chip: str,
    *,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    verify: bool = True,
    preverify: bool = False,
    chip_erase: bool = False,
    restore_unwritten: bool = False,
    disable_progressbars: bool = True,
    binary_format: str | None = None,
    base_address: str | int | None = None,
    start: bool = False,
    allow_erase_all: bool = False,
    probe_rs_exe: str | None = None,
) -> list[str]:
    """Build a validated `probe-rs download` CLI argv aligned with `cmd/download.rs`."""
    img = Path(image_path).resolve()
    fmt = validate_binary_format(binary_format)
    effective_bin = fmt == "bin" or (fmt is None and img.suffix.lower() == ".bin")
    if effective_bin and base_address is None:
        raise ValueError("Flashing a raw .bin image with probe-rs requires base_address (e.g. 0x08000000)")

    exe = probe_rs_exe or find_probe_rs() or "probe-rs"
    cmd = [exe, "download"]
    cmd += _build_common_probe_args(
        chip=chip,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        non_interactive=True,
        allow_erase_all=allow_erase_all,
        include_chip=True,
    )
    if disable_progressbars:
        cmd.append("--disable-progressbars")
    if preverify:
        cmd.append("--preverify")
    if verify:
        cmd.append("--verify")
    if chip_erase:
        cmd.append("--chip-erase")
    if restore_unwritten:
        cmd.append("--restore-unwritten")
    if fmt and fmt != "target":
        cmd += ["--binary-format", fmt]
    if base_address is not None:
        addr_int = base_address if isinstance(base_address, int) else int(str(base_address).strip(), 0)
        if addr_int < 0:
            raise ValueError(f"base_address must be non-negative: {base_address!r}")
        cmd += ["--base-address", f"0x{addr_int:08X}"]
    if start:
        cmd.append("--start")
    cmd.append(str(img))
    return cmd


def probe_rs_download(
    image_path: str | Path,
    chip: str,
    *,
    confirm_output_safe: bool = False,
    dry_run: bool = False,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    verify: bool = True,
    preverify: bool = False,
    chip_erase: bool = False,
    restore_unwritten: bool = False,
    disable_progressbars: bool = True,
    binary_format: str | None = None,
    base_address: str | int | None = None,
    start: bool = False,
    allow_erase_all: bool = False,
    probe_rs_exe: str | None = None,
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Flash firmware via `probe-rs download` with safety lock enforcement and dry-run planning."""
    img = Path(image_path).resolve()
    cmd = plan_probe_rs_download(
        img,
        chip,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        verify=verify,
        preverify=preverify,
        chip_erase=chip_erase,
        restore_unwritten=restore_unwritten,
        disable_progressbars=disable_progressbars,
        binary_format=binary_format,
        base_address=base_address,
        start=start,
        allow_erase_all=allow_erase_all,
        probe_rs_exe=probe_rs_exe,
    )
    if dry_run:
        return {
            "passed": True,
            "dry_run": True,
            "executed": False,
            "chip": validate_chip_name(chip),
            "image": str(img),
            "command": cmd,
            "probe_rs_available": find_probe_rs(probe_rs_exe) is not None,
        }
    if not confirm_output_safe:
        raise SafetyLockError(
            "Safety lock engaged: probe-rs flashing requires confirm_output_safe=True "
            "after confirming motors, relays, and power outputs are safe (or pass dry_run=True)."
        )
    if not img.is_file():
        raise FileNotFoundError(f"Firmware image not found: {img}")
    exe = _require_probe_rs(probe_rs_exe)
    cmd[0] = exe
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    return {
        "passed": proc.returncode == 0,
        "dry_run": False,
        "executed": True,
        "returncode": proc.returncode,
        "chip": validate_chip_name(chip),
        "image": str(img),
        "command": cmd,
        "output": combined,
    }


def plan_probe_rs_reset(
    *,
    chip: str | None = None,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    method: str | None = None,
    core: int = 0,
    probe_rs_exe: str | None = None,
) -> list[str]:
    """Build a validated `probe-rs reset` CLI argv aligned with `cmd/reset.rs`."""
    if method is not None:
        m_low = method.strip().lower()
        if m_low not in SUPPORTED_RESET_METHODS:
            raise ValueError(
                f"Unsupported reset method '{method}'; expected one of: {', '.join(SUPPORTED_RESET_METHODS)}"
            )
    else:
        m_low = None
    if isinstance(core, bool) or not isinstance(core, int) or core < 0:
        raise ValueError(f"core must be a non-negative integer: {core!r}")
    exe = probe_rs_exe or find_probe_rs() or "probe-rs"
    cmd = [exe, "reset", "--core", str(core)]
    if m_low:
        cmd += ["--method", m_low]
    cmd += _build_common_probe_args(
        chip=chip,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        non_interactive=True,
        include_chip=bool(chip),
    )
    return cmd


def probe_rs_reset(
    *,
    chip: str | None = None,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    method: str | None = None,
    core: int = 0,
    dry_run: bool = False,
    probe_rs_exe: str | None = None,
    timeout_s: int = 20,
) -> dict[str, Any]:
    """Reset the target via `probe-rs reset` (or return the planned command when dry_run=True)."""
    cmd = plan_probe_rs_reset(
        chip=chip,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        method=method,
        core=core,
        probe_rs_exe=probe_rs_exe,
    )
    if dry_run:
        return {
            "passed": True,
            "dry_run": True,
            "executed": False,
            "command": cmd,
            "probe_rs_available": find_probe_rs(probe_rs_exe) is not None,
        }
    exe = _require_probe_rs(probe_rs_exe)
    cmd[0] = exe
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    return {
        "passed": proc.returncode == 0,
        "dry_run": False,
        "executed": True,
        "returncode": proc.returncode,
        "command": cmd,
        "output": combined,
    }


def _merge_word_ranges(addresses: list[int], max_gap_words: int = 4, max_words: int = 64) -> list[tuple[int, int]]:
    """Coalesce sorted 32-bit aligned addresses into contiguous `probe-rs read b32` ranges."""
    unique = sorted(set(addresses))
    if not unique:
        return []
    ranges: list[tuple[int, int]] = []
    start = unique[0]
    prev = unique[0]
    for addr in unique[1:]:
        aligned_pair = ((addr - start) % 4 == 0) and ((addr - prev) > 0)
        gap_words = (addr - prev) // 4
        span_words = ((addr - start) // 4) + 1
        if aligned_pair and gap_words <= max_gap_words and span_words <= max_words:
            prev = addr
        else:
            ranges.append((start, ((prev - start) // 4) + 1))
            start = addr
            prev = addr
    ranges.append((start, ((prev - start) // 4) + 1))
    return ranges


def parse_probe_rs_read_b32(output: str, *, base_address: int | None = None) -> dict[int, int]:
    """Parse `probe-rs read b32` output in either `hex-table` (default) or `simple-hex` format."""
    values: dict[int, int] = {}
    for line in (output or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m_tbl = re.match(r"^(?:0x)?([0-9A-Fa-f]{8})\s*:\s*(.+)$", stripped)
        if m_tbl:
            addr = int(m_tbl.group(1), 16)
            words = re.findall(r"\b([0-9A-Fa-f]{8})\b", m_tbl.group(2))
            for idx, word in enumerate(words):
                values[addr + idx * 4] = int(word, 16)
            continue
    if values:
        return values

    if base_address is not None:
        raw_words = re.findall(r"\b([0-9A-Fa-f]{8})\b", output or "")
        for idx, word in enumerate(raw_words):
            values[base_address + idx * 4] = int(word, 16)
    return values


class ProbeRsBackend(TargetBackend):
    """TargetBackend backed by `probe-rs read b32` (stdlib subprocess wrapper)."""

    def __init__(
        self,
        *,
        device: str,
        probe: str | None = None,
        protocol: str | None = "swd",
        speed_khz: int | None = None,
        connect_under_reset: bool = False,
        core: int = 0,
        probe_rs_exe: str | None = None,
    ):
        self.device = validate_chip_name(device)
        self.probe = validate_probe_selector(probe)
        self.protocol = validate_protocol(protocol)
        self.speed_khz = validate_speed_khz(speed_khz)
        self.connect_under_reset = bool(connect_under_reset)
        self.core = int(core)
        self.probe_rs_exe = _require_probe_rs(probe_rs_exe)

    def _run_read_b32(self, start_addr: int, word_count: int) -> dict[int, int]:
        cmd = [
            self.probe_rs_exe,
            "read",
            "--core",
            str(self.core),
            *_build_common_probe_args(
                chip=self.device,
                probe=self.probe,
                protocol=self.protocol,
                speed_khz=self.speed_khz,
                connect_under_reset=self.connect_under_reset,
                non_interactive=True,
                include_chip=True,
            ),
            "--format",
            "hex-table",
            "b32",
            f"0x{start_addr:08X}",
            str(word_count),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(
                f"probe-rs read failed at 0x{start_addr:08X} ({word_count} word(s)): "
                f"{(proc.stderr or proc.stdout).strip()[-1000:]}"
            )
        return parse_probe_rs_read_b32(proc.stdout, base_address=start_addr)

    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]:
        # `probe-rs read` attaches momentarily, reads memory, and resumes cores automatically.
        _ = halt
        unique_addrs = sorted(set(addresses))
        if not unique_addrs:
            return {}
        for addr in unique_addrs:
            if addr % 4 != 0:
                raise ValueError(f"probe-rs read b32 requires 4-byte aligned address, got 0x{addr:08X}")
        merged: dict[int, int] = {}
        for start_addr, word_count in _merge_word_ranges(unique_addrs):
            merged.update(self._run_read_b32(start_addr, word_count))
        missing = [f"0x{a:08X}" for a in unique_addrs if a not in merged]
        if missing:
            raise RuntimeError(f"probe-rs read missing readback for: {', '.join(missing)}")
        return {a: merged[a] for a in unique_addrs}

    def read_core_regs(self) -> dict[str, int]:
        raise NotImplementedError(
            "probe-rs CLI does not expose a single-shot batch core register dump (`R0..R15/MSP/PSP/LR/PC`). "
            "Use `--backend jlink` or `--backend gdb` (or attach via `probe-rs gdb`) for full Cortex-M fault-decode."
        )


def _ts_to_ms(hh: str, mm: str, ss: str, ms: str) -> int:
    return ((int(hh) * 3600) + (int(mm) * 60) + int(ss)) * 1000 + int(ms)


def _detect_rtt_level(text: str) -> str | None:
    for rx in _RTT_LEVEL_RES:
        m = rx.search(text)
        if m:
            lvl = _LEVEL_MAP.get(m.group(1).upper())
            if lvl is not None:
                return lvl
    return None


def parse_probe_rs_rtt_lines(raw_text: str, *, default_channel: int = 0) -> list[dict[str, Any]]:
    """Convert raw `probe-rs attach`/`run` RTT output into Pyqt_Rtt_Viewer v2.0 JSONL records."""
    records: list[dict[str, Any]] = []
    t0_ms: int | None = None
    last_ts_ms = 0

    for raw_line in (raw_text or "").splitlines():
        cleaned = _ANSI_RE.sub("", raw_line).rstrip("\r\n")
        if not cleaned.strip():
            continue

        channel: int | str = default_channel
        channel_name = str(default_channel)
        body = cleaned.strip()

        # Numeric channel prefixes (`[CH0] ...`, `Terminal 0> ...`, `RTT[1]: ...`, `CH0: ...`)
        matched_num = False
        for rx in _RTT_NUM_CH_RES:
            m_num = rx.match(body)
            if m_num:
                channel = int(m_num.group(1))
                channel_name = f"CH{channel}"
                body = m_num.group(2).strip()
                matched_num = True
                break

        # Named channel prefix generated by probe-rs `Channel::print_channel_name`: `[defmt  ] ...`
        if not matched_num:
            m_named = _RTT_NAMED_CH_RE.match(body)
            if m_named:
                cand_name = m_named.group(1).strip()
                # Do not steal severity tags like [ERROR]/[INFO]/[BOOT]
                if (
                    cand_name.upper() not in _LEVEL_MAP
                    and cand_name.upper() not in {"BOOT", "FSM", "WARN", "ERR", "DBG"}
                    and not re.fullmatch(r"[EWIDV]/[A-Za-z0-9_.-]+", cand_name)
                ):
                    rest = m_named.group(2).strip()
                    if rest:
                        channel_name = cand_name
                        m_ch_digits = re.fullmatch(r"(?:ch|channel|terminal)\s*(\d+)", cand_name, re.I)
                        channel = int(m_ch_digits.group(1)) if m_ch_digits else cand_name
                        body = rest

        # Optional HH:MM:SS.mmm timestamp emitted by probe-rs `TextDecoder`
        ts_str: str | None = None
        m_ts = _RTT_TS_RE.match(body)
        if m_ts:
            hh, mm, ss, ms, body = m_ts.groups()
            ts_str = f"{hh}:{mm}:{ss}.{ms}"
            abs_ms = _ts_to_ms(hh, mm, ss, ms)
            if t0_ms is None:
                t0_ms = abs_ms
            rel_ms = abs_ms - t0_ms
            if rel_ms < 0:
                rel_ms += 24 * 3600 * 1000
            last_ts_ms = rel_ms
            ts_ms = rel_ms
        else:
            ts_ms = last_ts_ms

        level = _detect_rtt_level(body)
        records.append(
            {
                "ts_ms": ts_ms,
                "timestamp": ts_str,
                "channel": channel,
                "channel_name": channel_name,
                "level": level,
                "message": body,
                "bytes": len(body.encode("utf-8")),
                "source": "probe-rs",
            }
        )
    return records


def convert_probe_rs_rtt_to_jsonl(
    raw_text: str,
    *,
    out_jsonl_path: str | Path | None = None,
    default_channel: int = 0,
    run_audit: bool = True,
) -> dict[str, Any]:
    """Convert raw probe-rs RTT text into Pyqt_Rtt_Viewer v2.0 JSONL and optionally audit via rtt-audit."""
    records = parse_probe_rs_rtt_lines(raw_text, default_channel=default_channel)
    jsonl_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + ("\n" if records else "")
    saved_path: str | None = None
    if out_jsonl_path is not None:
        out_p = Path(out_jsonl_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(jsonl_text, encoding="utf-8", newline="\n")
        saved_path = str(out_p)
    result: dict[str, Any] = {
        "record_count": len(records),
        "records": records,
        "jsonl": jsonl_text,
        "jsonl_path": saved_path,
    }
    if run_audit:
        result["audit"] = audit_rtt_log(jsonl_text, fmt="jsonl")
    return result


def plan_probe_rs_rtt_command(
    *,
    mode: str = "attach",
    chip: str | None = None,
    elf_path: str | Path | None = None,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    scan_region: str | None = "ram",
    rtt_up_channels: list[int] | None = None,
    rtt_down_channel: int = 0,
    rtt_channel_mode: str = "no-block-skip",
    target_output_file: str | None = None,
    no_location: bool = True,
    probe_rs_exe: str | None = None,
) -> list[str]:
    """Build a validated `probe-rs attach` or `probe-rs run` RTT capture command."""
    norm_mode = mode.strip().lower()
    if norm_mode not in {"attach", "run"}:
        raise ValueError(f"Unsupported RTT mode '{mode}'; expected 'attach' or 'run'")
    if rtt_channel_mode not in SUPPORTED_RTT_CHANNEL_MODES:
        raise ValueError(
            f"Unsupported rtt_channel_mode '{rtt_channel_mode}'; expected one of: {', '.join(SUPPORTED_RTT_CHANNEL_MODES)}"
        )
    if norm_mode == "run" and not elf_path:
        raise ValueError("probe-rs run mode requires elf_path")
    if norm_mode == "run" and not chip:
        raise ValueError("probe-rs run mode requires chip")

    exe = probe_rs_exe or find_probe_rs() or "probe-rs"
    cmd = [exe, norm_mode]
    cmd += _build_common_probe_args(
        chip=chip,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        non_interactive=True,
        include_chip=bool(chip),
    )
    region = validate_scan_region(scan_region)
    if region:
        cmd += ["--scan-region", region]
    cmd += ["--rtt-channel-mode", rtt_channel_mode]
    for ch in rtt_up_channels or []:
        if isinstance(ch, bool) or not isinstance(ch, int) or ch < 0:
            raise ValueError(f"RTT up channel must be a non-negative integer: {ch!r}")
        cmd += ["--rtt-up-channels", str(ch)]
    if rtt_down_channel != 0:
        cmd += ["--rtt-down-channel", str(int(rtt_down_channel))]
    if no_location:
        cmd.append("--no-location")
    if target_output_file:
        cmd += ["--target-output-file", str(target_output_file)]
    if elf_path:
        cmd.append(str(Path(elf_path).resolve()))
    return cmd


def capture_probe_rs_rtt(
    *,
    mode: str = "attach",
    chip: str | None = None,
    elf_path: str | Path | None = None,
    probe: str | None = None,
    protocol: str | None = None,
    speed_khz: int | None = None,
    connect_under_reset: bool = False,
    scan_region: str | None = "ram",
    rtt_up_channels: list[int] | None = None,
    rtt_down_channel: int = 0,
    rtt_channel_mode: str = "no-block-skip",
    duration_s: float = 5.0,
    out_raw_path: str | Path | None = None,
    out_jsonl_path: str | Path | None = None,
    confirm_output_safe: bool = False,
    dry_run: bool = False,
    run_audit: bool = True,
    probe_rs_exe: str | None = None,
) -> dict[str, Any]:
    """Capture RTT stream via `probe-rs attach` or `run`, emit JSONL compatible with rtt-audit."""
    if mode.strip().lower() == "run" and not dry_run and not confirm_output_safe:
        raise SafetyLockError(
            "Safety lock engaged: `probe-rs run` flashes and restarts the target; "
            "pass confirm_output_safe=True or use mode='attach' (or dry_run=True)."
        )
    cmd = plan_probe_rs_rtt_command(
        mode=mode,
        chip=chip,
        elf_path=elf_path,
        probe=probe,
        protocol=protocol,
        speed_khz=speed_khz,
        connect_under_reset=connect_under_reset,
        scan_region=scan_region,
        rtt_up_channels=rtt_up_channels,
        rtt_down_channel=rtt_down_channel,
        rtt_channel_mode=rtt_channel_mode,
        probe_rs_exe=probe_rs_exe,
    )
    if dry_run:
        return {
            "passed": True,
            "dry_run": True,
            "executed": False,
            "mode": mode.strip().lower(),
            "command": cmd,
            "duration_s": duration_s,
            "probe_rs_available": find_probe_rs(probe_rs_exe) is not None,
        }
    if mode.strip().lower() == "run" and elf_path and not Path(elf_path).is_file():
        raise FileNotFoundError(f"ELF file not found: {elf_path}")

    exe = _require_probe_rs(probe_rs_exe)
    cmd[0] = exe
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    timed_out = False
    try:
        out_s, err_s = proc.communicate(timeout=max(0.5, float(duration_s)))
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.terminate()
        try:
            out_s, err_s = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            out_s, err_s = proc.communicate()

    raw_text = out_s or ""
    if out_raw_path is not None:
        raw_p = Path(out_raw_path).resolve()
        raw_p.parent.mkdir(parents=True, exist_ok=True)
        raw_p.write_text(raw_text, encoding="utf-8", newline="\n")

    default_ch = rtt_up_channels[0] if rtt_up_channels else 0
    converted = convert_probe_rs_rtt_to_jsonl(
        raw_text,
        out_jsonl_path=out_jsonl_path,
        default_channel=default_ch,
        run_audit=run_audit,
    )
    audit_ok = True if not run_audit else bool(converted["audit"]["passed"])
    exit_ok = timed_out or proc.returncode == 0
    return {
        "passed": exit_ok and audit_ok,
        "dry_run": False,
        "executed": True,
        "mode": mode.strip().lower(),
        "timed_out": timed_out,
        "returncode": proc.returncode,
        "command": cmd,
        "stderr": (err_s or "").strip(),
        "raw_path": str(Path(out_raw_path).resolve()) if out_raw_path is not None else None,
        "jsonl_path": converted["jsonl_path"],
        "record_count": converted["record_count"],
        "audit": converted.get("audit"),
    }
