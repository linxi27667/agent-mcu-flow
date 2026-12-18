"""Host-side native C11 unit-test discovery, pure-business source filtering, compilation, and execution (stdlib only)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

# Header patterns indicating hardware/driver/RTOS/SDK coupling unsuitable for native host builds
_NON_HOST_INCLUDE_PATTERNS = (
    re.compile(r"(?:^|/)drv_[^/]+\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:driver|drivers|platform|task|tasks)/", re.IGNORECASE),
    re.compile(r"(?:^|/)stm32[a-z0-9_]*\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)hal_[a-z0-9_]*\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)cmsis_[a-z0-9_]*\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)core_cm[0-9a-z_]*\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)ti/(?:devices|driverlib)/", re.IGNORECASE),
    re.compile(r"(?:^|/)esp_[a-z0-9_]*\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:soc|rom|hal|nvs_flash)/", re.IGNORECASE),
    re.compile(r"(?:^|/)sdkconfig\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)freertos(?:/|\.h$)", re.IGNORECASE),
    re.compile(r"(?:^|/)(?:task|queue|semphr|timers|event_groups|portmacro)\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)main\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)segger_rtt\.h$", re.IGNORECASE),
    re.compile(r"(?:^|/)[a-z0-9_]*_regs\.h$", re.IGNORECASE),
)

_AUTO_EXCLUDED_FILENAMES = {"app_entry.c", "main.c", "app_main.c"}


def _strip_comments(text: str) -> str:
    pattern = r"//[^\n]*|/\*[\s\S]*?\*/"
    return re.sub(pattern, " ", text)


def _extract_includes(source_path: Path) -> list[str]:
    try:
        raw = source_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    cleaned = _strip_comments(raw)
    return [m.group(1).replace("\\", "/") for m in re.finditer(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', cleaned, re.MULTILINE)]


def _include_is_hardware_or_sdk(include: str, project_root: Path) -> bool:
    norm = include.replace("\\", "/").strip()
    if any(pat.search(norm) for pat in _NON_HOST_INCLUDE_PATTERNS):
        return True
    for forbidden_dir in ("driver", "drivers", "platform", "task", "tasks", "Drivers", "Middlewares"):
        cand = project_root / forbidden_dir / norm
        if cand.is_file():
            return True
        if "/" not in norm and (project_root / forbidden_dir).is_dir():
            if any((project_root / forbidden_dir).rglob(norm)):
                return True
    return False


def _app_base_dirs(project_root: Path) -> list[Path]:
    candidates = [project_root, project_root / "app" / "user", project_root / "user"]
    return [c for c in candidates if c.is_dir()]


def is_pure_host_source(source_path: Path, project_root: Path) -> bool:
    """Return True if an application C source does not depend on driver/SDK/RTOS headers."""
    if source_path.name.lower() in _AUTO_EXCLUDED_FILENAMES:
        return False

    visited: set[Path] = set()
    queue: list[Path] = [source_path.resolve()]
    search_bases: list[Path] = []
    for base_root in _app_base_dirs(project_root):
        for sub in ("application", "config"):
            sub_p = (base_root / sub).resolve()
            if sub_p.is_dir() and sub_p not in search_bases:
                search_bases.append(sub_p)

    while queue:
        current = queue.pop(0)
        if current in visited or not current.is_file():
            continue
        visited.add(current)
        for inc in _extract_includes(current):
            if _include_is_hardware_or_sdk(inc, project_root):
                return False
            # Follow local headers inside application/ or config/ to detect transitive HW includes
            for base in (current.parent, *search_bases):
                cand = (base / inc).resolve()
                if cand.is_file() and cand not in visited:
                    try:
                        cand.relative_to(project_root.resolve())
                    except ValueError:
                        continue
                    queue.append(cand)
    return True


def _compiler_kind_from_name(name: str) -> str:
    stem = Path(name).stem.lower()
    if stem == "cl":
        return "msvc"
    if stem == "zig":
        return "zig"
    if stem == "tcc":
        return "tcc"
    if "clang" in stem:
        return "clang"
    return "gcc"


def find_host_c_compiler(explicit: str | None = None) -> dict[str, str] | None:
    """Discover a native host C compiler (`gcc`, `clang`, `cc`, `zig cc`, `tcc`, or `cl`)."""
    if explicit:
        raw = explicit.strip()
        if raw.lower() == "zig cc":
            hit = shutil.which("zig")
            if hit:
                return {"name": "zig cc", "path": str(Path(hit).resolve()), "kind": "zig"}
            return None
        direct = Path(raw)
        if direct.is_file():
            kind = _compiler_kind_from_name(direct.name)
            name = "zig cc" if kind == "zig" else direct.stem
            return {"name": name, "path": str(direct.resolve()), "kind": kind}
        hit = shutil.which(raw)
        if hit:
            kind = _compiler_kind_from_name(raw)
            name = "zig cc" if kind == "zig" else raw
            return {"name": name, "path": str(Path(hit).resolve()), "kind": kind}
        return None

    candidates = [
        ("gcc", "gcc", "gcc"),
        ("clang", "clang", "clang"),
        ("cc", "cc", "gcc"),
        ("zig", "zig cc", "zig"),
        ("tcc", "tcc", "tcc"),
        ("cl", "cl", "msvc"),
    ]
    for exe_name, display_name, kind in candidates:
        hit = shutil.which(exe_name)
        if hit:
            return {"name": display_name, "path": str(Path(hit).resolve()), "kind": kind}
    return None


def _load_manifest(test_dir: Path) -> dict[str, Any] | None:
    manifest_path = test_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid host test manifest (expected JSON object): {manifest_path}")
    return data


def select_host_sources(
    project_root: str | Path,
    *,
    test_dir: str | Path = "tests/host",
    test_name: str | None = None,
) -> tuple[list[Path], list[Path], list[str]]:
    """Select C source files, include directories, and preprocessor defines for host tests."""
    root = Path(project_root).resolve()
    tdir = Path(test_dir) if Path(test_dir).is_absolute() else (root / test_dir)
    tdir = tdir.resolve()
    manifest = _load_manifest(tdir)

    extra_includes: list[Path] = []
    defines: list[str] = []
    sources: list[Path] = []

    if manifest is not None:
        for d in manifest.get("defines", []):
            if str(d).strip():
                defines.append(str(d).strip())
        for inc in manifest.get("include_dirs", []):
            p = (root / str(inc)).resolve()
            if p.is_dir():
                extra_includes.append(p)

        per_test = manifest.get("tests")
        explicit_list: list[str] | None = None
        if isinstance(per_test, dict) and test_name and test_name in per_test:
            entry = per_test[test_name]
            if isinstance(entry, list):
                explicit_list = [str(x) for x in entry]
            elif isinstance(entry, dict):
                if "sources" in entry:
                    explicit_list = [str(x) for x in entry["sources"]]
                for d in entry.get("defines", []):
                    if str(d).strip():
                        defines.append(str(d).strip())
                for inc in entry.get("include_dirs", []):
                    p = (root / str(inc)).resolve()
                    if p.is_dir():
                        extra_includes.append(p)

        if explicit_list is None and "sources" in manifest:
            explicit_list = [str(x) for x in manifest["sources"]]

        if explicit_list is not None:
            for rel in explicit_list:
                cand = (root / rel).resolve()
                if cand.is_file():
                    sources.append(cand)
        else:
            sources = _autodiscover_pure_sources(root)
    else:
        sources = _autodiscover_pure_sources(root)

    inc_dirs: list[Path] = []
    search_roots = _app_base_dirs(root)
    for sr in search_roots:
        for base_inc in (sr / "config", sr / "application", sr / "driver", sr / "include"):
            if base_inc.is_dir():
                res = base_inc.resolve()
                if res not in inc_dirs:
                    inc_dirs.append(res)
        app_dir = sr / "application"
        if app_dir.is_dir():
            for sub in sorted(p for p in app_dir.rglob("*") if p.is_dir()):
                resolved_sub = sub.resolve()
                if resolved_sub not in inc_dirs:
                    inc_dirs.append(resolved_sub)
    if tdir.is_dir() and tdir.resolve() not in inc_dirs:
        inc_dirs.append(tdir.resolve())
    for extra in extra_includes:
        if extra not in inc_dirs:
            inc_dirs.append(extra)

    return sources, inc_dirs, defines


def _autodiscover_pure_sources(root: Path) -> list[Path]:
    discovered: list[Path] = []
    for sr in _app_base_dirs(root):
        app_dir = sr / "application"
        if not app_dir.is_dir():
            continue
        candidates = sorted(p.resolve() for p in app_dir.rglob("*.c") if p.is_file())
        for c in candidates:
            if is_pure_host_source(c, root) and c not in discovered:
                discovered.append(c)
    return discovered


def build_compile_command(
    compiler_info: dict[str, str],
    test_file: Path,
    sources: list[Path],
    include_dirs: list[Path],
    output_bin: Path,
    *,
    defines: list[str] | None = None,
) -> list[str]:
    """Construct strict C11 compilation command for the discovered host compiler."""
    kind = compiler_info["kind"]
    comp_path = compiler_info["path"]
    defs = ["HOST_TEST=1", "HOST_UNIT_TEST=1", *(defines or [])]
    all_srcs = [str(test_file), *[str(s) for s in sources]]

    if kind == "msvc":
        cmd = [comp_path, "/nologo", "/std:c11", "/W4", "/WX"]
        cmd.extend(f"/D{d}" for d in defs)
        cmd.extend(f"/I{inc}" for inc in include_dirs)
        cmd.extend(all_srcs)
        cmd.append(f"/Fe:{output_bin}")
        return cmd

    if kind == "zig":
        cmd = [comp_path, "cc", "-std=c11", "-Wall", "-Wextra", "-Werror"]
    elif kind == "tcc":
        cmd = [comp_path, "-Wall", "-Werror"]
    else:
        cmd = [comp_path, "-std=c11", "-Wall", "-Wextra", "-Werror"]

    cmd.extend(f"-D{d}" for d in defs)
    for inc in include_dirs:
        cmd.extend(["-I", str(inc)])
    cmd.extend(all_srcs)
    cmd.extend(["-o", str(output_bin)])
    if os.name != "nt" and kind != "tcc":
        cmd.append("-lm")
    return cmd


def run_host_tests(
    project_root: str | Path,
    *,
    compiler: str | None = None,
    test_dir: str = "tests/host",
) -> dict[str, Any]:
    """Compile and execute native C11 host tests (`test_*.c`) against pure-business C sources."""
    root = Path(project_root).resolve()
    tdir = (Path(test_dir) if Path(test_dir).is_absolute() else (root / test_dir)).resolve()

    comp = find_host_c_compiler(compiler)
    if comp is None:
        return {
            "available": False,
            "compiler": None,
            "project_root": str(root),
            "test_dir": str(tdir),
            "tests_total": 0,
            "tests_passed": 0,
            "passed": False,
            "reason": "No host C compiler found",
            "results": [],
        }

    test_files = sorted(tdir.glob("test_*.c")) if tdir.is_dir() else []
    if not test_files:
        return {
            "available": True,
            "compiler": comp,
            "project_root": str(root),
            "test_dir": str(tdir),
            "tests_total": 0,
            "tests_passed": 0,
            "passed": False,
            "reason": f"No test_*.c files found in {tdir}",
            "results": [],
        }

    results: list[dict[str, Any]] = []
    passed_count = 0

    with tempfile.TemporaryDirectory(prefix="amf-host-test-") as tmp:
        tmp_path = Path(tmp)
        bin_suffix = ".exe" if os.name == "nt" else ""

        for test_c in test_files:
            sources, inc_dirs, defines = select_host_sources(root, test_dir=tdir, test_name=test_c.name)
            out_bin = tmp_path / f"{test_c.stem}{bin_suffix}"
            cmd = build_compile_command(comp, test_c, sources, inc_dirs, out_bin, defines=defines)

            t0 = time.perf_counter()
            try:
                cproc = subprocess.run(
                    cmd,
                    cwd=str(tmp_path),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                compile_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            except (OSError, subprocess.SubprocessError) as exc:
                compile_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                results.append(
                    {
                        "name": test_c.name,
                        "test_file": str(test_c),
                        "sources": [str(s) for s in sources],
                        "stage": "compile",
                        "compiled": False,
                        "passed": False,
                        "returncode": -1,
                        "compile_ms": compile_ms,
                        "elapsed_ms": compile_ms,
                        "stdout": "",
                        "stderr": str(exc),
                        "compile_cmd": cmd,
                    }
                )
                continue

            if cproc.returncode != 0:
                results.append(
                    {
                        "name": test_c.name,
                        "test_file": str(test_c),
                        "sources": [str(s) for s in sources],
                        "stage": "compile",
                        "compiled": False,
                        "passed": False,
                        "returncode": cproc.returncode,
                        "compile_ms": compile_ms,
                        "elapsed_ms": compile_ms,
                        "stdout": cproc.stdout,
                        "stderr": cproc.stderr,
                        "compile_cmd": cmd,
                    }
                )
                continue

            r0 = time.perf_counter()
            try:
                rproc = subprocess.run(
                    [str(out_bin)],
                    cwd=str(tmp_path),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                run_ms = round((time.perf_counter() - r0) * 1000.0, 2)
                ok = rproc.returncode == 0
                if ok:
                    passed_count += 1
                results.append(
                    {
                        "name": test_c.name,
                        "test_file": str(test_c),
                        "sources": [str(s) for s in sources],
                        "stage": "run",
                        "compiled": True,
                        "passed": ok,
                        "returncode": rproc.returncode,
                        "compile_ms": compile_ms,
                        "elapsed_ms": run_ms,
                        "stdout": rproc.stdout,
                        "stderr": rproc.stderr,
                        "compile_cmd": cmd,
                    }
                )
            except (OSError, subprocess.SubprocessError) as exc:
                run_ms = round((time.perf_counter() - r0) * 1000.0, 2)
                results.append(
                    {
                        "name": test_c.name,
                        "test_file": str(test_c),
                        "sources": [str(s) for s in sources],
                        "stage": "run",
                        "compiled": True,
                        "passed": False,
                        "returncode": -1,
                        "compile_ms": compile_ms,
                        "elapsed_ms": run_ms,
                        "stdout": "",
                        "stderr": str(exc),
                        "compile_cmd": cmd,
                    }
                )

    total = len(test_files)
    return {
        "available": True,
        "compiler": comp,
        "project_root": str(root),
        "test_dir": str(tdir),
        "tests_total": total,
        "tests_passed": passed_count,
        "passed": total > 0 and passed_count == total,
        "results": results,
    }
