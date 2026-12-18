"""3-layer embedded C architecture dependency & hygiene checker (zero dependencies)."""
from __future__ import annotations

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", "build", "node_modules", ".venv", "venv", "__pycache__",
    "managed_components", ".codex", ".obsidian", "99-归档", "Drivers", "Middlewares",
    "third_party", "MDK-ARM",
}
EXTS = {".c", ".h", ".cc", ".cpp", ".hpp"}
LAYER_NAMES = {
    "driver": "driver", "drivers": "driver",
    "application": "application", "app": "application",
    "task": "task", "tasks": "task",
}
_EXPLICIT_LAYERS = {
    "driver": "driver", "drivers": "driver",
    "application": "application",
    "task": "task", "tasks": "task",
}
_CONTAINER_MARKERS = {"user", "core", "mdk-arm", "cmake", "drivers", "middlewares"}
KEYWORDS = {"if", "for", "while", "switch", "sizeof"}
_BANNED_C_FUNC_RE = re.compile(r"(?<!->)(?<!\.)\b(strcpy|strcat|sprintf|gets)\s*\(")
_HEAP_CALL_RE = re.compile(r"(?<!->)(?<!\.)\b(malloc|calloc|realloc|free)\s*\(")
_EXPLICIT_NEG_RE = re.compile(r"\b(?:if|while)\s*\(\s*!")
_IMPLICIT_BOOL_RE = re.compile(r"\b(?:if|while)\s*\(\s*([A-Za-z_]\w*)\s*\)")
_VENDOR_HAL_INCLUDE_RE = re.compile(
    r"(?:^|/)(?:"
    r"stm32[a-z0-9_]*\.h|"
    r"ti_msp_dl_config\.h|"
    r"ti/driverlib/[a-z0-9_]+\.h|"
    r"driver/(?:gpio|uart|spi_master|spi_slave|i2c|i2c_master|adc|ledc|gptimer|twai|rmt|pcnt|dac|sdmmc|mcpwm|i2s|can|timer|periph_ctrl)\.h|"
    r"ch32v[a-z0-9_]*\.h"
    r")$",
    re.IGNORECASE,
)


def _find_bare_polling_while(line: str) -> str | None:
    """Return condition if line has a bare single-line empty while(...) loop (not 1/true or do-while)."""
    for match in re.finditer(r"\bwhile\s*\(", line):
        if line[: match.start()].rstrip().endswith("}"):
            continue
        open_idx = match.end() - 1
        depth = 0
        close_idx = -1
        for idx in range(open_idx, len(line)):
            ch = line[idx]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    close_idx = idx
                    break
        if close_idx == -1:
            continue
        if not re.match(r"^\s*(?:;|\{\s*\})", line[close_idx + 1 :]):
            continue
        cond = line[open_idx + 1 : close_idx].strip()
        while cond.startswith("(") and cond.endswith(")"):
            inner = cond[1:-1].strip()
            bal = 0
            valid = True
            for ch in inner:
                if ch == "(":
                    bal += 1
                elif ch == ")":
                    bal -= 1
                    if bal < 0:
                        valid = False
                        break
            if valid and bal == 0:
                cond = inner
            else:
                break
        if not cond or cond.lower() in {"1", "1u", "1ul", "true"}:
            continue
        return cond
    return None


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
    parts = Path(str(path).replace("\\", "/")).parts
    for part in reversed(parts):
        layer = _EXPLICIT_LAYERS.get(part.casefold())
        if layer is not None:
            return layer
    lower_parts = [p.casefold() for p in parts]
    if "app" in lower_parts and not any(m in lower_parts for m in _CONTAINER_MARKERS):
        return "application"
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


def scan_architecture(
    root: str | Path,
    include_dirs: list[Path] | None = None,
    *,
    check_explicit_style: bool = False,
    bsp_layer_check: bool = False,
) -> dict[str, Any]:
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
    inc_dirs = list(include_dirs or [])
    for base_candidate in (root_p, root_p / "user", root_p / "app" / "user"):
        for sub in ("config", "driver", "bsp", "application", "task"):
            d = base_candidate / sub
            if d.is_dir() and d not in inc_dirs:
                inc_dirs.append(d)

    def _effective_layer(path_rel: str | Path) -> str | None:
        base_layer = layer_of(path_rel)
        if base_layer is not None or not bsp_layer_check:
            return base_layer
        parts_low = [p.casefold() for p in Path(str(path_rel).replace("\\", "/")).parts]
        if "bsp" in parts_low:
            return "driver"
        return None

    for source in sources:
        rel = source.relative_to(root_p).as_posix()
        layer = _effective_layer(rel)
        if layer is not None:
            layered += 1
        is_bsp_file = source.name.lower().startswith("bsp_") and source.suffix.lower() in EXTS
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
                    target_layer = _effective_layer(target.relative_to(root_p))
                except ValueError:
                    pass
            else:
                unresolved += 1
                target_layer = _effective_layer(include)
                if ambiguous:
                    issues.append(Issue(rel, line, "I", "DEP004", f"Ambiguous header: {include}"))
            if bsp_layer_check and is_bsp_file and _VENDOR_HAL_INCLUDE_RE.search(include):
                issues.append(
                    Issue(
                        rel,
                        line,
                        "E",
                        "BSP001",
                        f"Hardware-agnostic BSP file '{source.name}' must not directly include vendor HAL header: {include}",
                    )
                )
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

        rel_parts_lower = [p.casefold() for p in Path(rel).parts]
        is_config = "config" in rel_parts_lower
        in_no_heap_zone = (layer == "driver") or (layer == "application" and "core" in rel_parts_lower)
        brace_depth = 0
        in_macro = False
        for no, line in enumerate(code.splitlines(), 1):
            if in_macro or line.lstrip().startswith("#"):
                in_macro = line.rstrip().endswith("\\")
                continue
            for m_safe in _BANNED_C_FUNC_RE.finditer(line):
                issues.append(Issue(
                    rel,
                    no,
                    "E",
                    "SAFE001",
                    f"Banned unbounded C function '{m_safe.group(1)}()'; use bounded alternative",
                ))
            if in_no_heap_zone:
                zone_label = "driver" if layer == "driver" else "application/core"
                for m_heap in _HEAP_CALL_RE.finditer(line):
                    issues.append(Issue(
                        rel,
                        no,
                        "W",
                        "MEM001",
                        f"Dynamic heap call '{m_heap.group(1)}()' inside {zone_label}; prefer static allocation",
                    ))
            if layer == "driver":
                poll_cond = _find_bare_polling_while(line)
                if poll_cond is not None:
                    issues.append(Issue(
                        rel,
                        no,
                        "W",
                        "LOOP001",
                        f"Bare hardware polling loop 'while ({poll_cond})' without timeout counter risks deadlock",
                    ))
            if re.search(r"\b(?:HAL_Delay|vTaskDelay)\s*\(", line) and layer == "application":
                issues.append(Issue(rel, no, "W", "TIME001", "Blocking delay inside application layer requires bounded budget"))
            if check_explicit_style:
                if _EXPLICIT_NEG_RE.search(line):
                    issues.append(Issue(rel, no, "W", "STYLE001", "Implicit negation '!' in condition; prefer explicit comparison"))
                m_imp = _IMPLICIT_BOOL_RE.search(line)
                if m_imp and m_imp.group(1) not in {"true", "false"}:
                    issues.append(Issue(rel, no, "W", "STYLE002", f"Implicit boolean '{m_imp.group(1)}' in condition; prefer explicit comparison"))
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


def _parse_cppcheck_xml(xml_text: str) -> list[dict[str, Any]]:
    if not xml_text or "<results" not in xml_text:
        return []
    start = xml_text.find("<?xml")
    if start == -1:
        start = xml_text.find("<results")
    payload = xml_text[start:] if start >= 0 else xml_text
    try:
        root_elem = ET.fromstring(payload)
    except ET.ParseError:
        return []
    issues: list[dict[str, Any]] = []
    for err in root_elem.findall(".//error"):
        loc = err.find("location")
        line_num = 0
        file_path = ""
        if loc is not None:
            file_path = loc.attrib.get("file", "")
            try:
                line_num = int(loc.attrib.get("line", "0") or 0)
            except ValueError:
                line_num = 0
        issues.append({
            "id": err.attrib.get("id", ""),
            "severity": err.attrib.get("severity", ""),
            "message": err.attrib.get("msg", ""),
            "verbose": err.attrib.get("verbose", ""),
            "file": file_path,
            "line": line_num,
        })
    return issues


def run_cppcheck(root: str | Path, *, cppcheck_exe: str | None = None) -> dict[str, Any]:
    """Run cppcheck static analysis if installed, or return {'available': False, 'issues': []}."""
    exe = cppcheck_exe if cppcheck_exe else shutil.which("cppcheck")
    if not exe:
        return {"available": False, "issues": []}
    if cppcheck_exe and not Path(exe).is_file() and not shutil.which(exe):
        return {"available": False, "issues": []}

    root_p = Path(root).resolve()
    cmd = [str(exe), "--enable=warning,performance,portability", "--xml", "--quiet"]
    if root_p.is_dir():
        for skip_name in sorted(SKIP_DIRS):
            skip_p = root_p / skip_name
            if skip_p.is_dir():
                cmd += ["-i", str(skip_p)]
    cmd.append(str(root_p))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "issues": [], "error": str(exc)}

    xml_src = proc.stderr if "<results" in (proc.stderr or "") else proc.stdout
    issues = _parse_cppcheck_xml(xml_src)
    return {
        "available": True,
        "executable": str(exe),
        "returncode": proc.returncode,
        "issues": issues,
    }
