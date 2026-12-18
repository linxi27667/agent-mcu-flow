"""Repository hygiene, single-.ioc invariant, and CubeMX USER CODE bridge checker (stdlib only)."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

SKIP_DIRS = {".git", "build", "node_modules", ".venv", "venv", "__pycache__", "Drivers", "Middlewares"}


def _extract_cmake_c_sources(cmake_path: Path) -> list[str]:
    text = cmake_path.read_text(encoding="utf-8-sig", errors="replace")
    sources: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for m in re.finditer(r'["\']?([^"\'\s]+\.c)["\']?', line):
            sources.append(m.group(1))
    return sources


def check_repo_hygiene(
    project_root: str | Path,
    *,
    expected_ioc: str | None = None,
    allow_multiple_iocs: bool = False,
    bridge_checks: dict[str, list[str]] | None = None,
    check_duplicates: bool = True,
) -> dict[str, Any]:
    """Audit repository layout hygiene: unique .ioc, no stray MXTmpFiles, zero duplicate compile items, intact hooks."""
    root = Path(project_root).resolve()
    issues: list[dict[str, Any]] = []
    if not root.is_dir():
        raise FileNotFoundError(f"Project root not found: {project_root}")

    iocs = sorted(
        p for p in root.rglob("*.ioc")
        if p.is_file() and not any(part in {".git", "build", ".venv", "node_modules"} for part in p.relative_to(root).parts)
    )
    ioc_rels = [p.relative_to(root).as_posix() for p in iocs]

    if expected_ioc:
        exp_p = (root / expected_ioc).resolve()
        if not exp_p.is_file():
            issues.append({
                "level": "E",
                "code": "HYG001",
                "path": expected_ioc,
                "message": f"Expected .ioc not found at {expected_ioc}",
            })
        elif not allow_multiple_iocs and (len(iocs) != 1 or iocs[0].resolve() != exp_p):
            issues.append({
                "level": "E",
                "code": "HYG001",
                "path": expected_ioc,
                "message": f"Expected single .ioc at {expected_ioc}, found {ioc_rels}",
            })
    elif not allow_multiple_iocs and len(iocs) > 1:
        issues.append({
            "level": "E",
            "code": "HYG001",
            "path": ".",
            "message": f"Multiple .ioc files detected (expected single source of truth): {ioc_rels}",
        })

    # Stray MXTmpFiles or CubeMX nested folder <stem>/<stem>.ioc
    for p in sorted(root.rglob("MXTmpFiles")):
        if p.is_dir() and ".git" not in p.parts:
            issues.append({
                "level": "E",
                "code": "HYG002",
                "path": p.relative_to(root).as_posix(),
                "message": f"Stray CubeMX scratch directory found: {p.relative_to(root).as_posix()}",
            })

    for ioc in iocs:
        nested = ioc.parent / ioc.stem / ioc.name
        if nested.is_file():
            issues.append({
                "level": "E",
                "code": "HYG002",
                "path": nested.relative_to(root).as_posix(),
                "message": f"Stray nested CubeMX directory detected (set UnderRoot=true): {nested.relative_to(root).as_posix()}",
            })

    uvprojx_files = sorted(
        p for p in root.rglob("*.uvprojx")
        if p.is_file() and not any(part in {".git", "build"} for part in p.relative_to(root).parts)
    )
    if check_duplicates:
        for uv in uvprojx_files:
            try:
                uv_root = ET.parse(uv).getroot()
            except ET.ParseError as exc:
                issues.append({
                    "level": "E",
                    "code": "HYG003",
                    "path": uv.relative_to(root).as_posix(),
                    "message": f"Invalid .uvprojx XML: {exc}",
                })
                continue
            uv_paths = [
                (f.findtext("FilePath") or "").replace("\\", "/").strip()
                for f in uv_root.findall(".//File")
                if (f.findtext("FilePath") or "").strip()
            ]
            dups = sorted(k for k, cnt in Counter(uv_paths).items() if cnt > 1)
            if dups:
                issues.append({
                    "level": "E",
                    "code": "HYG003",
                    "path": uv.relative_to(root).as_posix(),
                    "message": f"Duplicate file entries in {uv.name}: {dups}",
                })

        for cmake_name in ("cubemx_auto.cmake", "user_app.cmake"):
            for cm in sorted(root.rglob(cmake_name)):
                if not cm.is_file() or any(part in {".git", "build"} for part in cm.relative_to(root).parts):
                    continue
                srcs = _extract_cmake_c_sources(cm)
                dups = sorted(k for k, cnt in Counter(srcs).items() if cnt > 1)
                if dups:
                    issues.append({
                        "level": "E",
                        "code": "HYG003",
                        "path": cm.relative_to(root).as_posix(),
                        "message": f"Duplicate C sources in {cm.relative_to(root).as_posix()}: {dups}",
                    })

    if bridge_checks:
        for rel_file, tokens in bridge_checks.items():
            target_f = root / rel_file
            if not target_f.is_file():
                issues.append({
                    "level": "E",
                    "code": "HYG004",
                    "path": rel_file,
                    "message": f"Bridge file missing: {rel_file}",
                })
                continue
            content = target_f.read_text(encoding="utf-8-sig", errors="replace")
            missing = [tok for tok in tokens if tok not in content]
            if missing:
                issues.append({
                    "level": "E",
                    "code": "HYG004",
                    "path": rel_file,
                    "message": f"Missing required USER CODE bridge call(s) in {rel_file}: {missing}",
                })

    # Check FreeRTOS safety hooks when Core/Src/freertos.c is present
    freertos_files = sorted(
        p for p in root.rglob("freertos.c")
        if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root).parts)
    )
    if freertos_files:
        all_c_text = ""
        for cf in root.rglob("*.c"):
            if cf.is_file() and not any(part in SKIP_DIRS for part in cf.relative_to(root).parts):
                all_c_text += "\n" + cf.read_text(encoding="utf-8-sig", errors="replace")
        if "vApplicationStackOverflowHook" not in all_c_text or "vApplicationMallocFailedHook" not in all_c_text:
            issues.append({
                "level": "W",
                "code": "HYG005",
                "path": freertos_files[0].relative_to(root).as_posix(),
                "message": "FreeRTOS project lacks vApplicationStackOverflowHook or vApplicationMallocFailedHook safety handler",
            })

    errors = sum(1 for it in issues if it["level"] == "E")
    warnings = sum(1 for it in issues if it["level"] == "W")
    return {
        "passed": errors == 0,
        "errors": errors,
        "warnings": warnings,
        "project_root": str(root),
        "ioc_files": ioc_rels,
        "uvprojx_files": [p.relative_to(root).as_posix() for p in uvprojx_files],
        "issues": issues,
    }
