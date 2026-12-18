"""Clean-room open-source hygiene & zero-runtime-dependency guardrails."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = REPO_ROOT / "src" / "agent_mcu_flow"

_FORBIDDEN_MARKERS = (
    "gao" + "chang",
    "gccar" + "lifts",
    "gc_" + "iot_lift",
    "juncheng" + ".liu",
    "gk" + "desktop",
    "linxi" + "projects",
    "c:\\" + "users\\",
    "c:/" + "users/",
)


def test_zero_runtime_third_party_dependencies() -> None:
    stdlib = sys.stdlib_module_names
    for py in sorted(SRC_PKG.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8-sig"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib or top == "agent_mcu_flow", f"Non-stdlib import '{top}' in {py}"
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                top = node.module.split(".")[0]
                assert top in stdlib or top == "agent_mcu_flow", f"Non-stdlib import '{top}' in {py}"


def test_no_personal_paths_or_proprietary_markers() -> None:
    scan_dirs = ("src", "targets", "examples", "skills", "tests", ".github")
    hits: list[str] = []
    for sub in scan_dirs:
        base = REPO_ROOT / sub
        if not base.is_dir():
            continue
        for fp in sorted(base.rglob("*")):
            if not fp.is_file() or fp.suffix.lower() not in {".py", ".md", ".json", ".yml", ".yaml", ".c", ".h", ".cmake", ".txt", ".ps1"}:
                continue
            low = fp.read_text(encoding="utf-8-sig", errors="replace").lower()
            for marker in _FORBIDDEN_MARKERS:
                if marker in low:
                    hits.append(f"{fp.relative_to(REPO_ROOT)} -> {marker}")
    assert hits == [], f"Clean-room leakage detected: {hits}"
