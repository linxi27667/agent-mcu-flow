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


def evaluate_size_gate(
    *,
    elf_path: str | Path | None = None,
    build_dir: str | Path | None = None,
    flash_kb: float | None = None,
    ram_kb: float | None = None,
    max_flash_pct: float = 85.0,
    max_ram_pct: float = 85.0,
    max_func_stack: int = 512,
    forbid_dynamic_stack: bool = True,
) -> dict[str, Any]:
    """Evaluate Flash/RAM budget and GCC -fstack-usage bounds against configured thresholds."""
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

    return {
        "passed": len(violations) == 0,
        "flash": flash_info,
        "ram": ram_info,
        "sections": sections,
        "stack_function_count": len(stack_entries),
        "stack_top10": stack_entries[:10],
        "violations": violations,
    }
