"""Cross-platform embedded toolchain, debug probe, SVD, and project auto-detection."""
from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path
from typing import Any

from agent_mcu_flow.probe_rs import find_probe_rs, probe_rs_install_hints
from agent_mcu_flow.virtual_hil import probe_velxio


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


def _find_local_appdata_matches(glob_pattern: str) -> list[Path]:
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return []
    base = Path(local_app)
    if not base.is_dir():
        return []
    return sorted(base.glob(glob_pattern), reverse=True)


def _find_vs_ninja_candidates() -> list[Path]:
    out: list[Path] = []
    for prog_env in ("ProgramFiles(x86)", "ProgramFiles"):
        pf = os.environ.get(prog_env)
        if not pf:
            continue
        vs_root = Path(pf) / "Microsoft Visual Studio"
        if vs_root.is_dir():
            out.extend(sorted(vs_root.glob("**/CMake/Ninja/ninja.exe"), reverse=True))
    return out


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
    arm_gcc_env = os.environ.get("ARM_GCC_BIN")
    arm_gcc_bins = _find_local_appdata_matches("*/arm-gnu-toolchain*/bin")

    tools = {
        "python": shutil.which("python") or shutil.which("python3"),
        "cmake": _which_or(
            ["cmake"],
            [
                clt / "CMake/bin/cmake.exe" if clt else None,
                Path(r"C:\Program Files\CMake\bin\cmake.exe"),
            ],
        ),
        "ninja": _which_or(
            ["ninja"],
            [
                clt / "Ninja/bin/ninja.exe" if clt else None,
                *_find_vs_ninja_candidates(),
            ],
        ),
        "arm_gcc": _which_or(
            ["arm-none-eabi-gcc"],
            [
                Path(arm_gcc_env) / "arm-none-eabi-gcc.exe" if arm_gcc_env else None,
                clt / "GNU-tools-for-STM32/bin/arm-none-eabi-gcc.exe" if clt else None,
                *[b / "arm-none-eabi-gcc.exe" for b in arm_gcc_bins],
            ],
        ),
        "arm_gdb": _which_or(
            ["arm-none-eabi-gdb", "gdb-multiarch"],
            [
                Path(arm_gcc_env) / "arm-none-eabi-gdb.exe" if arm_gcc_env else None,
                clt / "GNU-tools-for-STM32/bin/arm-none-eabi-gdb.exe" if clt else None,
                *[b / "arm-none-eabi-gdb.exe" for b in arm_gcc_bins],
            ],
        ),
        "arm_addr2line": _which_or(
            ["arm-none-eabi-addr2line"],
            [
                Path(arm_gcc_env) / "arm-none-eabi-addr2line.exe" if arm_gcc_env else None,
                clt / "GNU-tools-for-STM32/bin/arm-none-eabi-addr2line.exe" if clt else None,
                *[b / "arm-none-eabi-addr2line.exe" for b in arm_gcc_bins],
            ],
        ),
        "stm32cubemx": _which_or(
            ["STM32CubeMX", "STM32CubeMX.exe"],
            [
                os.environ.get("STM32CUBEMX_EXE"),
                *_find_local_appdata_matches("Programs/STM32CubeMX/STM32CubeMX.exe"),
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
                *_find_local_appdata_matches("Keil_v5/UV4/UV4.exe"),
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
        "probe_rs": find_probe_rs(),
        "velxio_cli": shutil.which("velxio") or os.environ.get("VELXIO_CLI"),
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

    result: dict[str, Any] = {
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
    if not tools["probe_rs"]:
        result["probe_rs_install_hints"] = probe_rs_install_hints()
    vel_env = probe_velxio(probe_default_local=False)
    result["virtual_hil"] = {
        "virtual_backend_ready": True,
        "velxio_mode": vel_env["mode"],
        "velxio_available": vel_env["available"],
    }
    if not vel_env["available"]:
        result["velxio_setup_hints"] = vel_env["setup_hints"]
    return result
