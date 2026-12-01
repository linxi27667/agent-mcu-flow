"""Cross-platform zero-dependency USB serial, J-Link, ST-Link, and probe-rs discovery."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from agent_mcu_flow.svd import find_segger_tool

USB_VID_MAP: dict[str, str] = {
    "303A": "espressif_usb_jtag",
    "1366": "segger_jlink_cdc",
    "0483": "stlink_vcp",
    "1A86": "wch_ch34x",
    "10C4": "cp210x",
    "0403": "ftdi",
}


def _norm_hex4(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().upper()
    if cleaned.startswith("0X"):
        cleaned = cleaned[2:]
    if not cleaned or not re.fullmatch(r"[0-9A-F]{1,4}", cleaned):
        return None
    return cleaned.zfill(4)


def classify_usb_serial(vid: str | None, pid: str | None, description: str = "") -> str:
    """Classify a USB-UART / debug CDC port by USB VID/PID and description."""
    _ = _norm_hex4(pid)
    norm_vid = _norm_hex4(vid)
    if norm_vid and norm_vid in USB_VID_MAP:
        return USB_VID_MAP[norm_vid]

    desc = (description or "").lower()
    if "bluetooth" in desc or "bthenum" in desc:
        return "bluetooth"
    if "j-link" in desc or "jlink" in desc or "segger" in desc:
        return "segger_jlink_cdc"
    if "stlink" in desc or "st-link" in desc or "stmicroelectronics" in desc:
        return "stlink_vcp"
    if "espressif" in desc or "esp32" in desc or "usb jtag" in desc:
        return "espressif_usb_jtag"
    if any(tok in desc for tok in ("ch340", "ch341", "ch343", "ch9102", "wch")):
        return "wch_ch34x"
    if "cp210" in desc or "silicon labs" in desc:
        return "cp210x"
    if "ftdi" in desc or "ft232" in desc or "ft2232" in desc:
        return "ftdi"
    return "unknown"


def _parse_windows_pnp_ports(json_text: str) -> list[dict[str, Any]]:
    raw = (json_text or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])

    ports: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        friendly = str(item.get("FriendlyName") or "").strip()
        instance_id = str(item.get("InstanceId") or "").strip()
        manufacturer = str(item.get("Manufacturer") or "").strip()

        m_com = re.search(r"\b(COM\d+)\b", friendly, re.I)
        if not m_com:
            continue
        port_name = m_com.group(1).upper()

        m_vid = re.search(r"VID_([0-9A-Fa-f]{4})", instance_id)
        m_pid = re.search(r"PID_([0-9A-Fa-f]{4})", instance_id)
        vid = m_vid.group(1).upper() if m_vid else None
        pid = m_pid.group(1).upper() if m_pid else None

        desc_for_classify = friendly
        if not vid and "BTHENUM" in instance_id.upper() and "bluetooth" not in friendly.lower():
            desc_for_classify = f"{friendly} bluetooth"

        ports.append({
            "port": port_name,
            "description": friendly,
            "vid": vid,
            "pid": pid,
            "manufacturer": manufacturer,
            "instance_id": instance_id,
            "kind": classify_usb_serial(vid, pid, desc_for_classify),
        })

    def _com_sort_key(entry: dict[str, Any]) -> tuple[int, str]:
        m_num = re.match(r"^COM(\d+)$", entry["port"])
        return (int(m_num.group(1)) if m_num else 99999, entry["port"])

    ports.sort(key=_com_sort_key)
    return ports


def _read_sysfs_usb_info(dev_path: Path) -> tuple[str | None, str | None, str, str]:
    sys_device = Path("/sys/class/tty") / dev_path.name / "device"
    if not sys_device.exists():
        return None, None, "", ""
    cur = sys_device.resolve()
    for _ in range(5):
        vid_f = cur / "idVendor"
        pid_f = cur / "idProduct"
        if vid_f.is_file() and pid_f.is_file():
            try:
                vid = _norm_hex4(vid_f.read_text(encoding="utf-8", errors="replace"))
                pid = _norm_hex4(pid_f.read_text(encoding="utf-8", errors="replace"))
                prod_f = cur / "product"
                mfg_f = cur / "manufacturer"
                product = prod_f.read_text(encoding="utf-8", errors="replace").strip() if prod_f.is_file() else ""
                mfg = mfg_f.read_text(encoding="utf-8", errors="replace").strip() if mfg_f.is_file() else ""
                return vid, pid, product, mfg
            except OSError:
                return None, None, "", ""
        if cur.parent == cur:
            break
        cur = cur.parent
    return None, None, "", ""


def list_serial_ports() -> list[dict[str, Any]]:
    """Enumerate available serial ports cross-platform using Python stdlib only."""
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            return []
        ps_cmd = (
            "Get-PnpDevice -Class Ports -Status OK -ErrorAction SilentlyContinue "
            "| Select-Object FriendlyName, InstanceId, Manufacturer "
            "| ConvertTo-Json -Compress"
        )
        try:
            proc = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        return _parse_windows_pnp_ports(proc.stdout)

    dev_dir = Path("/dev")
    if not dev_dir.is_dir():
        return []
    candidates: list[Path] = []
    for pattern in ("ttyUSB*", "ttyACM*", "cu.*"):
        candidates.extend(sorted(dev_dir.glob(pattern)))

    ports: list[dict[str, Any]] = []
    seen: set[str] = set()
    for dev in candidates:
        dev_str = str(dev)
        if dev_str in seen:
            continue
        seen.add(dev_str)
        vid, pid, product, mfg = _read_sysfs_usb_info(dev)
        desc = product or dev.name
        ports.append({
            "port": dev_str,
            "description": desc,
            "vid": vid,
            "pid": pid,
            "manufacturer": mfg,
            "instance_id": "",
            "kind": classify_usb_serial(vid, pid, desc),
        })
    return ports


def _parse_jlink_emu_list(output: str) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    seen_serials: set[str] = set()

    for line in (output or "").splitlines():
        m_entry = re.search(r"J-Link\[(\d+)\]\s*:\s*(.+)", line)
        if m_entry:
            idx = int(m_entry.group(1))
            rest = m_entry.group(2)
            m_ser = re.search(r"Serial\s*(?:number|No\.?)\s*:\s*(\d+)", rest, re.I)
            if not m_ser:
                continue
            serial = m_ser.group(1)
            if serial in seen_serials:
                continue
            seen_serials.add(serial)
            m_conn = re.search(r"Connection\s*:\s*([^,]+)", rest, re.I)
            m_prod = re.search(r"ProductName\s*:\s*([^,]+)", rest, re.I)
            probes.append({
                "index": idx,
                "serial": serial,
                "connection": m_conn.group(1).strip() if m_conn else "USB",
                "product": m_prod.group(1).strip() if m_prod else "J-Link",
            })

    if not probes:
        for m_ser in re.finditer(r"Serial\s*(?:number|No\.?)\s*[:=]\s*(\d+)", output or "", re.I):
            serial = m_ser.group(1)
            if serial in seen_serials:
                continue
            seen_serials.add(serial)
            probes.append({
                "index": len(probes),
                "serial": serial,
                "connection": "USB",
                "product": "J-Link",
            })

    return probes


def list_jlink_probes(jlink_exe: str | None = None) -> list[dict[str, Any]]:
    """Query connected SEGGER J-Link probes via JLink -NoGui 1 ShowEmuList."""
    exe = find_segger_tool("JLink.exe", jlink_exe) or find_segger_tool("JLinkExe", jlink_exe)
    if not exe:
        return []
    try:
        with tempfile.TemporaryDirectory(prefix="amf-jlink-list-") as tmp:
            cmd_file = Path(tmp) / "list.jlink"
            cmd_file.write_text("ShowEmuList\nq\n", encoding="ascii")
            proc = subprocess.run(
                [exe, "-NoGui", "1", "-CommandFile", str(cmd_file)],
                capture_output=True,
                text=True,
                timeout=10,
            )
    except (OSError, subprocess.TimeoutExpired):
        return []
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    return _parse_jlink_emu_list(combined)


def _find_cube_programmer_cli() -> str | None:
    hit = shutil.which("STM32_Programmer_CLI")
    if hit:
        return hit
    candidates: list[Path] = [
        Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe"),
    ]
    for parent in (Path(r"C:\ST"), Path("/opt/st")):
        if parent.is_dir():
            for clt in sorted(parent.glob("STM32CubeCLT*"), reverse=True):
                candidates.append(clt / "STM32CubeProgrammer/bin/STM32_Programmer_CLI.exe")
                candidates.append(clt / "STM32CubeProgrammer/bin/STM32_Programmer_CLI")
    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return None


def _detect_stlink_available(serial_ports: list[dict[str, Any]]) -> bool:
    if any(p.get("kind") == "stlink_vcp" for p in serial_ports):
        return True
    cli = _find_cube_programmer_cli()
    if cli:
        try:
            proc = subprocess.run([cli, "-l", "stlink"], capture_output=True, text=True, timeout=5)
            out = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            if re.search(r"ST-LINK\s+(?:SN|Probe)", out, re.I) and "No ST-LINK detected" not in out:
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
    st_info = shutil.which("st-info")
    if st_info:
        try:
            proc = subprocess.run([st_info, "--probe"], capture_output=True, text=True, timeout=5)
            if re.search(r"Found\s+[1-9]\d*\s+stlink", proc.stdout or "", re.I):
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
    return False


def _parse_probe_rs_list(output: str) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []
    for line in (output or "").splitlines():
        m = re.match(r"^\s*\[(\d+)\]\s*:\s*(.+?)\s*--\s*([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})(?::([^\s(]+))?(?:\s*\(([^)]+)\))?", line)
        if m:
            probes.append({
                "index": int(m.group(1)),
                "name": m.group(2).strip(),
                "vid": m.group(3).upper(),
                "pid": m.group(4).upper(),
                "serial": (m.group(5) or "").strip(),
                "interface": (m.group(6) or "").strip(),
            })
    return probes


def _list_probe_rs_probes() -> list[dict[str, Any]]:
    exe = shutil.which("probe-rs")
    if not exe:
        return []
    try:
        proc = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return _parse_probe_rs_list(proc.stdout)


def list_probes() -> dict[str, Any]:
    """Aggregate USB serial ports, J-Link emulators, ST-Link availability, and probe-rs probes."""
    serial_ports = list_serial_ports()
    jlink_probes = list_jlink_probes()
    stlink_available = _detect_stlink_available(serial_ports)
    probe_rs_probes = _list_probe_rs_probes()
    return {
        "serial_ports": serial_ports,
        "jlink_probes": jlink_probes,
        "stlink_available": stlink_available,
        "probe_rs_probes": probe_rs_probes,
    }
