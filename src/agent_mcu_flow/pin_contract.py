"""Bidirectional EDA-to-MCU pin-contract verification and board_pins.h generator (stdlib only)."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git",
    "build",
    "Drivers",
    "Middlewares",
    "third_party",
    "MDK-ARM",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "managed_components",
}

_STM32_PIN_RE = re.compile(r"^P([A-K])(\d{1,2})\b", re.IGNORECASE)
_ESP_PIN_RE = re.compile(r"^(?:GPIO|IO)(\d{1,2})\b", re.IGNORECASE)
_RESERVED_SIGNAL_RE = re.compile(
    r"(SWDIO|SWCLK|JTMS|JTCK|SYS_JTMS|SYS_JTCK|RCC_OSC_IN|RCC_OSC_OUT|HSE_IN|HSE_OUT|OSC_IN|OSC_OUT|\bNRST\b|\bRESET\b)",
    re.IGNORECASE,
)
_STM32_SWD_PINS = {"PA13", "PA14"}
_POWER_NETS = {"GND", "AGND", "DGND", "PGND", "VCC", "VDD", "VDD3V3", "VCC3V3", "VDDA_3V3", "VBAT", "VSSA", "VSS"}
_MCU_KEYWORDS = ("STM32", "ESP32", "GD32", "CH32V", "MSPM0", "NRF52", "RP2040")
_IOC_PIN_PROP_RE = re.compile(r"^(P[A-K]\d{1,2})(?:-[A-Za-z0-9_]+)?\.(Signal|GPIO_Label|Mode|Locked)=(.*)$")
_BOARD_SHA_RE = re.compile(r'^\s*#define\s+BOARD_PINS_SPEC_SHA256\s+"([0-9a-fA-F]+)"', re.MULTILINE)


def canonicalize_pin_label(name: str) -> str:
    """Normalize a pin/net macro name to a canonical uppercase identifier without BOARD_/MCU_ prefix."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name.strip()).strip("_").upper()
    cleaned = re.sub(r"_+", "_", cleaned)
    for prefix in ("BOARD_", "MCU_"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            cleaned = cleaned[len(prefix) :]
    return cleaned


def _normalize_pin_code(pin_raw: str) -> str | None:
    token = pin_raw.strip().split("/")[0].split("(")[0].strip()
    m_stm = _STM32_PIN_RE.match(token)
    if m_stm:
        return f"P{m_stm.group(1).upper()}{int(m_stm.group(2))}"
    m_esp = _ESP_PIN_RE.match(token)
    if m_esp:
        return f"GPIO{int(m_esp.group(1))}"
    return None


def _extract_truth_from_enet(data: dict[str, Any]) -> tuple[str, dict[str, dict[str, str]]]:
    comps = data.get("components") or {}
    mcu_mpn = ""
    pins: dict[str, dict[str, str]] = {}

    by_des = sorted(
        ((str((c.get("props") or {}).get("Designator") or ""), c) for c in comps.values()),
        key=lambda kv: kv[0],
    )
    for _des, comp in by_des:
        pr = comp.get("props") or {}
        mpn = str(pr.get("Manufacturer Part") or "")
        val = str(pr.get("Value") or "")
        if not any(k in mpn.upper() or k in val.upper() for k in _MCU_KEYWORDS):
            continue
        mcu_mpn = mpn or val
        for _pno, pinfo in (comp.get("pinInfoMap") or {}).items():
            pname = str((pinfo or {}).get("name") or "").strip()
            net = str((pinfo or {}).get("net") or "").strip()
            if not net or net.startswith("$") or net.upper() in _POWER_NETS:
                continue
            pcode = _normalize_pin_code(pname)
            if not pcode:
                continue
            pins[pcode] = {
                "pin": pcode,
                "label": net,
                "canonical_label": canonicalize_pin_label(net),
                "signal": net,
                "net": net,
            }
        break
    return mcu_mpn, pins


def _extract_truth_from_ioc(text: str) -> tuple[str, dict[str, dict[str, str]], list[dict[str, Any]]]:
    mcu = ""
    pin_props: dict[str, dict[str, str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("Mcu.UserName="):
            mcu = line.split("=", 1)[1].strip()
            continue
        if line.startswith("Mcu.Name=") and not mcu:
            mcu = line.split("=", 1)[1].strip()
            continue
        m = _IOC_PIN_PROP_RE.match(line)
        if m:
            pcode = _normalize_pin_code(m.group(1))
            if not pcode:
                continue
            pin_props.setdefault(pcode, {})[m.group(2)] = m.group(3).strip()

    pins: dict[str, dict[str, str]] = {}
    raw_entries: list[dict[str, Any]] = []
    for pcode in sorted(pin_props):
        props = pin_props[pcode]
        signal = props.get("Signal", "")
        label = props.get("GPIO_Label") or signal or pcode
        if not signal and not props.get("GPIO_Label"):
            continue
        rec = {
            "pin": pcode,
            "raw_pin": pcode,
            "label": label,
            "canonical_label": canonicalize_pin_label(label),
            "signal": signal,
            "net": label,
        }
        pins[pcode] = {k: v for k, v in rec.items() if k != "raw_pin"}
        raw_entries.append(rec)
    return mcu, pins, raw_entries


def load_hardware_pin_truth(path: str | Path) -> dict[str, Any]:
    """Load hardware pin truth from hardware_spec.json, .enet netlist, .ioc, or flat pinmap JSON."""
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Hardware truth file not found: {path}")

    raw_bytes = p.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    if p.suffix.lower() == ".ioc":
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        mcu, pins, raw_entries = _extract_truth_from_ioc(text)
        return {
            "source": str(p),
            "source_kind": "cubemx_ioc",
            "mcu": mcu,
            "sha256": sha256,
            "pins": pins,
            "raw_entries": raw_entries,
        }

    data = json.loads(raw_bytes.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in hardware truth: {p}")

    mcu = str(data.get("mcu") or "")
    pins: dict[str, dict[str, str]] = {}
    raw_entries: list[dict[str, Any]] = []
    source_kind = "hardware_spec"

    if isinstance(data.get("components"), dict):
        source_kind = "enet"
        enet_mcu, pins = _extract_truth_from_enet(data)
        if not mcu:
            mcu = enet_mcu
        for pcode, item in sorted(pins.items()):
            raw_entries.append({**item, "raw_pin": pcode})
    elif isinstance(data.get("pins"), list):
        source_kind = "hardware_spec"
        for idx, entry in enumerate(data["pins"]):
            if not isinstance(entry, dict):
                continue
            raw_pin = str(entry.get("pin") or entry.get("gpio") or "").strip()
            pcode = _normalize_pin_code(raw_pin)
            if not pcode and entry.get("gpio") is not None:
                try:
                    pcode = f"GPIO{int(entry['gpio'])}"
                except (TypeError, ValueError):
                    pcode = None
            label = str(entry.get("label") or entry.get("net") or entry.get("name") or entry.get("signal") or raw_pin).strip()
            signal = str(entry.get("signal") or entry.get("bus") or "").strip()
            net = str(entry.get("net") or label).strip()
            raw_entries.append({
                "index": idx,
                "raw_pin": raw_pin,
                "pin": pcode,
                "label": label,
                "canonical_label": canonicalize_pin_label(label) if label else "",
                "signal": signal,
                "net": net,
            })
            if not pcode:
                continue
            pins[pcode] = {
                "pin": pcode,
                "label": label,
                "canonical_label": canonicalize_pin_label(label),
                "signal": signal,
                "net": net,
            }
    elif isinstance(data.get("pins"), dict):
        source_kind = "pinmap_dict"
        for k, v in data["pins"].items():
            raw_pin = str(k).strip()
            pcode = _normalize_pin_code(raw_pin)
            label = str(v).strip() if v else ""
            raw_entries.append({
                "raw_pin": raw_pin,
                "pin": pcode,
                "label": label,
                "canonical_label": canonicalize_pin_label(label) if label else "",
                "signal": label,
                "net": label,
            })
            if not pcode or not label:
                continue
            pins[pcode] = {
                "pin": pcode,
                "label": label,
                "canonical_label": canonicalize_pin_label(label),
                "signal": label,
                "net": label,
            }
    else:
        source_kind = "pinmap_flat"
        for k, v in data.items():
            pcode = _normalize_pin_code(str(k))
            if pcode and isinstance(v, str) and v.strip():
                label = v.strip()
                item = {
                    "pin": pcode,
                    "label": label,
                    "canonical_label": canonicalize_pin_label(label),
                    "signal": label,
                    "net": label,
                }
                pins[pcode] = item
                raw_entries.append({**item, "raw_pin": str(k)})

    return {
        "source": str(p),
        "source_kind": source_kind,
        "mcu": mcu,
        "sha256": sha256,
        "pins": pins,
        "raw_entries": raw_entries,
    }


def _strip_line_comment(line: str) -> str:
    line = re.sub(r"/\*.*?\*/", "", line)
    if "//" in line:
        line = line.split("//", 1)[0]
    return line.strip()


def scan_firmware_pin_declarations(firmware_path: str | Path) -> list[dict[str, Any]]:
    """Extract firmware pin declarations from C/C++ headers, sources, and CubeMX .ioc files."""
    target = Path(firmware_path).resolve()
    files: list[Path] = []
    if target.is_file():
        files.append(target)
    elif target.is_dir():
        for p in sorted(target.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(target).parts
            if any(part in SKIP_DIRS for part in rel_parts):
                continue
            if p.suffix.lower() in {".h", ".hpp", ".c", ".ioc"}:
                files.append(p)
    else:
        raise FileNotFoundError(f"Firmware path not found: {firmware_path}")

    decls: list[dict[str, Any]] = []

    re_b_port_name = re.compile(r'^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PORT_NAME\s+"?GPIO([A-K])"?\b')
    re_b_pin_num = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PIN_NUM\s+\(?(\d{1,2})U?\)?\b")
    re_b_esp = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_GPIO_NUM\s+\(?(\d{1,2})U?\)?\b")
    re_b_port = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PORT\s+GPIO([A-K])\b")
    re_b_pin = re.compile(r"^\s*#define\s+BOARD_([A-Za-z0-9_]+)_PIN\s+(?:GPIO_PIN_(\d{1,2})|\(?(\d{1,2})U?\)?)\b")
    re_cmx_port = re.compile(r"^\s*#define\s+([A-Za-z0-9_]+)_GPIO_Port\s+GPIO([A-K])\b")
    re_cmx_pin = re.compile(r"^\s*#define\s+([A-Za-z0-9_]+)_Pin\s+GPIO_PIN_(\d{1,2})\b")
    re_direct_stm = re.compile(
        r'^\s*#define\s+([A-Za-z0-9_]+?)(?:_PIN_CODE|_GPIO_CODE)\s+"?P([A-K])(\d{1,2})"?\b'
    )
    re_direct_esp = re.compile(
        r"^\s*#define\s+([A-Za-z0-9_]+?)(?:_GPIO_NUM|_PIN_NUM)\s+\(?GPIO_NUM_(\d{1,2})\)?\b"
    )
    re_ioc_lbl = re.compile(r"^(P[A-K]\d{1,2})(?:-[A-Za-z0-9_]+)?\.GPIO_Label=(.+)$")

    for fp in files:
        text = fp.read_text(encoding="utf-8-sig", errors="replace")
        fstr = fp.relative_to(target).as_posix() if target.is_dir() else fp.name

        if fp.suffix.lower() == ".ioc":
            for lno, raw in enumerate(text.splitlines(), 1):
                m_ioc = re_ioc_lbl.match(raw.strip())
                if m_ioc:
                    pcode = _normalize_pin_code(m_ioc.group(1))
                    lbl = m_ioc.group(2).strip()
                    if pcode and lbl:
                        decls.append({
                            "label": lbl,
                            "canonical_label": canonicalize_pin_label(lbl),
                            "pin": pcode,
                            "file": fstr,
                            "line": lno,
                            "style": "cubemx_ioc",
                        })
            continue

        board_name_ports: dict[str, tuple[str, int]] = {}
        board_name_pins: dict[str, tuple[str, int]] = {}
        board_ports: dict[str, tuple[str, int]] = {}
        board_pins: dict[str, tuple[str, int]] = {}
        cmx_ports: dict[str, tuple[str, int]] = {}
        cmx_pins: dict[str, tuple[str, int]] = {}

        for lno, raw in enumerate(text.splitlines(), 1):
            line = _strip_line_comment(raw)
            if not line.startswith("#define"):
                continue

            if m := re_b_port_name.match(line):
                board_name_ports[m.group(1).upper()] = (m.group(2).upper(), lno)
                continue
            if m := re_b_pin_num.match(line):
                board_name_pins[m.group(1).upper()] = (str(int(m.group(2))), lno)
                continue
            if m := re_b_esp.match(line):
                lbl = m.group(1).upper()
                decls.append({
                    "label": f"BOARD_{lbl}",
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"GPIO{int(m.group(2))}",
                    "file": fstr,
                    "line": lno,
                    "style": "board_pins_esp",
                })
                continue
            if m := re_b_port.match(line):
                board_ports[m.group(1).upper()] = (m.group(2).upper(), lno)
                continue
            if m := re_b_pin.match(line):
                bit_num = m.group(2) if m.group(2) is not None else m.group(3)
                board_pins[m.group(1).upper()] = (str(int(bit_num)), lno)
                continue
            if m := re_cmx_port.match(line):
                cmx_ports[m.group(1)] = (m.group(2).upper(), lno)
                continue
            if m := re_cmx_pin.match(line):
                cmx_pins[m.group(1)] = (str(int(m.group(2))), lno)
                continue
            if m := re_direct_stm.match(line):
                lbl = m.group(1)
                decls.append({
                    "label": lbl,
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"P{m.group(2).upper()}{int(m.group(3))}",
                    "file": fstr,
                    "line": lno,
                    "style": "direct_stm32",
                })
                continue
            if m := re_direct_esp.match(line):
                lbl = m.group(1)
                decls.append({
                    "label": lbl,
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"GPIO{int(m.group(2))}",
                    "file": fstr,
                    "line": lno,
                    "style": "direct_esp",
                })

        for lbl, (port_l, _lno) in sorted(board_name_ports.items()):
            if lbl in board_name_pins:
                bit_n, plno = board_name_pins[lbl]
                decls.append({
                    "label": f"BOARD_{lbl}",
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"P{port_l}{bit_n}",
                    "file": fstr,
                    "line": plno,
                    "style": "board_pins_h",
                })

        for lbl, (port_l, _lno) in sorted(board_ports.items()):
            if lbl in board_pins:
                bit_n, plno = board_pins[lbl]
                decls.append({
                    "label": f"BOARD_{lbl}",
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"P{port_l}{bit_n}",
                    "file": fstr,
                    "line": plno,
                    "style": "board_config_h",
                })

        for lbl, (port_l, _lno) in sorted(cmx_ports.items()):
            if lbl in cmx_pins:
                bit_n, plno = cmx_pins[lbl]
                decls.append({
                    "label": lbl,
                    "canonical_label": canonicalize_pin_label(lbl),
                    "pin": f"P{port_l}{bit_n}",
                    "file": fstr,
                    "line": plno,
                    "style": "cubemx_main_h",
                })

    return decls


def _is_reserved_truth_pin(entry: dict[str, str]) -> bool:
    combined = f"{entry.get('signal', '')} {entry.get('label', '')} {entry.get('net', '')}"
    return bool(_RESERVED_SIGNAL_RE.search(combined))


def audit_pin_contract(
    truth_path: str | Path,
    firmware_path: str | Path,
    *,
    strict_missing: bool = False,
) -> dict[str, Any]:
    """Audit firmware pin declarations against hardware truth (hardware_spec.json / .enet / pinmap)."""
    truth = load_hardware_pin_truth(truth_path)
    truth_pins: dict[str, dict[str, str]] = truth["pins"]
    decls = scan_firmware_pin_declarations(firmware_path)

    issues: list[dict[str, Any]] = []
    label_to_truth_pins: dict[str, set[str]] = {}
    for pcode, entry in truth_pins.items():
        clbl = entry["canonical_label"]
        if clbl:
            label_to_truth_pins.setdefault(clbl, set()).add(pcode)

    # Check duplicate physical pin assignments within each firmware file
    file_pin_labels: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for d in decls:
        file_pin_labels.setdefault((d["file"], d["pin"]), []).append(d)

    for (fstr, pcode), entries in sorted(file_pin_labels.items()):
        distinct_canon = sorted({e["canonical_label"] for e in entries})
        if len(distinct_canon) > 1:
            issues.append({
                "level": "E",
                "code": "PIN_DUP",
                "pin": pcode,
                "file": fstr,
                "line": entries[0]["line"],
                "message": f"Multiple firmware labels bound to the same physical pin {pcode} in {fstr}: {distinct_canon}",
            })

    matched_truth_pins: set[str] = set()
    for d in decls:
        pcode = d["pin"]
        clbl = d["canonical_label"]
        truth_at_pin = truth_pins.get(pcode)
        truth_pins_for_lbl = label_to_truth_pins.get(clbl, set())

        if truth_at_pin and _is_reserved_truth_pin(truth_at_pin) and not _RESERVED_SIGNAL_RE.search(clbl):
            issues.append({
                "level": "E",
                "code": "PIN_RESERVED",
                "pin": pcode,
                "label": d["label"],
                "file": d["file"],
                "line": d["line"],
                "message": (
                    f"Firmware maps user signal '{d['label']}' onto reserved pin {pcode} "
                    f"({truth_at_pin.get('signal') or truth_at_pin.get('label')})"
                ),
            })
            continue

        if truth_pins_for_lbl and pcode not in truth_pins_for_lbl:
            issues.append({
                "level": "E",
                "code": "PIN_DRIFT",
                "pin": pcode,
                "expected_pins": sorted(truth_pins_for_lbl),
                "label": d["label"],
                "file": d["file"],
                "line": d["line"],
                "message": (
                    f"Pin drift for '{d['label']}': firmware uses {pcode} ({d['file']}:{d['line']}), "
                    f"hardware truth defines {sorted(truth_pins_for_lbl)}"
                ),
            })
            continue

        if truth_at_pin:
            exp_clbl = truth_at_pin["canonical_label"]
            if exp_clbl and clbl != exp_clbl and not (truth_pins_for_lbl and pcode in truth_pins_for_lbl):
                issues.append({
                    "level": "E",
                    "code": "PIN_SIGNAL_CONFLICT",
                    "pin": pcode,
                    "label": d["label"],
                    "expected_label": truth_at_pin["label"],
                    "file": d["file"],
                    "line": d["line"],
                    "message": (
                        f"Pin {pcode} conflict in {d['file']}:{d['line']}: firmware declares '{d['label']}', "
                        f"hardware truth defines '{truth_at_pin['label']}'"
                    ),
                })
                continue
            matched_truth_pins.add(pcode)

    for pcode, entry in sorted(truth_pins.items()):
        if pcode in matched_truth_pins or _is_reserved_truth_pin(entry):
            continue
        if any(i.get("pin") == pcode for i in issues):
            continue
        issues.append({
            "level": "E" if strict_missing else "W",
            "code": "PIN_MISSING",
            "pin": pcode,
            "label": entry["label"],
            "file": truth["source"],
            "line": 1,
            "message": f"Hardware truth pin {pcode} ({entry['label']}) not found in scanned firmware declarations",
        })

    errors = sum(1 for it in issues if it["level"] == "E")
    warnings = sum(1 for it in issues if it["level"] == "W")
    return {
        "passed": errors == 0,
        "errors": errors,
        "warnings": warnings,
        "truth_source": truth["source"],
        "truth_sha256": truth["sha256"],
        "mcu": truth["mcu"],
        "truth_pin_count": len(truth_pins),
        "firmware_decl_count": len(decls),
        "matched_count": len(matched_truth_pins),
        "issues": issues,
    }


def generate_board_pins_header(
    spec_path_or_dict: str | Path | dict[str, Any],
    *,
    out_path: str | Path | None = None,
) -> str:
    """Generate a C11 board_pins.h header with SHA-256 provenance from hardware_spec.json, .enet, or .ioc."""
    if isinstance(spec_path_or_dict, dict):
        raw_bytes = json.dumps(spec_path_or_dict, sort_keys=True, ensure_ascii=False).encode("utf-8")
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        mcu = str(spec_path_or_dict.get("mcu") or "UNKNOWN")
        pins_dict: dict[str, dict[str, str]] = {}
        for entry in spec_path_or_dict.get("pins", []):
            if isinstance(entry, dict):
                pcode = _normalize_pin_code(str(entry.get("pin") or ""))
                if not pcode:
                    continue
                lbl = str(entry.get("label") or entry.get("signal") or pcode).strip()
                pins_dict[pcode] = {
                    "pin": pcode,
                    "label": lbl,
                    "canonical_label": canonicalize_pin_label(lbl),
                    "signal": str(entry.get("signal") or ""),
                }
    else:
        truth = load_hardware_pin_truth(spec_path_or_dict)
        sha256 = truth["sha256"]
        mcu = truth["mcu"] or "UNKNOWN"
        pins_dict = truth["pins"]

    lines = [
        "/* Auto-generated by agent-mcu-flow pin_contract — DO NOT EDIT MANUALLY */",
        "#ifndef AGENT_MCU_BOARD_PINS_H",
        "#define AGENT_MCU_BOARD_PINS_H",
        "",
        f'#define BOARD_PINS_MCU_NAME      "{mcu}"',
        f'#define BOARD_PINS_SPEC_SHA256   "{sha256}"',
        f"#define BOARD_PINS_COUNT         ({len(pins_dict)}U)",
        "",
    ]

    used_names: set[str] = set()
    items = sorted(pins_dict.values(), key=lambda x: (x["canonical_label"], x["pin"]))
    for item in items:
        pcode = item["pin"]
        lbl = item["canonical_label"] or pcode
        if lbl in used_names:
            lbl = f"{lbl}_{pcode}"
        used_names.add(lbl)
        if pcode.startswith("GPIO"):
            bit_n = pcode[4:]
            lines.append(f"#define BOARD_{lbl}_GPIO_NUM   ({bit_n}U)  /* {pcode} ({item.get('signal', '')}) */")
        elif len(pcode) >= 3 and pcode[0] == "P":
            port_l = pcode[1]
            bit_n = pcode[2:]
            lines.append(f'#define BOARD_{lbl}_PORT_NAME  "GPIO{port_l}"  /* {pcode} ({item.get("signal", "")}) */')
            lines.append(f"#define BOARD_{lbl}_PIN_NUM    ({bit_n}U)")
            lines.append(f"#define BOARD_{lbl}_PORT       GPIO{port_l}")
            lines.append(f"#define BOARD_{lbl}_PIN        GPIO_PIN_{bit_n}")

    lines.extend(["", "#endif /* AGENT_MCU_BOARD_PINS_H */", ""])
    content = "\n".join(lines)
    if out_path is not None:
        out_p = Path(out_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(content, encoding="utf-8", newline="\n")
    return content


def analyze_pin_spec_conflicts(
    truth: dict[str, Any],
    *,
    allow_reserved: bool = False,
) -> dict[str, Any]:
    """Run static conflict detection on hardware pin truth prior to C header code generation."""
    mcu = str(truth.get("mcu") or "").upper()
    raw_entries: list[dict[str, Any]] = list(truth.get("raw_entries") or [])
    if not raw_entries:
        raw_entries = [{**item, "raw_pin": pcode} for pcode, item in sorted((truth.get("pins") or {}).items())]

    conflicts: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    pin_occurrences: dict[str, list[dict[str, Any]]] = {}
    label_to_pins: dict[str, set[str]] = {}

    for entry in raw_entries:
        pcode = entry.get("pin")
        raw_pin = str(entry.get("raw_pin") or "")
        label = str(entry.get("label") or "")
        clbl = str(entry.get("canonical_label") or "")
        signal = str(entry.get("signal") or "")

        if not pcode:
            conflicts.append({
                "code": "CONFLICT_INVALID_PIN",
                "level": "E",
                "pin": raw_pin,
                "label": label,
                "message": f"Unparseable or unsupported physical pin '{raw_pin}' for signal '{label}'",
            })
            continue

        pin_occurrences.setdefault(pcode, []).append(entry)
        if clbl:
            label_to_pins.setdefault(clbl, set()).add(pcode)

        # Check reserved SWD / clock / reset pins repurposed to user signals
        is_stm32_swd_pin = mcu.startswith("STM32") and pcode in _STM32_SWD_PINS
        is_explicit_reserved = _is_reserved_truth_pin(entry)
        label_declares_reserved = bool(_RESERVED_SIGNAL_RE.search(f"{label} {signal}"))

        if is_stm32_swd_pin and not label_declares_reserved:
            issue = {
                "code": "CONFLICT_RESERVED_PIN",
                "level": "W" if allow_reserved else "E",
                "pin": pcode,
                "label": label,
                "signal": signal,
                "message": (
                    f"Pin {pcode} on {mcu} is a reserved SWD debug pin (SWDIO/SWCLK), "
                    f"reassigned to '{label}' ({signal or 'GPIO'})"
                ),
            }
            (warnings if allow_reserved else conflicts).append(issue)
        elif is_explicit_reserved and not _RESERVED_SIGNAL_RE.search(clbl):
            issue = {
                "code": "CONFLICT_RESERVED_PIN",
                "level": "W" if allow_reserved else "E",
                "pin": pcode,
                "label": label,
                "signal": signal,
                "message": f"Reserved signal pin {pcode} ({signal}) mapped to non-reserved user label '{label}'",
            }
            (warnings if allow_reserved else conflicts).append(issue)

    for pcode, occs in sorted(pin_occurrences.items()):
        if len(occs) > 1:
            labels = [str(o.get("label") or o.get("signal") or "") for o in occs]
            conflicts.append({
                "code": "CONFLICT_DUP_PIN",
                "level": "E",
                "pin": pcode,
                "labels": labels,
                "message": f"Physical pin {pcode} assigned multiple times in hardware truth: {labels}",
            })

    for clbl, pset in sorted(label_to_pins.items()):
        if len(pset) > 1:
            conflicts.append({
                "code": "CONFLICT_LABEL_COLLISION",
                "level": "E",
                "label": clbl,
                "pins": sorted(pset),
                "message": f"Canonical macro label 'BOARD_{clbl}' collides across multiple physical pins: {sorted(pset)}",
            })

    return {
        "passed": len(conflicts) == 0,
        "conflict_count": len(conflicts),
        "warning_count": len(warnings),
        "conflicts": conflicts,
        "warnings": warnings,
    }


def _extract_header_sha256(text: str) -> str | None:
    m = _BOARD_SHA_RE.search(text)
    return m.group(1) if m else None


def codegen_board_pins(
    truth_path: str | Path,
    *,
    out_path: str | Path | None = None,
    check_only: bool = False,
    dry_run: bool = False,
    allow_reserved: bool = False,
    fail_on_conflict: bool = True,
    out_report: str | Path | None = None,
) -> dict[str, Any]:
    """Generate verified board_pins.h with BOARD_PINS_SPEC_SHA256 + static conflict report (or verify sync via --check)."""
    truth = load_hardware_pin_truth(truth_path)
    conflict_rep = analyze_pin_spec_conflicts(truth, allow_reserved=allow_reserved)
    header_content = generate_board_pins_header(truth_path, out_path=None)

    has_blocking_conflict = fail_on_conflict and not conflict_rep["passed"]
    in_sync: bool | None = None
    drift_reason: str | None = None
    existing_sha256: str | None = None
    written = False

    resolved_out = Path(out_path).resolve() if out_path is not None else None

    if check_only:
        if resolved_out is None:
            raise ValueError("--check requires an output header path (--out)")
        if not resolved_out.is_file():
            in_sync = False
            drift_reason = f"Header file does not exist: {resolved_out}"
        else:
            existing_text = resolved_out.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
            existing_sha256 = _extract_header_sha256(existing_text)
            if existing_text == header_content:
                in_sync = True
            elif existing_sha256 != truth["sha256"]:
                in_sync = False
                drift_reason = (
                    f"BOARD_PINS_SPEC_SHA256 drift: header has '{existing_sha256}', "
                    f"hardware truth has '{truth['sha256']}'"
                )
            else:
                in_sync = False
                drift_reason = "Header body differs from deterministic generated board_pins.h"
    elif resolved_out is not None and not dry_run and not has_blocking_conflict:
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        resolved_out.write_text(header_content, encoding="utf-8", newline="\n")
        written = True
        in_sync = True

    passed = (not has_blocking_conflict) and (True if not check_only else bool(in_sync))

    report: dict[str, Any] = {
        "passed": passed,
        "source": truth["source"],
        "source_kind": truth.get("source_kind", "hardware_spec"),
        "mcu": truth["mcu"] or "UNKNOWN",
        "spec_sha256": truth["sha256"],
        "pin_count": len(truth["pins"]),
        "header_path": str(resolved_out) if resolved_out is not None else None,
        "written": written,
        "check_only": check_only,
        "dry_run": dry_run,
        "in_sync": in_sync,
        "existing_sha256": existing_sha256,
        "drift_reason": drift_reason,
        "conflict_count": conflict_rep["conflict_count"],
        "warning_count": conflict_rep["warning_count"],
        "conflicts": conflict_rep["conflicts"],
        "warnings": conflict_rep["warnings"],
    }
    if dry_run or resolved_out is None:
        report["header_content"] = header_content

    if out_report is not None:
        rep_p = Path(out_report)
        rep_p.parent.mkdir(parents=True, exist_ok=True)
        rep_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        report["report_path"] = str(rep_p.resolve())

    return report
