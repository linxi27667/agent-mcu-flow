"""Zero-dependency ELF32/.map build-to-build footprint, symbol & GCC stack regression diff."""
from __future__ import annotations

import html
import re
import struct
from pathlib import Path
from typing import Any

from agent_mcu_flow.size_gate import (
    ELF_MAGIC,
    ELFCLASS32,
    ELFDATA2LSB,
    SHF_ALLOC,
    SHF_WRITE,
    SHT_FINI_ARRAY,
    SHT_INIT_ARRAY,
    SHT_NOBITS,
    SHT_NULL,
    SHT_PREINIT_ARRAY,
    parse_elf32_sizes,
    parse_stack_usage_dir,
)

SHT_SYMTAB = 2
SHT_STRTAB = 3

SHN_UNDEF = 0
SHN_LORESERVE = 0xFF00
SHN_ABS = 0xFFF1
SHN_COMMON = 0xFFF2

STT_NOTYPE = 0
STT_OBJECT = 1
STT_FUNC = 2
STT_SECTION = 3
STT_FILE = 4
STT_COMMON = 5

STB_LOCAL = 0
STB_GLOBAL = 1
STB_WEAK = 2

_SYM_TYPES = {
    STT_NOTYPE: "NOTYPE",
    STT_OBJECT: "OBJECT",
    STT_FUNC: "FUNC",
    STT_SECTION: "SECTION",
    STT_FILE: "FILE",
    STT_COMMON: "COMMON",
}

_SYM_BINDS = {
    STB_LOCAL: "LOCAL",
    STB_GLOBAL: "GLOBAL",
    STB_WEAK: "WEAK",
}

_ARM_MAPPING_SYM_RE = re.compile(r"^\$[atdx](?:\..*)?$")


def _read_cstr(table: bytes, offset: int) -> str:
    if offset < 0 or offset >= len(table):
        return ""
    end = table.find(b"\x00", offset)
    raw = table[offset:] if end == -1 else table[offset:end]
    return raw.decode("utf-8", errors="replace")


def _section_mem_class(sh_type: int, sh_flags: int) -> tuple[bool, bool]:
    in_flash = sh_type not in (SHT_NULL, SHT_NOBITS)
    in_ram = bool(sh_flags & SHF_WRITE) and sh_type not in (
        SHT_INIT_ARRAY,
        SHT_FINI_ARRAY,
        SHT_PREINIT_ARRAY,
    )
    return in_flash, in_ram


def parse_elf32_symbols(elf_path: str | Path) -> list[dict[str, Any]]:
    """Parse ELF32 little-endian SHT_SYMTAB symbols with sizes, sections, and Flash/RAM flags."""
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

    if e_shoff == 0 or e_shnum == 0 or e_shentsize < 40:
        return []
    if e_shoff + e_shnum * e_shentsize > len(data):
        raise ValueError(f"ELF section header table truncated: {path}")

    raw_shdrs: list[tuple[int, ...]] = [
        struct.unpack_from("<IIIIIIIIII", data, e_shoff + idx * e_shentsize)
        for idx in range(e_shnum)
    ]

    shstrtab = b""
    if 0 <= e_shstrndx < len(raw_shdrs):
        s_off, s_size = raw_shdrs[e_shstrndx][4], raw_shdrs[e_shstrndx][5]
        if s_off + s_size <= len(data):
            shstrtab = data[s_off : s_off + s_size]

    sec_meta: dict[int, dict[str, Any]] = {}
    for idx, (sh_name, sh_type, sh_flags, _sh_addr, _sh_off, _sh_size, *_rest) in enumerate(raw_shdrs):
        in_flash, in_ram = _section_mem_class(sh_type, sh_flags)
        sec_meta[idx] = {
            "name": _read_cstr(shstrtab, sh_name),
            "alloc": bool(sh_flags & SHF_ALLOC),
            "in_flash": in_flash,
            "in_ram": in_ram,
        }

    symbols: list[dict[str, Any]] = []
    for _sh_name, sh_type, _sh_flags, _sh_addr, sh_off, sh_size, sh_link, _sh_info, _sh_align, sh_entsize in raw_shdrs:
        if sh_type != SHT_SYMTAB or sh_size == 0:
            continue
        entsize = sh_entsize if sh_entsize >= 16 else 16
        if sh_off + sh_size > len(data):
            continue
        strtab = b""
        if 0 <= sh_link < len(raw_shdrs):
            st_off, st_size = raw_shdrs[sh_link][4], raw_shdrs[sh_link][5]
            if st_off + st_size <= len(data):
                strtab = data[st_off : st_off + st_size]

        count = sh_size // entsize
        for idx in range(count):
            off = sh_off + idx * entsize
            st_name, st_value, st_size, st_info, _st_other, st_shndx = struct.unpack_from("<IIIBBH", data, off)
            if st_size == 0 or st_shndx == SHN_UNDEF:
                continue
            sym_type = st_info & 0x0F
            sym_bind = (st_info >> 4) & 0x0F
            if sym_type in (STT_SECTION, STT_FILE):
                continue
            name = _read_cstr(strtab, st_name).strip()
            if not name or _ARM_MAPPING_SYM_RE.match(name):
                continue

            if st_shndx == SHN_COMMON:
                sec_name, in_flash, in_ram = ".common", False, True
            elif st_shndx >= SHN_LORESERVE:
                continue
            else:
                meta = sec_meta.get(st_shndx)
                if not meta or not meta["alloc"]:
                    continue
                sec_name = meta["name"]
                in_flash = meta["in_flash"]
                in_ram = meta["in_ram"]

            symbols.append({
                "name": name,
                "size": int(st_size),
                "addr": f"0x{st_value:08X}",
                "type": _SYM_TYPES.get(sym_type, f"0x{sym_type:X}"),
                "bind": _SYM_BINDS.get(sym_bind, f"0x{sym_bind:X}"),
                "section": sec_name,
                "in_flash": in_flash,
                "in_ram": in_ram,
            })

    symbols.sort(key=lambda s: (-s["size"], s["name"], s["section"]))
    return symbols


def _classify_map_section(name: str) -> tuple[bool, bool]:
    low = name.lower()
    if low.startswith((".bss", ".zi", ".noinit", ".common", "common", ".dma_buffer", ".rxdecrip", ".txdecrip")):
        return False, True
    if low.startswith((".data", ".rw", "rw_")):
        return True, True
    if low.startswith((".text", ".rodata", ".isr_vector", ".init", ".fini", ".arm.", ".const", "er_irom", "code")):
        return True, False
    return True, False


def _extract_gnu_symbol_from_subsec(subsec_name: str) -> tuple[str, str] | None:
    for prefix, parent, kind in (
        (".text.", ".text", "FUNC"),
        (".rodata.", ".rodata", "OBJECT"),
        (".data.", ".data", "OBJECT"),
        (".bss.", ".bss", "OBJECT"),
    ):
        if subsec_name.startswith(prefix) and len(subsec_name) > len(prefix):
            return subsec_name[len(prefix) :], f"{parent}|{kind}"
    return None


def parse_map_footprint(map_path: str | Path) -> dict[str, Any]:
    """Parse GNU ld or Keil/ARMCLANG armlink .map file into section totals and symbol sizes."""
    path = Path(map_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Map file not found: {map_path}")

    text = path.read_text(encoding="utf-8-sig", errors="replace")
    is_armlink = ("ARM Linker" in text) or ("Execution Region " in text) or ("Image Symbol Table" in text)

    sections_by_name: dict[str, dict[str, Any]] = {}
    symbols: list[dict[str, Any]] = []

    if is_armlink:
        re_arm_sec = re.compile(
            r"^\s*(0x[0-9a-fA-F]+)\s+(?:0x[0-9a-fA-F]+|-)\s+(0x[0-9a-fA-F]+)\s+"
            r"(Code|Data|Zero)\s+\S+\s+\d+\s+(\S+)\s+"
        )
        re_arm_sym = re.compile(
            r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+(0x[0-9a-fA-F]+)\s+(Thumb Code|ARM Code|Data)\s+(\d+)\s+(\S+)"
        )
        for raw in text.splitlines():
            m_sec = re_arm_sec.match(raw)
            if m_sec:
                addr = int(m_sec.group(1), 16)
                size = int(m_sec.group(2), 16)
                kind = m_sec.group(3)
                sec_name = m_sec.group(4).strip()
                in_flash = kind in ("Code", "Data")
                in_ram = kind in ("Data", "Zero")
                bucket = ".text" if kind == "Code" else (".data" if kind == "Data" else ".bss")
                cur = sections_by_name.setdefault(
                    bucket,
                    {"name": bucket, "addr": f"0x{addr:08X}", "size": 0, "in_flash": in_flash, "in_ram": in_ram},
                )
                cur["size"] += size
                if size > 0 and sec_name not in (".text", ".data", ".bss"):
                    symbols.append({
                        "name": sec_name,
                        "size": size,
                        "addr": f"0x{addr:08X}",
                        "type": "FUNC" if kind == "Code" else "OBJECT",
                        "bind": "GLOBAL",
                        "section": bucket,
                        "in_flash": in_flash,
                        "in_ram": in_ram,
                    })
                continue
            m_sym = re_arm_sym.match(raw)
            if m_sym:
                sym_name = m_sym.group(1)
                addr = int(m_sym.group(2), 16)
                kind = m_sym.group(3)
                size = int(m_sym.group(4))
                if size <= 0:
                    continue
                is_code = "Code" in kind
                in_flash = True if is_code else False
                in_ram = not is_code
                symbols.append({
                    "name": sym_name,
                    "size": size,
                    "addr": f"0x{addr:08X}",
                    "type": "FUNC" if is_code else "OBJECT",
                    "bind": "GLOBAL",
                    "section": ".text" if is_code else ".bss",
                    "in_flash": in_flash,
                    "in_ram": in_ram,
                })
    else:
        re_top_sec = re.compile(r"^(\.[A-Za-z0-9_.$-]+)\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\b")
        re_sub_inline = re.compile(r"^\s+(\.[A-Za-z0-9_.$-]+)\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+(\S+)")
        re_sub_name = re.compile(r"^\s+(\.[A-Za-z0-9_.$-]+)\s*$")
        re_sub_cont = re.compile(r"^\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+(\S+)")

        pending_sub: str | None = None
        for raw in text.splitlines():
            if pending_sub is not None:
                m_c = re_sub_cont.match(raw)
                if m_c:
                    addr = int(m_c.group(1), 16)
                    size = int(m_c.group(2), 16)
                    extracted = _extract_gnu_symbol_from_subsec(pending_sub)
                    if extracted and size > 0:
                        sym_name, meta_tag = extracted
                        parent_sec, sym_kind = meta_tag.split("|", 1)
                        in_f, in_r = _classify_map_section(parent_sec)
                        symbols.append({
                            "name": sym_name,
                            "size": size,
                            "addr": f"0x{addr:08X}",
                            "type": sym_kind,
                            "bind": "GLOBAL",
                            "section": parent_sec,
                            "in_flash": in_f,
                            "in_ram": in_r,
                        })
                    pending_sub = None
                    continue
                pending_sub = None

            m_top = re_top_sec.match(raw)
            if m_top:
                sec_name = m_top.group(1)
                addr = int(m_top.group(2), 16)
                size = int(m_top.group(3), 16)
                if size == 0 or sec_name.startswith((".debug", ".comment", ".ARM.attributes")):
                    continue
                in_f, in_r = _classify_map_section(sec_name)
                sections_by_name[sec_name] = {
                    "name": sec_name,
                    "addr": f"0x{addr:08X}",
                    "size": size,
                    "in_flash": in_f,
                    "in_ram": in_r,
                }
                continue

            m_sub = re_sub_inline.match(raw)
            if m_sub:
                sub_name = m_sub.group(1)
                addr = int(m_sub.group(2), 16)
                size = int(m_sub.group(3), 16)
                extracted = _extract_gnu_symbol_from_subsec(sub_name)
                if extracted and size > 0:
                    sym_name, meta_tag = extracted
                    parent_sec, sym_kind = meta_tag.split("|", 1)
                    in_f, in_r = _classify_map_section(parent_sec)
                    symbols.append({
                        "name": sym_name,
                        "size": size,
                        "addr": f"0x{addr:08X}",
                        "type": sym_kind,
                        "bind": "GLOBAL",
                        "section": parent_sec,
                        "in_flash": in_f,
                        "in_ram": in_r,
                    })
                continue

            m_sn = re_sub_name.match(raw)
            if m_sn and _extract_gnu_symbol_from_subsec(m_sn.group(1)):
                pending_sub = m_sn.group(1)

    sections = sorted(sections_by_name.values(), key=lambda s: s["name"])
    flash_bytes = sum(s["size"] for s in sections if s["in_flash"])
    ram_bytes = sum(s["size"] for s in sections if s["in_ram"])
    data_bytes = sum(s["size"] for s in sections if s["in_flash"] and s["in_ram"])
    text_bytes = sum(s["size"] for s in sections if s["in_flash"] and not s["in_ram"])
    bss_bytes = sum(s["size"] for s in sections if not s["in_flash"] and s["in_ram"])

    # Deduplicate armlink symbols by (name, section) keeping largest size
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for sym in symbols:
        key = (sym["name"], sym["section"])
        if key not in dedup or sym["size"] > dedup[key]["size"]:
            dedup[key] = sym

    return {
        "format": "armlink" if is_armlink else "gnu_ld",
        "map_path": str(path),
        "flash_bytes": flash_bytes,
        "ram_bytes": ram_bytes,
        "text_bytes": text_bytes,
        "data_bytes": data_bytes,
        "bss_bytes": bss_bytes,
        "sections": sections,
        "symbols": sorted(dedup.values(), key=lambda s: (-s["size"], s["name"])),
    }


def _index_symbols(symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    counts: dict[str, int] = {}
    for sym in symbols:
        counts[sym["name"]] = counts.get(sym["name"], 0) + 1
    indexed: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        key = sym["name"] if counts[sym["name"]] == 1 else f"{sym['name']} ({sym['section']})"
        if key in indexed:
            indexed[key] = {**indexed[key], "size": indexed[key]["size"] + sym["size"]}
        else:
            indexed[key] = dict(sym)
    return indexed


def _delta_pct(base_val: int, head_val: int) -> float | None:
    if base_val == 0:
        return 0.0 if head_val == 0 else None
    return round(((head_val - base_val) / base_val) * 100.0, 2)


def _load_build_footprint(
    elf_path: str | Path | None,
    map_path: str | Path | None,
) -> dict[str, Any]:
    if elf_path is not None:
        elf = parse_elf32_sizes(elf_path)
        syms = parse_elf32_symbols(elf_path)
        sym_source = "elf_symtab"
        if not syms and map_path is not None:
            mp = parse_map_footprint(map_path)
            syms = mp["symbols"]
            sym_source = f"map:{mp['format']}"
        return {
            "source": str(Path(elf_path).resolve()),
            "source_kind": "elf32",
            "symbol_source": sym_source if syms else "none",
            "flash_bytes": elf["flash_bytes"],
            "ram_bytes": elf["ram_bytes"],
            "text_bytes": elf["text_bytes"],
            "data_bytes": elf["data_bytes"],
            "bss_bytes": elf["bss_bytes"],
            "sections": elf["sections"],
            "symbols": syms,
        }
    if map_path is not None:
        mp = parse_map_footprint(map_path)
        return {
            "source": mp["map_path"],
            "source_kind": f"map:{mp['format']}",
            "symbol_source": f"map:{mp['format']}" if mp["symbols"] else "none",
            "flash_bytes": mp["flash_bytes"],
            "ram_bytes": mp["ram_bytes"],
            "text_bytes": mp["text_bytes"],
            "data_bytes": mp["data_bytes"],
            "bss_bytes": mp["bss_bytes"],
            "sections": mp["sections"],
            "symbols": mp["symbols"],
        }
    raise ValueError("Provide either an ELF file or a linker .map file for each build")


def _index_stack_entries(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    counts: dict[str, int] = {}
    for entry in entries:
        fn = entry["function"]
        counts[fn] = counts.get(fn, 0) + 1
    out: dict[str, dict[str, Any]] = {}
    for entry in entries:
        fn = entry["function"]
        key = fn if counts[fn] == 1 else f"{entry['file']}:{fn}"
        if key not in out or entry["bytes"] > out[key]["bytes"]:
            out[key] = entry
    return out


def diff_elf_builds(
    *,
    base_elf: str | Path | None = None,
    head_elf: str | Path | None = None,
    base_map: str | Path | None = None,
    head_map: str | Path | None = None,
    base_build_dir: str | Path | None = None,
    head_build_dir: str | Path | None = None,
    max_flash_delta_bytes: int | None = None,
    max_ram_delta_bytes: int | None = None,
    max_stack_delta_bytes: int | None = None,
    max_symbol_delta_bytes: int | None = None,
    max_func_stack_bytes: int | None = None,
    forbid_new_dynamic_stack: bool = True,
    top_n: int = 15,
) -> dict[str, Any]:
    """Compare two firmware builds (ELF32 and/or .map + optional .su stack directories) and gate regressions."""
    has_binary_pair = (base_elf is not None or base_map is not None) and (head_elf is not None or head_map is not None)
    has_stack_pair = base_build_dir is not None and head_build_dir is not None
    if not has_binary_pair and not has_stack_pair:
        raise ValueError(
            "Provide a base/head pair of ELF files (--base-elf/--head-elf), "
            "map files (--base-map/--head-map), or stack build dirs (--base-build-dir/--head-build-dir)."
        )

    violations: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    section_diffs: list[dict[str, Any]] = []
    symbol_report: dict[str, Any] = {
        "source": "none",
        "base_count": 0,
        "head_count": 0,
        "top_grown": [],
        "top_shrunk": [],
        "added": [],
        "removed": [],
    }
    sources: dict[str, Any] = {}

    if has_binary_pair:
        base_fp = _load_build_footprint(base_elf, base_map)
        head_fp = _load_build_footprint(head_elf, head_map)
        sources = {
            "base": base_fp["source"],
            "base_kind": base_fp["source_kind"],
            "head": head_fp["source"],
            "head_kind": head_fp["source_kind"],
        }

        def _metric(key: str) -> dict[str, Any]:
            b = int(base_fp[key])
            h = int(head_fp[key])
            return {
                "base_bytes": b,
                "head_bytes": h,
                "delta_bytes": h - b,
                "delta_pct": _delta_pct(b, h),
            }

        summary = {
            "flash": _metric("flash_bytes"),
            "ram": _metric("ram_bytes"),
            "text": _metric("text_bytes"),
            "data": _metric("data_bytes"),
            "bss": _metric("bss_bytes"),
        }

        if max_flash_delta_bytes is not None and summary["flash"]["delta_bytes"] > max_flash_delta_bytes:
            violations.append({
                "code": "DIFF_FLASH001",
                "level": "E",
                "delta_bytes": summary["flash"]["delta_bytes"],
                "limit_bytes": max_flash_delta_bytes,
                "message": (
                    f"Flash grew by +{summary['flash']['delta_bytes']} B "
                    f"({summary['flash']['base_bytes']} -> {summary['flash']['head_bytes']} B), "
                    f"exceeding regression budget +{max_flash_delta_bytes} B"
                ),
            })

        if max_ram_delta_bytes is not None and summary["ram"]["delta_bytes"] > max_ram_delta_bytes:
            violations.append({
                "code": "DIFF_RAM001",
                "level": "E",
                "delta_bytes": summary["ram"]["delta_bytes"],
                "limit_bytes": max_ram_delta_bytes,
                "message": (
                    f"RAM grew by +{summary['ram']['delta_bytes']} B "
                    f"({summary['ram']['base_bytes']} -> {summary['ram']['head_bytes']} B), "
                    f"exceeding regression budget +{max_ram_delta_bytes} B"
                ),
            })

        base_secs = {s["name"]: s for s in base_fp["sections"]}
        head_secs = {s["name"]: s for s in head_fp["sections"]}
        for sname in sorted(set(base_secs) | set(head_secs)):
            bs = base_secs.get(sname)
            hs = head_secs.get(sname)
            b_sz = int(bs["size"]) if bs else 0
            h_sz = int(hs["size"]) if hs else 0
            delta = h_sz - b_sz
            if bs is None:
                status = "added"
            elif hs is None:
                status = "removed"
            elif delta > 0:
                status = "grown"
            elif delta < 0:
                status = "shrunk"
            else:
                status = "unchanged"
            ref = hs or bs
            section_diffs.append({
                "name": sname,
                "base_bytes": b_sz,
                "head_bytes": h_sz,
                "delta_bytes": delta,
                "in_flash": bool(ref["in_flash"]),
                "in_ram": bool(ref["in_ram"]),
                "status": status,
            })
        section_diffs.sort(key=lambda s: (-abs(s["delta_bytes"]), s["name"]))

        base_syms = _index_symbols(base_fp["symbols"])
        head_syms = _index_symbols(head_fp["symbols"])
        all_sym_diffs: list[dict[str, Any]] = []
        added_syms: list[dict[str, Any]] = []
        removed_syms: list[dict[str, Any]] = []

        for key in sorted(set(base_syms) | set(head_syms)):
            bs = base_syms.get(key)
            hs = head_syms.get(key)
            b_sz = int(bs["size"]) if bs else 0
            h_sz = int(hs["size"]) if hs else 0
            delta = h_sz - b_sz
            if delta == 0:
                continue
            ref = hs or bs
            item = {
                "symbol": key,
                "name": ref["name"],
                "type": ref["type"],
                "section": ref["section"],
                "in_flash": bool(ref["in_flash"]),
                "in_ram": bool(ref["in_ram"]),
                "base_bytes": b_sz,
                "head_bytes": h_sz,
                "delta_bytes": delta,
                "status": "added" if bs is None else ("removed" if hs is None else ("grown" if delta > 0 else "shrunk")),
            }
            all_sym_diffs.append(item)
            if bs is None:
                added_syms.append(item)
            elif hs is None:
                removed_syms.append(item)

            if max_symbol_delta_bytes is not None and delta > max_symbol_delta_bytes:
                violations.append({
                    "code": "DIFF_SYM001",
                    "level": "E",
                    "symbol": key,
                    "delta_bytes": delta,
                    "limit_bytes": max_symbol_delta_bytes,
                    "message": (
                        f"Symbol '{key}' ({ref['section']}) grew by +{delta} B "
                        f"({b_sz} -> {h_sz} B), exceeding per-symbol cap +{max_symbol_delta_bytes} B"
                    ),
                })

        grown = sorted((s for s in all_sym_diffs if s["delta_bytes"] > 0), key=lambda s: (-s["delta_bytes"], s["symbol"]))
        shrunk = sorted((s for s in all_sym_diffs if s["delta_bytes"] < 0), key=lambda s: (s["delta_bytes"], s["symbol"]))
        added_syms.sort(key=lambda s: (-s["head_bytes"], s["symbol"]))
        removed_syms.sort(key=lambda s: (-s["base_bytes"], s["symbol"]))

        symbol_report = {
            "source": head_fp["symbol_source"] if head_fp["symbol_source"] != "none" else base_fp["symbol_source"],
            "base_count": len(base_syms),
            "head_count": len(head_syms),
            "top_grown": grown[:top_n],
            "top_shrunk": shrunk[:top_n],
            "added": added_syms[:top_n],
            "removed": removed_syms[:top_n],
        }

    stack_report: dict[str, Any] | None = None
    if has_stack_pair:
        base_su = parse_stack_usage_dir(base_build_dir)
        head_su = parse_stack_usage_dir(head_build_dir)
        b_idx = _index_stack_entries(base_su)
        h_idx = _index_stack_entries(head_su)

        regressed: list[dict[str, Any]] = []
        improved: list[dict[str, Any]] = []
        added_fn: list[dict[str, Any]] = []
        removed_fn: list[dict[str, Any]] = []
        new_dynamic: list[dict[str, Any]] = []

        for key in sorted(set(b_idx) | set(h_idx)):
            be = b_idx.get(key)
            he = h_idx.get(key)
            b_sz = int(be["bytes"]) if be else 0
            h_sz = int(he["bytes"]) if he else 0
            delta = h_sz - b_sz
            ref = he or be

            if he is not None and he["is_dynamic"] and (be is None or not be["is_dynamic"]):
                new_dynamic.append({
                    "function": key,
                    "file": he["file"],
                    "line": he["line"],
                    "head_bytes": h_sz,
                    "qualifier": he["qualifier"],
                })
                if forbid_new_dynamic_stack:
                    violations.append({
                        "code": "DIFF_STACK002",
                        "level": "E",
                        "function": key,
                        "qualifier": he["qualifier"],
                        "message": f"Function '{key}' introduced dynamic stack usage ({he['qualifier']})",
                    })

            if he is not None and max_func_stack_bytes is not None and h_sz > max_func_stack_bytes:
                violations.append({
                    "code": "DIFF_STACK003",
                    "level": "E",
                    "function": key,
                    "head_bytes": h_sz,
                    "limit_bytes": max_func_stack_bytes,
                    "message": (
                        f"Function '{key}' stack usage {h_sz} B exceeds absolute limit {max_func_stack_bytes} B"
                    ),
                })

            if delta == 0:
                continue
            item = {
                "function": key,
                "file": ref["file"],
                "line": ref["line"],
                "base_bytes": b_sz,
                "head_bytes": h_sz,
                "delta_bytes": delta,
                "qualifier": ref["qualifier"],
            }
            if be is None:
                added_fn.append(item)
            elif he is None:
                removed_fn.append(item)
            if delta > 0:
                regressed.append(item)
                if max_stack_delta_bytes is not None and delta > max_stack_delta_bytes:
                    violations.append({
                        "code": "DIFF_STACK001",
                        "level": "E",
                        "function": key,
                        "base_bytes": b_sz,
                        "head_bytes": h_sz,
                        "delta_bytes": delta,
                        "limit_bytes": max_stack_delta_bytes,
                        "message": (
                            f"Function '{key}' stack grew by +{delta} B ({b_sz} -> {h_sz} B), "
                            f"exceeding regression limit +{max_stack_delta_bytes} B"
                        ),
                    })
            elif delta < 0:
                improved.append(item)

        regressed.sort(key=lambda x: (-x["delta_bytes"], -x["head_bytes"], x["function"]))
        improved.sort(key=lambda x: (x["delta_bytes"], x["function"]))
        added_fn.sort(key=lambda x: (-x["head_bytes"], x["function"]))
        removed_fn.sort(key=lambda x: (-x["base_bytes"], x["function"]))

        max_base = max((e["bytes"] for e in base_su), default=0)
        max_head = max((e["bytes"] for e in head_su), default=0)
        max_delta = max((r["delta_bytes"] for r in regressed), default=0)

        stack_report = {
            "base_function_count": len(b_idx),
            "head_function_count": len(h_idx),
            "max_base_bytes": max_base,
            "max_head_bytes": max_head,
            "max_delta_bytes": max_delta,
            "regressed": regressed[:top_n],
            "improved": improved[:top_n],
            "added": added_fn[:top_n],
            "removed": removed_fn[:top_n],
            "new_dynamic": new_dynamic,
        }

    return {
        "passed": len(violations) == 0,
        "sources": sources,
        "summary": summary,
        "sections": section_diffs,
        "symbols": symbol_report,
        "stack": stack_report,
        "thresholds": {
            "max_flash_delta_bytes": max_flash_delta_bytes,
            "max_ram_delta_bytes": max_ram_delta_bytes,
            "max_stack_delta_bytes": max_stack_delta_bytes,
            "max_symbol_delta_bytes": max_symbol_delta_bytes,
            "max_func_stack_bytes": max_func_stack_bytes,
            "forbid_new_dynamic_stack": forbid_new_dynamic_stack,
        },
        "violations": violations,
    }


def render_elf_diff_markdown(report: dict[str, Any]) -> str:
    """Render an elf-diff report as a concise Markdown summary suitable for PR comments."""
    verdict = "PASS" if report.get("passed") else "FAIL"
    lines = [f"# Firmware Footprint & Stack Regression Diff ({verdict})", ""]

    summary = report.get("summary")
    if summary:
        lines.extend([
            "## Memory Footprint Delta",
            "",
            "| Region | Base (B) | Head (B) | Delta (B) | Delta (%) |",
            "| --- | ---: | ---: | ---: | ---: |",
        ])
        for key, label in (("flash", "Flash"), ("ram", "RAM"), ("text", ".text"), ("data", ".data"), ("bss", ".bss")):
            m = summary[key]
            sign = "+" if m["delta_bytes"] > 0 else ""
            pct = f"{sign}{m['delta_pct']:.2f}%" if m["delta_pct"] is not None else "n/a"
            lines.append(f"| {label} | {m['base_bytes']} | {m['head_bytes']} | {sign}{m['delta_bytes']} | {pct} |")
        lines.append("")

    top_grown = (report.get("symbols") or {}).get("top_grown") or []
    if top_grown:
        lines.extend([
            "## Top Grown Symbols",
            "",
            "| Symbol | Type | Section | Base (B) | Head (B) | Delta (B) |",
            "| --- | --- | --- | ---: | ---: | ---: |",
        ])
        for sym in top_grown[:10]:
            lines.append(
                f"| `{sym['symbol']}` | {sym['type']} | `{sym['section']}` | "
                f"{sym['base_bytes']} | {sym['head_bytes']} | +{sym['delta_bytes']} |"
            )
        lines.append("")

    stack = report.get("stack")
    if stack and stack.get("regressed"):
        lines.extend([
            "## Stack Regressions (`-fstack-usage`)",
            "",
            "| Function | Base (B) | Head (B) | Delta (B) | Qualifier |",
            "| --- | ---: | ---: | ---: | --- |",
        ])
        for fn in stack["regressed"][:10]:
            lines.append(
                f"| `{fn['function']}` | {fn['base_bytes']} | {fn['head_bytes']} | "
                f"+{fn['delta_bytes']} | {fn['qualifier']} |"
            )
        lines.append("")

    violations = report.get("violations") or []
    if violations:
        lines.extend(["## Budget Violations", ""])
        for v in violations:
            lines.append(f"- **[{v['code']}]** {v['message']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _escape_safe(text: Any) -> str:
    raw = str(text or "")
    return html.escape(raw.replace("https://", "hxxps://").replace("http://", "hxxp://"), quote=True)


def _render_region_delta_svg(summary: dict[str, Any] | None) -> str:
    if not summary:
        return (
            '<svg viewBox="0 0 680 64" width="100%" height="64" xmlns="http://www.w3.org/2000/svg" '
            'role="img" aria-label="Memory Delta Chart">'
            '<rect width="680" height="64" rx="8" fill="#f8fafc" stroke="#e2e8f0"/>'
            '<text x="16" y="37" fill="#64748b" font-size="12" font-family="system-ui,sans-serif">'
            "Stack-only diff mode (no ELF/.map region summary).</text></svg>"
        )

    rows = [
        ("Flash", summary["flash"]),
        ("RAM", summary["ram"]),
        (".text", summary["text"]),
        (".data", summary["data"]),
        (".bss", summary["bss"]),
    ]
    w = 680
    row_h = 32
    pad_l, pad_r, pad_t = 90, 140, 26
    h = pad_t + len(rows) * row_h + 16
    plot_w = w - pad_l - pad_r
    mid_x = pad_l + plot_w / 2.0
    max_abs = max((abs(int(m["delta_bytes"])) for _, m in rows), default=1) or 1

    parts = [
        f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" xmlns="http://www.w3.org/2000/svg" '
        'role="img" aria-label="Firmware Memory Region Delta Chart">',
        f'<rect width="{w}" height="{h}" rx="8" fill="#f8fafc" stroke="#e2e8f0"/>',
        '<text x="16" y="18" fill="#334155" font-size="11" font-weight="700" font-family="ui-monospace,monospace">'
        "FOOTPRINT DELTA BY MEMORY REGION (BYTES)</text>",
        f'<line x1="{mid_x:.1f}" y1="{pad_t}" x2="{mid_x:.1f}" y2="{h - 10}" stroke="#94a3b8" stroke-dasharray="3,3"/>',
    ]
    for idx, (label, m) in enumerate(rows):
        y = pad_t + idx * row_h + 5
        delta = int(m["delta_bytes"])
        half_w = plot_w / 2.0 - 6.0
        bw = (abs(delta) / max_abs) * half_w if delta != 0 else 2.0
        if delta > 0:
            bx = mid_x
            fill = "#dc2626"
        elif delta < 0:
            bx = mid_x - bw
            fill = "#0f766e"
        else:
            bx = mid_x - 1.0
            fill = "#94a3b8"
        sign = "+" if delta > 0 else ""
        pct = f" ({sign}{m['delta_pct']:.1f}%)" if m.get("delta_pct") is not None else ""
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 14}" text-anchor="end" fill="#0f172a" font-size="12" '
            f'font-weight="600" font-family="ui-monospace,monospace">{_escape_safe(label)}</text>'
        )
        parts.append(f'<rect x="{bx:.1f}" y="{y + 1}" width="{max(2.0, bw):.1f}" height="18" rx="3" fill="{fill}" opacity="0.9"/>')
        parts.append(
            f'<text x="{pad_l + plot_w + 10}" y="{y + 14}" fill="#334155" font-size="11" '
            f'font-family="ui-monospace,monospace">{sign}{delta:,} B{pct}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def render_elf_diff_html(
    report: dict[str, Any],
    *,
    svd_diff: dict[str, Any] | None = None,
    title: str | None = None,
) -> str:
    """Render an offline zero-CDN single-file HTML+SVG firmware footprint & regression report."""
    passed = bool(report.get("passed"))
    verdict = "PASS" if passed else "FAIL"
    badge_bg = "#dcfce7" if passed else "#fee2e2"
    badge_fg = "#166534" if passed else "#991b1b"
    page_title = title or f"Firmware Footprint & Stack Regression Report ({verdict})"
    summary = report.get("summary")
    stack = report.get("stack")
    violations = report.get("violations") or []
    chart_svg = _render_region_delta_svg(summary)

    def _fmt_delta(val: int | None) -> str:
        if val is None:
            return "n/a"
        return f"{val:+,} B"

    flash_d = summary["flash"]["delta_bytes"] if summary else None
    ram_d = summary["ram"]["delta_bytes"] if summary else None
    stack_d = stack["max_delta_bytes"] if stack else None

    sec_rows = ""
    for sec in report.get("sections") or []:
        sec_rows += (
            f"<tr><td class='mono'>{_escape_safe(sec['name'])}</td>"
            f"<td>{_escape_safe(sec['status'])}</td>"
            f"<td class='mono'>{sec['base_bytes']:,}</td>"
            f"<td class='mono'>{sec['head_bytes']:,}</td>"
            f"<td class='mono {'bad' if sec['delta_bytes'] > 0 else ('good' if sec['delta_bytes'] < 0 else '')}'>"
            f"{sec['delta_bytes']:+,}</td></tr>"
        )

    sym_rows = ""
    for sym in (report.get("symbols") or {}).get("top_grown") or []:
        sym_rows += (
            f"<tr><td class='mono'>{_escape_safe(sym['symbol'])}</td>"
            f"<td>{_escape_safe(sym['type'])}</td>"
            f"<td class='mono'>{_escape_safe(sym['section'])}</td>"
            f"<td class='mono'>{sym['base_bytes']:,}</td>"
            f"<td class='mono'>{sym['head_bytes']:,}</td>"
            f"<td class='mono bad'>+{sym['delta_bytes']:,}</td></tr>"
        )

    stack_rows = ""
    if stack:
        for fn in stack.get("regressed") or []:
            stack_rows += (
                f"<tr><td class='mono'>{_escape_safe(fn['function'])}</td>"
                f"<td class='mono'>{fn['base_bytes']:,}</td>"
                f"<td class='mono'>{fn['head_bytes']:,}</td>"
                f"<td class='mono bad'>+{fn['delta_bytes']:,}</td>"
                f"<td>{_escape_safe(fn['qualifier'])}</td></tr>"
            )

    viol_html = "".join(
        f"<div class='viol'><strong class='mono'>[{_escape_safe(v['code'])}]</strong> {_escape_safe(v['message'])}</div>"
        for v in violations
    ) or "<p class='muted'>All configured Flash/RAM/Symbol/Stack CI gates passed.</p>"

    svd_block = ""
    if svd_diff:
        ss = svd_diff.get("summary") or {}
        d_items = "".join(
            f"<li><strong class='mono'>[{_escape_safe(d['severity'].upper())}] {_escape_safe(d['register'])}</strong>: {_escape_safe(d['summary'])}</li>"
            for d in (svd_diff.get("diagnostics") or [])[:12]
        )
        svd_block = (
            "<section class='card'>"
            f"<h2>Attached CMSIS-SVD Snapshot Diff ({_escape_safe(svd_diff.get('device', ''))})</h2>"
            f"<p class='muted'>Compared {ss.get('total_registers_compared', 0)} registers &middot; "
            f"{ss.get('changed_registers', 0)} changed &middot; {ss.get('total_changed_fields', 0)} changed bitfields &middot; "
            f"{ss.get('critical_diagnostics', 0)} critical Bring-up hints.</p>"
            + (f"<ul style='margin:10px 0 0 18px;font-size:13px;'>{d_items}</ul>" if d_items else "")
            + "</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{_escape_safe(page_title)}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: "Segoe UI", system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; line-height: 1.5; padding: 24px 16px 48px; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
    .hero {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
    h1 {{ font-size: 20px; font-weight: 700; }}
    h2 {{ font-size: 15px; font-weight: 700; margin-bottom: 12px; color: #1e293b; }}
    .sub {{ font-size: 13px; color: #475569; margin-top: 4px; }}
    .badge {{ padding: 6px 14px; border-radius: 999px; font-size: 12px; font-weight: 700; background: {badge_bg}; color: {badge_fg}; }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }}
    .kpi {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; }}
    .kpi-lbl {{ font-size: 11.5px; color: #64748b; text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-val {{ font-size: 21px; font-weight: 700; margin-top: 4px; font-family: ui-monospace, Consolas, monospace; }}
    .card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 18px; }}
    .mono {{ font-family: ui-monospace, Consolas, monospace; }}
    .muted {{ color: #64748b; font-size: 13px; }}
    .viol {{ background: #fef2f2; border-left: 4px solid #dc2626; padding: 9px 12px; border-radius: 6px; margin-bottom: 8px; font-size: 13px; color: #7f1d1d; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 7px 10px; border-bottom: 1px solid #e2e8f0; }}
    th {{ background: #f1f5f9; color: #334155; font-weight: 600; }}
    .good {{ color: #0f766e; font-weight: 600; }}
    .bad {{ color: #b91c1c; font-weight: 600; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="hero">
      <div>
        <h1>{_escape_safe(page_title)}</h1>
        <div class="sub">Zero-CDN Offline Firmware Health &amp; Build-to-Build Audit Report</div>
      </div>
      <span class="badge">{verdict}</span>
    </header>
    <div class="kpis">
      <div class="kpi"><div class="kpi-lbl">Flash Delta</div><div class="kpi-val">{_fmt_delta(flash_d)}</div></div>
      <div class="kpi"><div class="kpi-lbl">RAM Delta</div><div class="kpi-val">{_fmt_delta(ram_d)}</div></div>
      <div class="kpi"><div class="kpi-lbl">Max Stack Delta</div><div class="kpi-val">{_fmt_delta(stack_d)}</div></div>
      <div class="kpi"><div class="kpi-lbl">CI Violations</div><div class="kpi-val">{len(violations)}</div></div>
    </div>
    <section class="card">
      <h2>Memory Footprint Delta Chart</h2>
      {chart_svg}
    </section>
    <section class="card">
      <h2>CI Budget Gate Verdict</h2>
      {viol_html}
    </section>
    <section class="card">
      <h2>Top Grown Symbols</h2>
      {f"<table><thead><tr><th>Symbol</th><th>Type</th><th>Section</th><th>Base (B)</th><th>Head (B)</th><th>Delta (B)</th></tr></thead><tbody>{sym_rows}</tbody></table>" if sym_rows else "<p class='muted'>No grown symbols detected.</p>"}
    </section>
    <section class="card">
      <h2>Section Footprint Breakdown</h2>
      {f"<table><thead><tr><th>Section</th><th>Status</th><th>Base (B)</th><th>Head (B)</th><th>Delta (B)</th></tr></thead><tbody>{sec_rows}</tbody></table>" if sec_rows else "<p class='muted'>No section diff entries.</p>"}
    </section>
    <section class="card">
      <h2>Function Stack Regressions (-fstack-usage)</h2>
      {f"<table><thead><tr><th>Function</th><th>Base (B)</th><th>Head (B)</th><th>Delta (B)</th><th>Qualifier</th></tr></thead><tbody>{stack_rows}</tbody></table>" if stack_rows else "<p class='muted'>No stack regressions detected.</p>"}
    </section>
    {svd_block}
  </div>
</body>
</html>
"""
