"""3-layer embedded C architecture dependency & hygiene checker (zero dependencies)."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", "build", "node_modules", ".venv", "venv", "__pycache__",
    "managed_components", ".codex", ".obsidian", "99-归档", "Drivers", "Middlewares",
}
EXTS = {".c", ".h", ".cc", ".cpp", ".hpp"}
LAYER_NAMES = {
    "driver": "driver", "drivers": "driver",
    "application": "application", "app": "application",
    "task": "task", "tasks": "task",
}
KEYWORDS = {"if", "for", "while", "switch", "sizeof"}


@dataclass
class Issue:
    path: str
    line: int
    level: str
    code: str
    message: str


def sanitize(text: str, *, strings: bool = True) -> str:
    out = list(text)
    pattern = r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\''
    for match in re.finditer(pattern, text):
        token = match.group()
        if token.startswith(("//", "/*")) or strings:
            for idx in range(match.start(), match.end()):
                if out[idx] not in "\r\n":
                    out[idx] = " "
    return "".join(out)


def layer_of(path: str | Path) -> str | None:
    for part in Path(str(path).replace("\\", "/")).parts:
        layer = LAYER_NAMES.get(part.casefold())
        if layer is not None:
            return layer
    return None


def _functions_in(code: str) -> list[tuple[str, int, int, int]]:
    depth = 0
    current = None
    functions = []
    for offset, ch in enumerate(code):
        if ch == "{":
            if depth == 0:
                m = re.search(r"([A-Za-z_]\w*)\s*\([^;{}]*\)\s*$", code[:offset])
                if m and m.group(1) not in KEYWORDS:
                    current = [m.group(1), code.count("\n", 0, offset) + 1, 0, 1]
            depth += 1
            if current is not None:
                current[3] = max(current[3], depth)
        elif ch == "}":
            depth = max(0, depth - 1)
            if depth == 0 and current is not None:
                current[2] = code.count("\n", 0, offset) + 1
                functions.append(tuple(current))
                current = None
    return functions


def _resolve_include(source: Path, include: str, root: Path, headers: list[Path], include_dirs: list[Path]) -> tuple[Path | None, bool]:
    for parent in [source.parent, root, *include_dirs]:
        cand = (parent / include).resolve()
        if cand.is_file():
            return cand, False
    cands = [p for p in headers if p.name.casefold() == Path(include).name.casefold()]
    return (cands[0], False) if len(cands) == 1 else (None, len(cands) > 1)


def scan_architecture(root: str | Path, include_dirs: list[Path] | None = None) -> dict[str, Any]:
    root_p = Path(root).resolve()
    issues: list[Issue] = []
    if not root_p.is_dir():
        issues.append(Issue(str(root_p), 1, "E", "INPUT001", "Project root does not exist"))
        sources: list[Path] = []
    else:
        sources = sorted(
            p for p in root_p.rglob("*")
            if p.is_file() and p.suffix.lower() in EXTS and not any(part in SKIP_DIRS for part in p.relative_to(root_p).parts)
        )
        if not sources:
            issues.append(Issue(".", 1, "E", "INPUT002", "No C/C++ source files found"))

    headers = [p for p in sources if p.suffix.lower() in {".h", ".hpp"}]
    unresolved = 0
    layered = 0
    inc_dirs = include_dirs or []

    for source in sources:
        rel = source.relative_to(root_p).as_posix()
        layer = layer_of(rel)
        if layer is not None:
            layered += 1
        try:
            raw = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            issues.append(Issue(rel, 1, "E", "INPUT003", f"Failed to read source: {exc}"))
            continue
        code = sanitize(raw)
        inc_code = sanitize(raw, strings=False)

        for match in re.finditer(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', inc_code, re.M):
            include = match.group(1).replace("\\", "/")
            line = inc_code.count("\n", 0, match.start()) + 1
            target, ambiguous = _resolve_include(source, include, root_p, headers, inc_dirs)
            target_layer = None
            if target is not None:
                try:
                    target_layer = layer_of(target.relative_to(root_p))
                except ValueError:
                    pass
            else:
                unresolved += 1
                target_layer = layer_of(include)
                if ambiguous:
                    issues.append(Issue(rel, line, "I", "DEP004", f"Ambiguous header: {include}"))
            if layer == "driver" and target_layer in {"application", "task"}:
                issues.append(Issue(rel, line, "E", "DEP001", f"driver must not depend on {target_layer}: {include}"))
            elif layer == "application" and target_layer == "task":
                issues.append(Issue(rel, line, "E", "DEP002", f"application must not depend on task: {include}"))
            elif layer == "task" and target_layer == "driver":
                issues.append(Issue(rel, line, "W", "DEP003", f"task includes driver directly: {include}"))
            if layer == "application" and "core" in Path(rel).parts:
                if target_layer == "driver" or re.search(r"freertos|board_config|task_config|stm32.*hal", include, re.I):
                    issues.append(Issue(rel, line, "E", "CORE001", f"pure business core must not depend on hardware/RTOS: {include}"))

        for name, start, end, depth in _functions_in(code):
            limit = 40 if layer == "task" else 50
            if end - start + 1 > limit:
                issues.append(Issue(rel, start, "W", "SIZE001", f"{name} exceeds {limit} lines"))
            if depth - 1 > 4:
                issues.append(Issue(rel, start, "W", "NEST001", f"{name} nesting exceeds 4 levels"))

        is_config = "config" in [p.casefold() for p in Path(rel).parts]
        brace_depth = 0
        in_macro = False
        for no, line in enumerate(code.splitlines(), 1):
            if in_macro or line.lstrip().startswith("#"):
                in_macro = line.rstrip().endswith("\\")
                continue
            if re.search(r"\b(?:HAL_Delay|vTaskDelay)\s*\(", line) and layer == "application":
                issues.append(Issue(rel, no, "W", "TIME001", "Blocking delay inside application layer requires bounded budget"))
            if is_config and brace_depth == 0 and ";" in line and not re.search(r"\b(?:typedef|const|extern)\b", line):
                decl = re.match(
                    r"\s*(?:(?:static|volatile|signed|unsigned)\s+)*"
                    r"(?:int|char|short|long|float|double|bool|[A-Za-z_]\w*_t)\s+"
                    r"[*\s]*[A-Za-z_]\w*\s*(?:\[.*?\]\s*)?(?:=[^;]*)?;",
                    line,
                )
                if decl and "(" not in line.split("=", 1)[0]:
                    issues.append(Issue(rel, no, "E", "CONFIG001", "Mutable variable definition found inside config/"))
            brace_depth += line.count("{") - line.count("}")

    if sources and layered == 0:
        issues.append(Issue(".", 1, "I", "COVERAGE001", "No layered directories (driver/application/task) detected"))
    errors = sum(1 for i in issues if i.level == "E")
    warnings = sum(1 for i in issues if i.level == "W")
    return {
        "files": len(sources),
        "errors": errors,
        "warnings": warnings,
        "status": "errors_detected" if errors else "no_detected_errors",
        "coverage": {"layered_files": layered, "unresolved_includes": unresolved},
        "issues": [asdict(i) for i in issues],
    }
