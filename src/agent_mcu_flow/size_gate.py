"""Zero-dependency ELF32 Flash/RAM size analyzer and GCC -fstack-usage gate."""
from __future__ import annotations

import re
import struct
from pathlib import Path
from typing import Any

ELF_MAGIC = b"\x7fELF"
ELFCLASS32 = 1
ELFDATA2LSB = 1

SHT_NULL = 0
SHT_PROGBITS = 1
SHT_NOBITS = 8
SHT_INIT_ARRAY = 14
SHT_FINI_ARRAY = 15
SHT_PREINIT_ARRAY = 16
SHT_ARM_EXIDX = 0x70000001

SHF_WRITE = 0x1
SHF_ALLOC = 0x2
SHF_EXECINSTR = 0x4

_SHT_NAMES = {
    SHT_NULL: "NULL",
    SHT_PROGBITS: "PROGBITS",
    SHT_NOBITS: "NOBITS",
    SHT_INIT_ARRAY: "INIT_ARRAY",
    SHT_FINI_ARRAY: "FINI_ARRAY",
    SHT_PREINIT_ARRAY: "PREINIT_ARRAY",
    SHT_ARM_EXIDX: "ARM_EXIDX",
}

_SU_LOC_COL_RE = re.compile(r"^(.+):(\d+):(\d+):(.+)$")
_SU_LOC_NOCOL_RE = re.compile(r"^(.+):(\d+):(.+)$")


def _read_cstr(table: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(table):
        return ""
    end = table.find(b"\x00", offset)
    raw = table[offset:] if end == -1 else table[offset:end]
    return raw.decode("utf-8", errors="replace")


def _format_sh_flags(flags: int) -> str:
    chars: list[str] = []
    if flags & SHF_WRITE:
        chars.append("W")
    if flags & SHF_ALLOC:
        chars.append("A")
    if flags & SHF_EXECINSTR:
        chars.append("X")
    return "".join(chars)


def parse_elf32_sizes(elf_path: str | Path) -> dict[str, Any]:
    """Parse an ELF32 little-endian firmware image and compute Flash/RAM section totals."""
    path = Path(elf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"ELF file not found: {elf_path}")

    data = path.read_bytes()
    if len(data) < 52 or data[:4] != ELF_MAGIC:
        raise ValueError(f"Not a valid ELF binary: {path}")
    if data[4] != ELFCLASS32:
        raise ValueError(f"Expected 32-bit ELF (ELFCLASS32), got class={data[4]}: {path}")
    if data[5] != ELFDATA2LSB:
        raise ValueError(f"Expected little-endian ELF (ELFDATA2LSB), got data={data[5]}: {path}")

    (
        _e_type,
        _e_machine,
        _e_version,
        _e_entry,
        _e_phoff,
        e_shoff,
        _e_flags,
        _e_ehsize,
        _e_phentsize,
        _e_phnum,
        e_shentsize,
        e_shnum,
        e_shstrndx,
    ) = struct.unpack_from("<HHIIIIIHHHHHH", data, 16)

    if e_shoff == 0 or e_shnum == 0:
        raise ValueError(f"ELF contains no section headers: {path}")
    if e_shentsize < 40:
        raise ValueError(f"Invalid ELF32 section header size {e_shentsize}: {path}")
    table_end = e_shoff + e_shnum * e_shentsize
    if table_end > len(data):
        raise ValueError(f"ELF section header table truncated (end={table_end} > size={len(data)}): {path}")

    raw_shdrs: list[tuple[int, ...]] = [
        struct.unpack_from("<IIIIIIIIII", data, e_shoff + idx * e_shentsize)
        for idx in range(e_shnum)
    ]

    shstrtab = b""
    if 0 <= e_shstrndx < len(raw_shdrs):
        str_off = raw_shdrs[e_shstrndx][4]
        str_size = raw_shdrs[e_shstrndx][5]
        if str_off + str_size <= len(data):
            shstrtab = data[str_off : str_off + str_size]

    flash_bytes = 0
    ram_bytes = 0
    text_bytes = 0
    data_bytes = 0
    bss_bytes = 0
    sections: list[dict[str, Any]] = []

    for sh_name, sh_type, sh_flags, sh_addr, _sh_off, sh_size, *_rest in raw_shdrs:
        if not (sh_flags & SHF_ALLOC) or sh_size == 0:
            continue
        name = _read_cstr(shstrtab, sh_name)
        in_flash = sh_type not in (SHT_NULL, SHT_NOBITS)
        in_ram = bool(sh_flags & SHF_WRITE) and sh_type not in (
            SHT_INIT_ARRAY,
            SHT_FINI_ARRAY,
            SHT_PREINIT_ARRAY,
        )
        if in_flash:
            flash_bytes += sh_size
        if in_ram:
            ram_bytes += sh_size
        if in_flash and in_ram:
            data_bytes += sh_size
        elif in_flash:
            text_bytes += sh_size
        elif in_ram:
            bss_bytes += sh_size

        sections.append({
            "name": name,
            "addr": f"0x{sh_addr:08X}",
            "size": sh_size,
            "type": _SHT_NAMES.get(sh_type, f"0x{sh_type:X}"),
            "flags": _format_sh_flags(sh_flags),
            "in_flash": in_flash,
            "in_ram": in_ram,
        })

    return {
        "elf_path": str(path),
        "flash_bytes": flash_bytes,
        "ram_bytes": ram_bytes,
        "text_bytes": text_bytes,
        "data_bytes": data_bytes,
        "bss_bytes": bss_bytes,
        "sections": sections,
    }


def parse_stack_usage_dir(build_dir: str | Path) -> list[dict[str, Any]]:
    """Recursively parse all GCC -fstack-usage (*.su) files under build_dir, sorted by bytes desc."""
    root = Path(build_dir).resolve()
    if not root.is_dir():
        return []

    entries: list[dict[str, Any]] = []
    for su_file in sorted(root.rglob("*.su")):
        if not su_file.is_file():
            continue
        try:
            text = su_file.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or "\t" not in line:
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            loc_func, bytes_raw, qualifier = parts[0].strip(), parts[1].strip(), parts[2].strip()
            try:
                stack_bytes = int(bytes_raw)
            except ValueError:
                continue

            m_col = _SU_LOC_COL_RE.match(loc_func)
            if m_col:
                src_file, line_no, col_no, func_name = (
                    m_col.group(1),
                    int(m_col.group(2)),
                    int(m_col.group(3)),
                    m_col.group(4).strip(),
                )
            else:
                m_nocol = _SU_LOC_NOCOL_RE.match(loc_func)
                if m_nocol:
                    src_file, line_no, col_no, func_name = (
                        m_nocol.group(1),
                        int(m_nocol.group(2)),
                        0,
                        m_nocol.group(3).strip(),
                    )
                else:
                    src_file, line_no, col_no, func_name = "", 0, 0, loc_func

            entries.append({
                "file": src_file,
                "line": line_no,
                "col": col_no,
                "function": func_name,
                "bytes": stack_bytes,
                "qualifier": qualifier,
                "is_dynamic": "dynamic" in qualifier.lower(),
                "su_file": str(su_file),
            })

    entries.sort(key=lambda e: (-e["bytes"], e["function"], e["file"], e["line"]))
    return entries


_DEFAULT_DMA_SECTIONS = (".dma_buffer", ".bss.dma_buffer", ".RxDecripSection", ".TxDecripSection")


def _parse_int_addr(raw: str | int) -> int:
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    return int(s, 16) if s.lower().startswith("0x") else int(s, 10)


def _normalize_ranges(ranges: list[Any] | None) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for item in ranges or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((_parse_int_addr(item[0]), _parse_int_addr(item[1])))
        elif isinstance(item, dict) and "start" in item and "end" in item:
            out.append((_parse_int_addr(item["start"]), _parse_int_addr(item["end"])))
    return out


def default_dma_memory_rules(mcu: str | None) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """Return (allowed_ranges, forbidden_ranges) for DMA-accessible SRAM on supported STM32 families."""
    up = (mcu or "").strip().upper()
    if up.startswith("STM32F4"):
        return ([(0x20000000, 0x20030000)], [(0x10000000, 0x10010000)])
    if up.startswith("STM32H7"):
        return (
            [(0x24000000, 0x24080000), (0x30000000, 0x30048000), (0x38000000, 0x38010000)],
            [(0x20000000, 0x20020000)],
        )
    return ([], [])


def resolve_memory_budget(budget: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize memory_budget fields supporting both KB and byte-granularity keys."""
    if not budget:
        return {}
    flash_kb = budget.get("flash_kb")
    if flash_kb is None:
        raw_fb = budget.get("app_flash_bytes") or budget.get("flash_total_bytes")
        if raw_fb is not None:
            flash_kb = float(raw_fb) / 1024.0
    ram_kb = budget.get("ram_kb")
    if ram_kb is None:
        raw_rb = budget.get("sram_total_bytes") or budget.get("ram_total_bytes")
        if raw_rb is not None:
            ram_kb = float(raw_rb) / 1024.0
    max_stack = budget.get("max_func_stack_bytes")
    if max_stack is None:
        max_stack = budget.get("max_function_stack_bytes")

    return {
        "flash_kb": flash_kb,
        "ram_kb": ram_kb,
        "max_flash_pct": float(budget.get("max_flash_pct", 85.0)),
        "max_ram_pct": float(budget.get("max_ram_pct", 85.0)),
        "max_func_stack_bytes": int(max_stack) if max_stack is not None else 512,
        "dma_allowed_ranges": _normalize_ranges(budget.get("dma_allowed_ranges")),
        "dma_forbidden_ranges": _normalize_ranges(budget.get("dma_forbidden_ranges")),
        "dma_symbols": [str(s) for s in budget.get("dma_symbols", []) if str(s).strip()],
    }


def parse_map_file(map_path: str | Path) -> dict[str, Any]:
    """Parse GNU ld or Keil/ARMCLANG armlink .map files for section and symbol addresses."""
    path = Path(map_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Map file not found: {map_path}")

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    is_armlink = ("ARM Linker" in text) or ("Execution Region " in text) or ("Image Symbol Table" in text)

    sections: list[dict[str, Any]] = []
    symbols: dict[str, int] = {}

    if is_armlink:
        re_arm_sec = re.compile(
            r"^\s*(0x[0-9a-fA-F]+)\s+(?:0x[0-9a-fA-F]+|-)\s+(0x[0-9a-fA-F]+)\s+"
            r"(?:Code|Data|Zero|PAD)\s+\S+\s+\d+\s+(\S+)\s+"
        )
        re_arm_sym = re.compile(
            r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+(0x[0-9a-fA-F]+)\s+(?:Data|Number|ARM Code|Thumb Code)\b"
        )
        for raw in text.splitlines():
            m_sec = re_arm_sec.match(raw)
            if m_sec:
                addr = int(m_sec.group(1), 16)
                size = int(m_sec.group(2), 16)
                name = m_sec.group(3).strip()
                sections.append({"name": name, "addr": addr, "addr_hex": f"0x{addr:08X}", "size": size})
                continue
            m_sym = re_arm_sym.match(raw)
            if m_sym:
                symbols[m_sym.group(1)] = int(m_sym.group(2), 16)
        return {"format": "armlink", "map_path": str(path), "sections": sections, "symbols": symbols}

    re_gnu_sec_inline = re.compile(r"^\s*(\.[A-Za-z0-9_.$-]+)\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)")
    re_gnu_sec_name_only = re.compile(r"^\s*(\.[A-Za-z0-9_.$-]+)\s*$")
    re_gnu_sec_cont = re.compile(r"^\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\b")
    re_gnu_sym = re.compile(r"^\s+(0x[0-9a-fA-F]+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*$")

    pending_sec: str | None = None
    for raw in text.splitlines():
        if pending_sec is not None:
            m_cont = re_gnu_sec_cont.match(raw)
            if m_cont:
                addr = int(m_cont.group(1), 16)
                size = int(m_cont.group(2), 16)
                sections.append({"name": pending_sec, "addr": addr, "addr_hex": f"0x{addr:08X}", "size": size})
                pending_sec = None
                continue
            pending_sec = None

        m_in = re_gnu_sec_inline.match(raw)
        if m_in:
            addr = int(m_in.group(2), 16)
            size = int(m_in.group(3), 16)
            sections.append({"name": m_in.group(1), "addr": addr, "addr_hex": f"0x{addr:08X}", "size": size})
            continue

        m_only = re_gnu_sec_name_only.match(raw)
        if m_only:
            pending_sec = m_only.group(1)
            continue

        if "=" not in raw:
            m_sym = re_gnu_sym.match(raw)
            if m_sym:
                symbols[m_sym.group(2)] = int(m_sym.group(1), 16)

    return {"format": "gnu_ld", "map_path": str(path), "sections": sections, "symbols": symbols}


def _in_any_range(addr: int, ranges: list[tuple[int, int]]) -> bool:
    return any(lo <= addr < hi for lo, hi in ranges)


def audit_dma_placement(
    *,
    elf_sections: list[dict[str, Any]] | None = None,
    map_path: str | Path | None = None,
    mcu: str | None = None,
    dma_section_patterns: tuple[str, ...] | list[str] | None = None,
    dma_symbols: list[str] | None = None,
    allowed_ranges: list[tuple[int, int]] | None = None,
    forbidden_ranges: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Verify DMA buffers/descriptors reside in DMA-accessible SRAM and never in CCMRAM/DTCM."""
    def_allowed, def_forbidden = default_dma_memory_rules(mcu)
    eff_allowed = list(allowed_ranges) if allowed_ranges else def_allowed
    eff_forbidden = list(forbidden_ranges) if forbidden_ranges else def_forbidden
    patterns = tuple(dma_section_patterns or _DEFAULT_DMA_SECTIONS)

    checked_items: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    seen_items: set[tuple[str, int]] = set()

    def _check_entry(kind: str, name: str, addr: int, size: int) -> None:
        if (name, addr) in seen_items:
            return
        seen_items.add((name, addr))
        in_forbidden = _in_any_range(addr, eff_forbidden)
        outside_allowed = bool(eff_allowed) and (not _in_any_range(addr, eff_allowed))
        ok = (not in_forbidden) and (not outside_allowed)
        checked_items.append({
            "kind": kind,
            "name": name,
            "addr": f"0x{addr:08X}",
            "size": size,
            "passed": ok,
        })
        if not ok:
            reason = "falls inside forbidden non-DMA RAM (CCMRAM/DTCM)" if in_forbidden else "falls outside allowed DMA SRAM ranges"
            violations.append({
                "code": "DMA_MEM001",
                "level": "E",
                "item": name,
                "addr": f"0x{addr:08X}",
                "message": f"DMA {kind} '{name}' @ 0x{addr:08X} {reason}",
            })

    for sec in elf_sections or []:
        sname = str(sec.get("name") or "")
        ssize = int(sec.get("size") or 0)
        if ssize > 0 and any(pat.lower() in sname.lower() for pat in patterns):
            _check_entry("section", sname, _parse_int_addr(sec["addr"]), ssize)

    if map_path is not None:
        parsed_map = parse_map_file(map_path)
        for sec in parsed_map["sections"]:
            sname = str(sec["name"])
            ssize = int(sec["size"])
            if ssize > 0 and any(pat.lower() in sname.lower() for pat in patterns):
                _check_entry("section", sname, int(sec["addr"]), ssize)
        for sym in dma_symbols or []:
            if sym in parsed_map["symbols"]:
                _check_entry("symbol", sym, parsed_map["symbols"][sym], 0)

    return {
        "passed": len(violations) == 0,
        "mcu": mcu,
        "allowed_ranges": [[f"0x{a:08X}", f"0x{b:08X}"] for a, b in eff_allowed],
        "forbidden_ranges": [[f"0x{a:08X}", f"0x{b:08X}"] for a, b in eff_forbidden],
        "checked": checked_items,
        "violations": violations,
    }


def evaluate_size_gate(
    *,
    elf_path: str | Path | None = None,
    build_dir: str | Path | None = None,
    map_path: str | Path | None = None,
    mcu: str | None = None,
    flash_kb: float | None = None,
    ram_kb: float | None = None,
    max_flash_pct: float = 85.0,
    max_ram_pct: float = 85.0,
    max_func_stack: int = 512,
    forbid_dynamic_stack: bool = True,
    dma_allowed_ranges: list[Any] | None = None,
    dma_forbidden_ranges: list[Any] | None = None,
    dma_symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate Flash/RAM budget, GCC -fstack-usage bounds, and DMA memory placement."""
    violations: list[dict[str, Any]] = []
    flash_info: dict[str, Any] | None = None
    ram_info: dict[str, Any] | None = None
    sections: list[dict[str, Any]] = []

    if elf_path is not None:
        elf = parse_elf32_sizes(elf_path)
        sections = elf["sections"]
        flash_bytes = elf["flash_bytes"]
        ram_bytes = elf["ram_bytes"]

        flash_limit_bytes = int(round(flash_kb * 1024)) if flash_kb is not None and flash_kb > 0 else None
        ram_limit_bytes = int(round(ram_kb * 1024)) if ram_kb is not None and ram_kb > 0 else None
        flash_pct = round((flash_bytes / flash_limit_bytes) * 100.0, 2) if flash_limit_bytes else None
        ram_pct = round((ram_bytes / ram_limit_bytes) * 100.0, 2) if ram_limit_bytes else None

        flash_info = {
            "bytes": flash_bytes,
            "text_bytes": elf["text_bytes"],
            "data_bytes": elf["data_bytes"],
            "limit_kb": flash_kb,
            "limit_bytes": flash_limit_bytes,
            "used_pct": flash_pct,
            "max_pct": max_flash_pct,
        }
        ram_info = {
            "bytes": ram_bytes,
            "data_bytes": elf["data_bytes"],
            "bss_bytes": elf["bss_bytes"],
            "limit_kb": ram_kb,
            "limit_bytes": ram_limit_bytes,
            "used_pct": ram_pct,
            "max_pct": max_ram_pct,
        }

        if flash_pct is not None and flash_pct > max_flash_pct:
            violations.append({
                "code": "FLASH001",
                "level": "E",
                "message": (
                    f"Flash usage {flash_bytes} B ({flash_pct:.2f}% of {flash_kb} KB) "
                    f"exceeds limit {max_flash_pct:.1f}%"
                ),
            })
        if ram_pct is not None and ram_pct > max_ram_pct:
            violations.append({
                "code": "RAM001",
                "level": "E",
                "message": (
                    f"RAM usage {ram_bytes} B ({ram_pct:.2f}% of {ram_kb} KB) "
                    f"exceeds limit {max_ram_pct:.1f}%"
                ),
            })

    stack_entries = parse_stack_usage_dir(build_dir) if build_dir is not None else []
    for entry in stack_entries:
        if max_func_stack is not None and entry["bytes"] > max_func_stack:
            violations.append({
                "code": "STACK001",
                "level": "E",
                "function": entry["function"],
                "bytes": entry["bytes"],
                "file": entry["file"],
                "line": entry["line"],
                "message": (
                    f"Function '{entry['function']}' stack usage {entry['bytes']} B "
                    f"exceeds limit {max_func_stack} B"
                ),
            })
        if forbid_dynamic_stack and entry["is_dynamic"]:
            violations.append({
                "code": "STACK002",
                "level": "E",
                "function": entry["function"],
                "qualifier": entry["qualifier"],
                "file": entry["file"],
                "line": entry["line"],
                "message": (
                    f"Function '{entry['function']}' uses dynamic stack ({entry['qualifier']}); "
                    "VLA/alloca forbidden"
                ),
            })

    dma_audit: dict[str, Any] | None = None
    has_dma_sec = any(
        any(pat.lower() in str(sec.get("name") or "").lower() for pat in _DEFAULT_DMA_SECTIONS) and int(sec.get("size") or 0) > 0
        for sec in sections
    )
    if map_path is not None or dma_allowed_ranges or dma_forbidden_ranges or (mcu and has_dma_sec):
        dma_audit = audit_dma_placement(
            elf_sections=sections,
            map_path=map_path,
            mcu=mcu,
            dma_symbols=dma_symbols,
            allowed_ranges=_normalize_ranges(dma_allowed_ranges),
            forbidden_ranges=_normalize_ranges(dma_forbidden_ranges),
        )
        violations.extend(dma_audit["violations"])

    return {
        "passed": len(violations) == 0,
        "flash": flash_info,
        "ram": ram_info,
        "sections": sections,
        "stack_function_count": len(stack_entries),
        "stack_top10": stack_entries[:10],
        "dma_audit": dma_audit,
        "violations": violations,
    }
