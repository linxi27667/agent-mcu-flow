"""Single-source dual-build synchronizer (Keil5 AC6 + CMake ARM-GCC), multi-variant generator & Keil runner."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from agent_mcu_flow.cubemx import audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.env_detect import detect_environment


def _set_or_create_text(parent: ET.Element, tag: str, text: str) -> ET.Element:
    elem = parent.find(tag)
    if elem is None:
        elem = ET.SubElement(parent, tag)
    elem.text = text
    return elem


def _normalize_from_mdk(raw_path: str) -> str:
    p = raw_path.replace("\\", "/").strip()
    if p.startswith("../"):
        return p[3:]
    return f"MDK-ARM/{p}"


def _to_mdk_rel(app_rel_path: str) -> str:
    clean = app_rel_path.replace("\\", "/").lstrip("/")
    return "..\\" + clean.replace("/", "\\")


def _discover_uvprojx(app_dir: Path, explicit: str | Path | None) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_absolute() else (app_dir / p)
    mdk = app_dir / "MDK-ARM"
    if mdk.is_dir():
        hits = sorted(mdk.glob("*.uvprojx"))
        if hits:
            return hits[0]
    hits = sorted(app_dir.glob("*.uvprojx"))
    return hits[0] if hits else None


def _discover_ioc(app_dir: Path, explicit: str | Path | None) -> Path | None:
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_absolute() else (app_dir / p)
    hits = sorted(app_dir.glob("*.ioc"))
    return hits[0] if hits else None


def sync_uvprojx(uvprojx_path: Path, sources_cfg: dict[str, Any], app_dir: Path) -> dict[str, Any]:
    """Idempotently update Keil5 .uvprojx to AC6 C11 + MicroLIB + build_sources.json User/* groups."""
    tree = ET.parse(uvprojx_path)
    root = tree.getroot()
    target = root.find(".//Targets/Target")
    if target is None:
        raise RuntimeError(f"Invalid uvprojx XML (missing Target): {uvprojx_path}")

    # 1. Enforce Arm Compiler 6 (ARMCLANG)
    uac6 = target.find("uAC6")
    if uac6 is None:
        uac6 = ET.Element("uAC6")
        children = list(target)
        insert_idx = 0
        for idx, ch in enumerate(children):
            if ch.tag == "ToolsetNumber":
                insert_idx = idx + 1
                break
        target.insert(insert_idx, uac6)
    uac6.text = "1"

    # 2. Enforce C11 + MicroLIB + optional scatter file
    cads = target.find(".//TargetArmAds/Cads")
    if cads is None:
        raise RuntimeError("Missing TargetArmAds/Cads in uvprojx")
    _set_or_create_text(cads, "v6Lang", "5")
    _set_or_create_text(cads, "v6LangP", "3")
    _set_or_create_text(cads, "uC99", "1")
    _set_or_create_text(cads, "uGnu", "0")
    _set_or_create_text(cads, "v6WtE", "0")

    tad = target.find(".//TargetArmAds/ArmAdsMisc")
    if tad is not None:
        _set_or_create_text(tad, "useUlib", "1")

    scatter_cfg = str(sources_cfg.get("scatter_file") or "").strip()
    if not scatter_cfg:
        default_sct = uvprojx_path.with_suffix(".sct")
        if default_sct.is_file():
            scatter_cfg = f".\\{default_sct.name}"
    ldads = target.find(".//TargetArmAds/LDads")
    if ldads is not None and scatter_cfg:
        _set_or_create_text(ldads, "umfTarg", "0")
        _set_or_create_text(ldads, "ScatterFile", scatter_cfg)
        _set_or_create_text(ldads, "Misc", "--diag_suppress=L6314W")

    vc = cads.find("VariousControls")
    if vc is None:
        raise RuntimeError("Missing Cads/VariousControls in uvprojx")
    raw_defines = (vc.findtext("Define") or "").strip()
    defines = [d.strip() for d in raw_defines.split(",") if d.strip()]

    port_override = str(sources_cfg.get("freertos_port_override") or "cmake/freertos_port_gcc/port.c").strip()
    port_inc_override = str(sources_cfg.get("freertos_port_include") or "cmake/freertos_port_gcc").strip()
    has_port_override = (app_dir / port_override).is_file()

    user_include_dirs = [str(x).replace("\\", "/") for x in sources_cfg.get("include_dirs", [])]
    user_inc_set = set(user_include_dirs)

    raw_incs = (vc.findtext("IncludePath") or "").strip()
    cubemx_incs_app: list[str] = []
    seen_cubemx_incs: set[str] = set()
    keil_incs: list[str] = []
    seen_keil_incs: set[str] = set()

    for inc in raw_incs.split(";"):
        inc_clean = inc.strip()
        if not inc_clean:
            continue
        app_rel = _normalize_from_mdk(inc_clean)
        if app_rel in user_inc_set:
            continue
        if has_port_override and re.search(r"portable/RVDS/ARM_CM\d+F?", app_rel):
            app_rel = port_inc_override
        if app_rel not in seen_cubemx_incs:
            cubemx_incs_app.append(app_rel)
            seen_cubemx_incs.add(app_rel)
        mdk_inc = "../" + app_rel
        if mdk_inc not in seen_keil_incs:
            keil_incs.append(mdk_inc)
            seen_keil_incs.add(mdk_inc)

    for user_inc in user_include_dirs:
        mdk_inc = "../" + user_inc
        if mdk_inc not in seen_keil_incs:
            keil_incs.append(mdk_inc)
            seen_keil_incs.add(mdk_inc)

    _set_or_create_text(vc, "IncludePath", ";".join(keil_incs))

    # 3. Extract CubeMX files, swap RVDS port.c if needed, and deduplicate entries
    groups_el = target.find("Groups")
    if groups_el is None:
        raise RuntimeError("Missing Groups in uvprojx")

    cubemx_c_sources: list[str] = []
    seen_cubemx_sources: set[str] = set()
    to_remove: list[ET.Element] = []
    duplicates_removed = 0

    for g in list(groups_el.findall("Group")):
        gname = (g.findtext("GroupName") or "").strip()
        if gname.startswith("User/"):
            to_remove.append(g)
            continue
        files_el = g.find("Files")
        if files_el is None:
            continue
        dup_files: list[ET.Element] = []
        for f_el in list(files_el.findall("File")):
            fp_el = f_el.find("FilePath")
            if fp_el is None or not fp_el.text:
                continue
            app_rel = _normalize_from_mdk(fp_el.text)
            if has_port_override and re.search(r"portable/RVDS/ARM_CM\d+F?/port\.c$", app_rel):
                app_rel = port_override
                fp_el.text = _to_mdk_rel(app_rel)
            if app_rel in seen_cubemx_sources:
                dup_files.append(f_el)
                duplicates_removed += 1
                continue
            seen_cubemx_sources.add(app_rel)
            if app_rel.endswith(".c"):
                cubemx_c_sources.append(app_rel)
        for df in dup_files:
            files_el.remove(df)

    for old_g in to_remove:
        groups_el.remove(old_g)

    # 4. Inject User/* groups from build_sources.json
    for grp in sources_cfg.get("groups", []):
        files = grp.get("files", [])
        if not files:
            continue
        g_el = ET.SubElement(groups_el, "Group")
        _set_or_create_text(g_el, "GroupName", grp["keil_group"])
        files_el = ET.SubElement(g_el, "Files")
        for app_rel in files:
            f_el = ET.SubElement(files_el, "File")
            fname = Path(app_rel).name
            ftype = "1" if fname.endswith(".c") else ("2" if fname.lower().endswith(".s") else "5")
            _set_or_create_text(f_el, "FileName", fname)
            _set_or_create_text(f_el, "FileType", ftype)
            _set_or_create_text(f_el, "FilePath", _to_mdk_rel(app_rel))

    ET.indent(tree, space="  ")
    tree.write(uvprojx_path, encoding="utf-8", xml_declaration=True)

    return {
        "defines": defines,
        "include_dirs": cubemx_incs_app,
        "sources": cubemx_c_sources,
        "duplicates_removed": duplicates_removed,
    }


def write_cubemx_cmake(app_dir: Path, mx_info: dict[str, Any], sources_cfg: dict[str, Any]) -> Path:
    """Write cmake/cubemx_auto.cmake from extracted CubeMX project metadata."""
    out_path = app_dir / "cmake" / "cubemx_auto.cmake"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    startup_asm = str(sources_cfg.get("startup_asm") or "cmake/startup_stm32f407xx.s").strip()
    extra_support = [
        str(x).replace("\\", "/")
        for x in sources_cfg.get("cmake_support_sources", ["cmake/syscalls_gcc.c", "cmake/sysmem_gcc.c"])
    ]

    lines = [
        "# ============================================================================",
        "# Auto-generated by agent-mcu build-sync",
        "# DO NOT EDIT MANUALLY — re-run `agent-mcu build-sync` after CubeMX regeneration.",
        "# ============================================================================",
        "",
        "add_library(cubemx_interface INTERFACE)",
        "target_compile_definitions(cubemx_interface INTERFACE",
    ]
    for sym in mx_info["defines"]:
        lines.append(f"    {sym}")
    lines += [
        "    $<$<CONFIG:Debug>:DEBUG>",
        ")",
        "",
        "target_include_directories(cubemx_interface INTERFACE",
    ]
    for inc in mx_info["include_dirs"]:
        lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{inc}"')
    lines += [
        ")",
        "",
        "add_library(cubemx_hal_rtos OBJECT",
    ]
    if (app_dir / startup_asm).is_file():
        lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{startup_asm}"')
    for sup in extra_support:
        if (app_dir / sup).is_file():
            lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{sup}"')
    for src in mx_info["sources"]:
        lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{src}"')
    lines += [
        ")",
        "target_link_libraries(cubemx_hal_rtos PUBLIC cubemx_interface)",
        "target_compile_options(cubemx_hal_rtos PRIVATE -Wall -Wno-unused-parameter)",
        "",
        "if(TARGET ${PROJECT_NAME})",
        "    target_link_libraries(${PROJECT_NAME} PRIVATE cubemx_hal_rtos cubemx_interface)",
        "endif()",
        "",
    ]
    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return out_path


def write_user_app_cmake(app_dir: Path, sources_cfg: dict[str, Any]) -> Path:
    """Write cmake/user_app.cmake from build_sources.json with strict -Werror on self-authored code."""
    out_path = app_dir / "cmake" / "user_app.cmake"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    user_sources: list[str] = []
    third_party_sources: list[str] = []
    for grp in sources_cfg.get("groups", []):
        gname = str(grp.get("keil_group") or "")
        for src in grp.get("files", []):
            norm_src = str(src).replace("\\", "/")
            if "third_party" in gname.lower() or "third_party/" in norm_src:
                third_party_sources.append(norm_src)
            else:
                user_sources.append(norm_src)

    lines = [
        "# ============================================================================",
        "# Auto-generated by agent-mcu build-sync from build_sources.json",
        "# DO NOT EDIT MANUALLY — edit build_sources.json then re-run `agent-mcu build-sync`.",
        "# ============================================================================",
        "",
        "add_library(user_includes INTERFACE)",
        "target_include_directories(user_includes INTERFACE",
    ]
    for inc in sources_cfg.get("include_dirs", []):
        norm_inc = str(inc).replace("\\", "/")
        lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{norm_inc}"')
    lines += [
        ")",
        "",
        "if(TARGET cubemx_hal_rtos)",
        "    target_link_libraries(cubemx_hal_rtos PRIVATE user_includes)",
        "endif()",
        "",
    ]

    if third_party_sources:
        lines.append("add_library(user_third_party OBJECT")
        for src in third_party_sources:
            lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{src}"')
        lines += [
            ")",
            "if(TARGET cubemx_interface)",
            "    target_link_libraries(user_third_party PUBLIC user_includes cubemx_interface)",
            "else()",
            "    target_link_libraries(user_third_party PUBLIC user_includes)",
            "endif()",
            "target_compile_options(user_third_party PRIVATE -Wall -Wno-unused-parameter -Wno-sign-compare)",
            "if(TARGET ${PROJECT_NAME})",
            "    target_link_libraries(${PROJECT_NAME} PRIVATE user_third_party)",
            "endif()",
            "",
        ]

    if user_sources:
        lines.append("add_library(user_app_objs OBJECT")
        for src in user_sources:
            lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{src}"')
        lines += [
            ")",
            "if(TARGET cubemx_interface)",
            "    target_link_libraries(user_app_objs PUBLIC user_includes cubemx_interface)",
            "else()",
            "    target_link_libraries(user_app_objs PUBLIC user_includes)",
            "endif()",
            "target_compile_options(user_app_objs PRIVATE -fstack-usage -Wall -Wextra -Werror)",
            "if(TARGET ${PROJECT_NAME})",
            "    target_link_libraries(${PROJECT_NAME} PRIVATE user_app_objs)",
            "endif()",
            "",
        ]

    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return out_path


def write_variants_cmake(app_dir: Path, sources_cfg: dict[str, Any]) -> Path | None:
    """Write cmake/variants.cmake when build_sources.json defines multi-variant firmware outputs."""
    variants = sources_cfg.get("variants") or []
    if not variants:
        return None
    out_path = app_dir / "cmake" / "variants.cmake"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "# ============================================================================",
        "# Auto-generated by agent-mcu build-sync for multi-variant single-base builds",
        "# ============================================================================",
        "",
    ]
    for var in variants:
        name = str(var.get("name") or "").strip()
        if not name:
            continue
        out_name = str(var.get("output_name") or name).strip()
        extra_srcs = [str(s).replace("\\", "/") for s in var.get("extra_sources", [])]
        defs = [str(d).strip() for d in var.get("defines", []) if str(d).strip()]
        target_name = f"${{PROJECT_NAME}}_{name}"

        lines.append(f"add_executable({target_name}")
        for src in extra_srcs:
            lines.append(f'    "${{CMAKE_CURRENT_SOURCE_DIR}}/{src}"')
        lines.append(")")
        lines.append(f"set_target_properties({target_name} PROPERTIES OUTPUT_NAME \"{out_name}\" SUFFIX \".elf\")")
        if defs:
            lines.append(f"target_compile_definitions({target_name} PRIVATE " + " ".join(defs) + ")")
        lines.extend([
            f"target_compile_options({target_name} PRIVATE -fstack-usage -Wall -Wextra -Werror)",
            "if(TARGET cubemx_hal_rtos)",
            f"    target_link_libraries({target_name} PRIVATE cubemx_hal_rtos cubemx_interface)",
            "endif()",
            "if(TARGET user_third_party)",
            f"    target_link_libraries({target_name} PRIVATE user_third_party)",
            "endif()",
            "if(TARGET user_app_objs)",
            f"    target_link_libraries({target_name} PRIVATE user_app_objs)",
            "endif()",
            f"target_link_libraries({target_name} PRIVATE user_includes)",
            "if(DEFINED LINKER_SCRIPT)",
            f"    target_link_options({target_name} PRIVATE -T${{LINKER_SCRIPT}} -Wl,-Map=${{CMAKE_CURRENT_BINARY_DIR}}/{out_name}.map,--cref)",
            f"    set_target_properties({target_name} PROPERTIES LINK_DEPENDS \"${{LINKER_SCRIPT}}\")",
            "endif()",
            f"add_custom_command(TARGET {target_name} POST_BUILD",
            f"    COMMAND ${{CMAKE_OBJCOPY}} -O ihex $<TARGET_FILE:{target_name}> ${{CMAKE_CURRENT_BINARY_DIR}}/{out_name}.hex",
            f"    COMMAND ${{CMAKE_OBJCOPY}} -O binary $<TARGET_FILE:{target_name}> ${{CMAKE_CURRENT_BINARY_DIR}}/{out_name}.bin",
            ")",
            "",
        ])

    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return out_path


def sync_dual_build(
    app_dir: str | Path,
    *,
    sources_file: str | Path | None = None,
    uvprojx_path: str | Path | None = None,
    ioc_path: str | Path | None = None,
    hardware_spec: str | Path | None = None,
    snapshot_md: str | Path | None = None,
    clean_mx_tmp: bool = True,
) -> dict[str, Any]:
    """Synchronize single-source build_sources.json with Keil5 .uvprojx and CMake fragments."""
    app_p = Path(app_dir).resolve()
    if not app_p.is_dir():
        raise FileNotFoundError(f"App directory not found: {app_dir}")

    src_json_p = Path(sources_file).resolve() if sources_file else (app_p / "build_sources.json")
    if not src_json_p.is_file():
        raise FileNotFoundError(f"build_sources.json not found: {src_json_p}")
    sources_cfg = json.loads(src_json_p.read_text(encoding="utf-8-sig"))

    mx_tmp_cleaned = False
    if clean_mx_tmp:
        mx_tmp = app_p / "MXTmpFiles"
        if mx_tmp.is_dir():
            shutil.rmtree(mx_tmp, ignore_errors=True)
            mx_tmp_cleaned = True

    uv_p = _discover_uvprojx(app_p, uvprojx_path)
    mx_info: dict[str, Any] | None = None
    cubemx_cmake: Path | None = None
    if uv_p is not None and uv_p.is_file():
        mx_info = sync_uvprojx(uv_p, sources_cfg, app_p)
        cubemx_cmake = write_cubemx_cmake(app_p, mx_info, sources_cfg)

    user_cmake = write_user_app_cmake(app_p, sources_cfg)
    variants_cmake = write_variants_cmake(app_p, sources_cfg)

    ioc_p = _discover_ioc(app_p, ioc_path)
    ioc_audit_res: dict[str, Any] | None = None
    if ioc_p is not None and ioc_p.is_file():
        parsed = parse_ioc(ioc_p)
        spec_data = None
        if hardware_spec is not None and Path(hardware_spec).is_file():
            spec_data = json.loads(Path(hardware_spec).read_text(encoding="utf-8-sig"))
        issues = audit_ioc(parsed, spec_data, require_cmake=False)
        if snapshot_md is not None:
            snap_p = Path(snapshot_md)
            snap_p.parent.mkdir(parents=True, exist_ok=True)
            snap_p.write_text(render_ioc_markdown(parsed, issues), encoding="utf-8", newline="\n")
        ioc_audit_res = {
            "ioc_file": str(ioc_p),
            "pins": len(parsed["pins"]),
            "sysclk_mhz": parsed["clock"]["sysclk_mhz"],
            "errors": sum(1 for it in issues if it["level"] == "E"),
            "warnings": sum(1 for it in issues if it["level"] == "W"),
            "issues": issues,
        }

    return {
        "passed": (ioc_audit_res is None or ioc_audit_res["errors"] == 0),
        "app_dir": str(app_p),
        "build_sources": str(src_json_p),
        "uvprojx": str(uv_p) if uv_p and uv_p.is_file() else None,
        "cubemx_cmake": str(cubemx_cmake) if cubemx_cmake else None,
        "user_cmake": str(user_cmake),
        "variants_cmake": str(variants_cmake) if variants_cmake else None,
        "cubemx_c_count": len(mx_info["sources"]) if mx_info else 0,
        "duplicates_removed": mx_info["duplicates_removed"] if mx_info else 0,
        "mx_tmp_cleaned": mx_tmp_cleaned,
        "ioc_audit": ioc_audit_res,
    }


def parse_keil_build_log(log_text: str) -> dict[str, Any]:
    """Parse Keil MDK-ARM UV4 build output log for errors, warnings, and output artifact."""
    summary_m = re.search(r'"([^"]+)"\s*-\s*(\d+)\s+Error\(s\),\s*(\d+)\s+Warning\(s\)', log_text)
    if not summary_m:
        summary_m = re.search(r'(\d+)\s+Error\(s\),\s*(\d+)\s+Warning\(s\)', log_text)
        if summary_m:
            output_file = None
            errors = int(summary_m.group(1))
            warnings = int(summary_m.group(2))
            summary_found = True
        else:
            output_file = None
            errors = 0
            warnings = 0
            summary_found = False
    else:
        output_file = summary_m.group(1)
        errors = int(summary_m.group(2))
        warnings = int(summary_m.group(3))
        summary_found = True

    error_lines: list[str] = []
    warning_lines: list[str] = []
    for raw in log_text.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        if re.search(r"\berror\b\s*(?:#\d+|L\d+|[A-Z]\d+)?:?", ln, re.IGNORECASE) and "Error(s)" not in ln:
            error_lines.append(ln)
        elif re.search(r"\bwarning\b\s*(?:#\d+|L\d+|[A-Z]\d+)?:?", ln, re.IGNORECASE) and "Warning(s)" not in ln:
            warning_lines.append(ln)

    return {
        "summary_found": summary_found,
        "output_file": output_file,
        "errors": errors if summary_found else len(error_lines),
        "warnings": warnings if summary_found else len(warning_lines),
        "error_lines": error_lines[:30],
        "warning_lines": warning_lines[:30],
    }


def run_keil_build(
    uvprojx_path: str | Path,
    *,
    uv4_exe: str | Path | None = None,
    target: str | None = None,
    rebuild: bool = False,
    log_path: str | Path | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    """Invoke Keil UV4.exe headlessly on a .uvprojx file and parse the build log."""
    uvp = Path(uvprojx_path).resolve()
    if not uvp.is_file():
        raise FileNotFoundError(f"Keil project file not found: {uvprojx_path}")

    exe = str(uv4_exe) if uv4_exe else detect_environment(uvp.parent)["tools"].get("keil_uv4")
    if not exe or not Path(exe).is_file():
        return {
            "available": False,
            "passed": False,
            "uvprojx": str(uvp),
            "reason": "Keil UV4.exe not found",
        }

    out_log = Path(log_path).resolve() if log_path else (uvp.parent / "keil_build.log")
    out_log.parent.mkdir(parents=True, exist_ok=True)
    if out_log.exists():
        out_log.unlink()

    flag = "-r" if rebuild else "-b"
    cmd = [exe, flag, str(uvp)]
    if target:
        cmd += ["-t", target]
    cmd += ["-j0", "-o", str(out_log)]

    proc = subprocess.run(cmd, cwd=str(uvp.parent), capture_output=True, text=True, timeout=timeout)
    log_text = ""
    if out_log.is_file():
        raw_bytes = out_log.read_bytes()
        try:
            log_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            log_text = raw_bytes.decode("gbk", errors="replace")

    parsed = parse_keil_build_log(log_text)
    passed = proc.returncode in (0, 1) and parsed["summary_found"] and parsed["errors"] == 0
    return {
        "available": True,
        "passed": passed,
        "returncode": proc.returncode,
        "uvprojx": str(uvp),
        "log_file": str(out_log),
        **parsed,
    }
