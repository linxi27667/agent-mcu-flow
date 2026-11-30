"""Cross-platform embedded toolchain, debug probe, SVD, and project auto-detection."""
from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path
from typing import Any


def _find_first(candidates: list[Path | str | None]) -> str | None:
    for item in candidates:
        if not item:
            continue
        p = Path(item)
        if p.exists():
            return str(p.resolve())
    return None


def _which_or(names: list[str], fallbacks: list[Path | str | None] | None = None) -> str | None:
    for name in names:
        hit = shutil.which(name)
        if hit:
            return hit
    return _find_first(fallbacks or [])


def _find_cubeclt_root() -> Path | None:
    for parent in (Path(r"C:\ST"), Path("/opt/st")):
        if parent.is_dir():
            hits = sorted(parent.glob("STM32CubeCLT*"), reverse=True)
            for h in hits:
                if h.is_dir():
                    return h
    return None


def _find_segger_tools() -> dict[str, str]:
    found: dict[str, str] = {}
    tool_names = [
        ("jlink", ["JLink.exe", "JLinkExe"]),
        ("rtt_logger", ["JLinkRTTLogger.exe", "JLinkRTTLogger"]),
        ("rtt_client", ["JLinkRTTClient.exe", "JLinkRTTClient"]),
        ("gdb_server", ["JLinkGDBServerCL.exe", "JLinkGDBServerCLExe"]),
    ]
    roots: list[Path] = [
        Path(r"C:\Program Files\SEGGER\JLink"),
        Path(r"C:\Program Files (x86)\SEGGER\JLink"),
        Path("/opt/SEGGER/JLink"),
    ]
    for parent in (Path(r"C:\Program Files\SEGGER"), Path(r"C:\Program Files (x86)\SEGGER")):
        if parent.is_dir():
            roots.extend(sorted(parent.glob("JLink*"), reverse=True))
    for key, names in tool_names:
        hit = _which_or(names, [r / n for r in roots for n in names])
        if hit:
            found[key] = hit
    return found


def detect_environment(project_path: str | Path = ".") -> dict[str, Any]:
    root = Path(project_path).resolve()
    clt = _find_cubeclt_root()

    tools = {
        "python": shutil.which("python") or shutil.which("python3"),
        "cmake": _which_or(
            ["cmake"],
            [clt / "CMake/bin/cmake.exe" if clt else None, Path(r"C:\Program Files\CMake\bin\cmake.exe")],
        ),
        "ninja": _which_or(["ninja"], [clt / "Ninja/bin/ninja.exe" if clt else None]),
        "arm_gcc": _which_or(
            ["arm-none-eabi-gcc"],
            [clt / "GNU-tools-for-STM32/bin/arm-none-eabi-gcc.exe" if clt else None],
        ),
        "arm_gdb": _which_or(
            ["arm-none-eabi-gdb", "gdb-multiarch"],
            [clt / "GNU-tools-for-STM32/bin/arm-none-eabi-gdb.exe" if clt else None],
        ),
        "arm_addr2line": _which_or(
            ["arm-none-eabi-addr2line"],
            [clt / "GNU-tools-for-STM32/bin/arm-none-eabi-addr2line.exe" if clt else None],
        ),
        "stm32cubemx": _which_or(
            ["STM32CubeMX", "STM32CubeMX.exe"],
            [
                os.environ.get("STM32CUBEMX_EXE"),
                Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeMX\STM32CubeMX.exe"),
                Path(r"C:\ST\STM32CubeMX\STM32CubeMX.exe"),
                Path(r"D:\STM32CubeMX\STM32CubeMX.exe"),
            ],
        ),
        "stm32cubeclt": str(clt) if clt else None,
        "cube_programmer": _which_or(
            ["STM32_Programmer_CLI"],
            [
                clt / "STM32CubeProgrammer/bin/STM32_Programmer_CLI.exe" if clt else None,
                Path(r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin\STM32_Programmer_CLI.exe"),
            ],
        ),
        "keil_uv4": _find_first(
            [
                os.environ.get("KEIL_UV4_EXE"),
                Path(r"C:\Keil_v5\UV4\UV4.exe"),
                Path(r"C:\Keil\UV4\UV4.exe"),
                Path(r"D:\Keil_v5\UV4\UV4.exe"),
            ]
        ),
        "esp_idf": _find_first(
            [
                os.environ.get("IDF_PATH"),
                Path(r"C:\Espressif\frameworks\esp-idf-v6.0"),
                Path(r"C:\Espressif\frameworks\esp-idf-v5.5.3"),
                Path.home() / "esp/esp-idf",
            ]
        ),
        "probe_rs": shutil.which("probe-rs"),
        "openocd": shutil.which("openocd"),
        "cppcheck": shutil.which("cppcheck"),
    }

    skip = {".git", "build", ".venv", "node_modules", "__pycache__", "managed_components"}
    ioc_files: list[str] = []
    cmake_files: list[str] = []
    keil_files: list[str] = []
    idf_files: list[str] = []
    svd_files: list[str] = []

    if root.is_dir():
        for p in root.rglob("*"):
            if any(part in skip for part in p.relative_to(root).parts):
                continue
            if not p.is_file():
                continue
            low = p.name.lower()
            if low.endswith(".ioc") and len(ioc_files) < 20:
                ioc_files.append(str(p))
            elif low.endswith((".uvprojx", ".uvproj")) and len(keil_files) < 20:
                keil_files.append(str(p))
            elif low.endswith(".svd") and len(svd_files) < 20:
                svd_files.append(str(p))
            elif p.name == "CMakeLists.txt":
                parent = p.parent
                if (parent / "sdkconfig").is_file() or (parent / "sdkconfig.defaults").is_file():
                    if len(idf_files) < 20:
                        idf_files.append(str(p))
                elif len(cmake_files) < 20:
                    cmake_files.append(str(p))

    if clt and (clt / "STMicroelectronics_CMSIS_SVD").is_dir():
        svd_files.append(str(clt / "STMicroelectronics_CMSIS_SVD"))

    return {
        "host": platform.node(),
        "os": platform.system(),
        "project_path": str(root),
        "tools": tools,
        "jlink": _find_segger_tools(),
        "projects": {
            "ioc_files": sorted(ioc_files),
            "cmake_projects": sorted(cmake_files),
            "keil_projects": sorted(keil_files),
            "esp_idf_projects": sorted(idf_files),
            "svd_hints": sorted(set(svd_files)),
        },
    }
