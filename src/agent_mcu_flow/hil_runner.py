"""Cross-platform declarative HIL orchestrator driven by mcu_flow.json (stdlib only)."""
from __future__ import annotations

import json
import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cubemx import audit_ioc, parse_ioc, render_ioc_markdown
from agent_mcu_flow.dual_build import run_keil_build, sync_dual_build
from agent_mcu_flow.esp32 import audit_esp32_pinmap, decode_esp32_fault
from agent_mcu_flow.host_test import run_host_tests
from agent_mcu_flow.hygiene import check_repo_hygiene
from agent_mcu_flow.log_analyze import analyze_log
from agent_mcu_flow.pin_contract import audit_pin_contract
from agent_mcu_flow.probe_rs import (
    ProbeRsBackend,
    SafetyLockError,
    convert_probe_rs_rtt_to_jsonl,
    plan_probe_rs_download,
    plan_probe_rs_rtt_command,
)
from agent_mcu_flow.size_gate import evaluate_size_gate, resolve_memory_budget
from agent_mcu_flow.svd import (
    JLinkCommanderBackend,
    MockBackend,
    analyze_stm32_clock,
    discover_svd,
    find_segger_tool,
    read_and_assert_registers,
)
from agent_mcu_flow.virtual_hil import (
    SUPPORTED_HIL_BACKENDS,
    SUPPORTED_VIRTUAL_BACKENDS,
    VirtualScenarioBackend,
    check_virtual_flash_image,
    run_velxio_hil_session,
    run_virtual_hil_scenario,
)

SUPPORTED_TARGETS = {"stm32", "esp32", "mspm0"}
_ALLOWED_FLASH_BACKENDS = set(SUPPORTED_HIL_BACKENDS) | {"cube-programmer"}


def resolve_hw_backend_name(
    hw: dict[str, Any],
    override: str | None = None,
    virtual_hw: dict[str, Any] | None = None,
) -> str:
    """Resolve unified HIL backend (`probe-rs | jlink | openocd | pyocd | virtual | velxio`)."""
    vh = virtual_hw or {}
    if override:
        raw = override
    elif hw.get("backend"):
        raw = hw["backend"]
    elif hw.get("flasher"):
        raw = hw["flasher"]
    elif vh.get("enabled"):
        raw = vh.get("backend") or "virtual"
    else:
        raw = "jlink"
    name = str(raw).strip().lower()
    if name not in _ALLOWED_FLASH_BACKENDS:
        raise ValueError(
            f"Unsupported HIL backend '{raw}'; expected one of: {', '.join(SUPPORTED_HIL_BACKENDS)}"
        )
    return name


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_path(base_dir: Path, raw_path: str | Path) -> Path:
    p = Path(raw_path)
    return p.resolve() if p.is_absolute() else (base_dir / p).resolve()


def _write_json(path: Path, payload: Any) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return str(path)


def _write_text(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return str(path)


def _format_cmd_template(
    args: list[str],
    *,
    evidence_dir: Path,
    project_root: Path,
    device: str,
) -> list[str]:
    repl = {
        "evidence_dir": str(evidence_dir),
        "project_root": str(project_root),
        "device": device,
    }
    out: list[str] = []
    for item in args:
        text = str(item)
        for key, val in repl.items():
            text = text.replace("{" + key + "}", val)
        out.append(text)
    return out


def _plan_build_commands(base_dir: Path, build_cfg: dict[str, Any], evidence_dir: Path) -> list[list[str]]:
    system = str(build_cfg.get("system", "cmake")).strip().lower()
    preset = build_cfg.get("preset")
    build_dir_raw = build_cfg.get("dir", "build")
    build_dir = _resolve_path(base_dir, build_dir_raw)

    if system == "custom" and build_cfg.get("cmd"):
        raw_cmd = build_cfg["cmd"]
        if isinstance(raw_cmd, list) and raw_cmd and isinstance(raw_cmd[0], list):
            return [[str(a) for a in c] for c in raw_cmd]
        if isinstance(raw_cmd, list):
            return [[str(a) for a in raw_cmd]]
    if system in {"esp-idf", "idf", "espidf"}:
        cmd = ["idf.py"]
        if build_cfg.get("dir"):
            cmd += ["-B", str(build_dir)]
        cmd.append("build")
        return [cmd]
    if system == "keil":
        uvproj = str(build_cfg.get("project_file", "project.uvprojx"))
        uv4 = str(build_cfg.get("uv4_exe", "UV4.exe"))
        return [[uv4, "-b", str(_resolve_path(base_dir, uvproj)), "-j0", "-o", str(evidence_dir / "build.log")]]
    if preset:
        return [
            ["cmake", "--preset", str(preset)],
            ["cmake", "--build", "--preset", str(preset)],
        ]
    return [
        ["cmake", "-S", str(base_dir), "-B", str(build_dir), "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"],
        ["cmake", "--build", str(build_dir)],
    ]


def _locate_firmware_image(base_dir: Path, build_cfg: dict[str, Any], prefer_elf: bool = False) -> Path | None:
    for key in (("elf", "firmware", "hex") if prefer_elf else ("firmware", "elf", "hex")):
        raw = build_cfg.get(key)
        if raw:
            cand = _resolve_path(base_dir, raw)
            if cand.is_file():
                return cand
    search_dir = _resolve_path(base_dir, build_cfg.get("dir", "build"))
    if not search_dir.is_dir():
        return None
    exts = (".elf", ".axf") if prefer_elf else (".elf", ".hex", ".bin", ".axf")
    hits = sorted(
        (p for p in search_dir.rglob("*") if p.is_file() and p.suffix.lower() in exts and "CMakeFiles" not in p.parts),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return hits[0] if hits else None


def _plan_openocd_flash(device: str, hw: dict[str, Any], image_str: str) -> list[str]:
    iface_cfg = str(hw.get("openocd_interface") or "interface/cmsis-dap.cfg")
    target_cfg = str(hw.get("openocd_target") or f"target/{(device or 'stm32f4x').lower()[:7]}x.cfg")
    cmd = ["openocd"]
    for cfg_file in hw.get("openocd_cfg") or []:
        cmd += ["-f", str(cfg_file)]
    if not hw.get("openocd_cfg"):
        cmd += ["-f", iface_cfg, "-f", target_cfg]
    speed = hw.get("speed")
    if speed is not None:
        cmd += ["-c", f"adapter speed {int(speed)}"]
    cmd += ["-c", f"program {{{image_str}}} verify reset exit"]
    return cmd


def _plan_pyocd_flash(device: str, hw: dict[str, Any], image_str: str) -> list[str]:
    cmd = ["pyocd", "flash", "-t", device]
    if hw.get("probe_serial") or hw.get("probe"):
        cmd += ["-u", str(hw.get("probe") or hw.get("probe_serial"))]
    if hw.get("speed") is not None:
        cmd += ["-f", f"{int(hw['speed'])}k"]
    cmd.append(image_str)
    return cmd


def _plan_flash_commands(
    target: str,
    device: str,
    hw: dict[str, Any],
    base_dir: Path,
    build_cfg: dict[str, Any],
    evidence_dir: Path,
    backend_name: str | None = None,
) -> list[list[str]]:
    if target == "esp32" and not backend_name:
        port = str(hw.get("port", "<PORT>"))
        baud = str(hw.get("baud", 460800))
        return [["idf.py", "-p", port, "-b", baud, "flash"]]

    flasher = backend_name or resolve_hw_backend_name(hw)
    if target == "esp32" and flasher == "jlink" and not hw.get("backend") and not hw.get("flasher"):
        port = str(hw.get("port", "<PORT>"))
        baud = str(hw.get("baud", 460800))
        return [["idf.py", "-p", port, "-b", baud, "flash"]]

    image = _locate_firmware_image(base_dir, build_cfg)
    image_str = str(image) if image else str(_resolve_path(base_dir, build_cfg.get("elf") or f"{build_cfg.get('dir', 'build')}/firmware.elf"))
    iface = str(hw.get("interface", "SWD"))
    speed = str(hw.get("speed", 4000))
    probe = hw.get("probe") or hw.get("probe_serial")

    if flasher == "probe-rs":
        return [
            plan_probe_rs_download(
                image_str,
                device,
                probe=str(probe) if probe else None,
                protocol=str(hw.get("protocol") or iface).lower(),
                speed_khz=int(hw["speed"]) if hw.get("speed") is not None else None,
                connect_under_reset=bool(hw.get("connect_under_reset", False)),
                verify=bool(hw.get("verify", True)),
                preverify=bool(hw.get("preverify", False)),
                chip_erase=bool(hw.get("chip_erase", False)),
                restore_unwritten=bool(hw.get("restore_unwritten", False)),
                binary_format=hw.get("binary_format"),
                base_address=hw.get("base_address"),
                start=bool(hw.get("start", True)),
                allow_erase_all=bool(hw.get("allow_erase_all", False)),
            )
        ]

    if flasher == "openocd":
        return [_plan_openocd_flash(device, hw, image_str)]

    if flasher == "pyocd":
        return [_plan_pyocd_flash(device, hw, image_str)]

    if flasher == "cube-programmer":
        return [["STM32_Programmer_CLI", "-c", f"port={iface}", "-w", image_str, "-v", "-rst"]]

    jlink_bin = find_segger_tool("JLink.exe") or find_segger_tool("JLinkExe") or "JLinkExe"
    cmd = [jlink_bin]
    if probe:
        cmd += ["-USB", str(probe)]
    cmd += [
        "-Device",
        device,
        "-If",
        iface,
        "-Speed",
        speed,
        "-AutoConnect",
        "1",
        "-NoGui",
        "1",
        "-CommandFile",
        str(evidence_dir / "flash.jlink"),
        "-Log",
        str(evidence_dir / "flash.log"),
    ]
    return [cmd]


def _append_backend_cli_args(cmd: list[str], hw: dict[str, Any], backend_name: str) -> list[str]:
    probe_sel = hw.get("probe") or hw.get("probe_serial")
    if backend_name == "probe-rs":
        if probe_sel:
            cmd += ["--probe", str(probe_sel)]
        if hw.get("protocol"):
            cmd += ["--protocol", str(hw["protocol"]).lower()]
        elif hw.get("interface"):
            cmd += ["--protocol", str(hw["interface"]).lower()]
        if hw.get("speed") is not None:
            cmd += ["--speed", str(int(hw["speed"]))]
        if hw.get("connect_under_reset"):
            cmd.append("--connect-under-reset")
    else:
        if hw.get("probe_serial"):
            cmd += ["--usb-serial", str(hw["probe_serial"])]
    return cmd


def _plan_clock_command(device: str, hw: dict[str, Any], backend_name: str = "jlink") -> list[str]:
    cmd = ["agent-mcu", "clock-check", "--backend", backend_name, "--device", device]
    _append_backend_cli_args(cmd, hw, backend_name)
    if hw.get("hse_mhz") is not None:
        cmd += ["--hse-mhz", str(hw["hse_mhz"])]
    if hw.get("expect_sysclk_mhz") is not None:
        cmd += ["--expect-sysclk-mhz", str(hw["expect_sysclk_mhz"])]
    cmd.append("--json")
    return cmd


def _plan_svd_command(device: str, hw: dict[str, Any], base_dir: Path, backend_name: str = "jlink") -> list[str]:
    cmd = ["agent-mcu", "svd-read", "--backend", backend_name, "--device", device]
    _append_backend_cli_args(cmd, hw, backend_name)
    if hw.get("svd_path"):
        cmd += ["--svd", str(_resolve_path(base_dir, hw["svd_path"]))]
    cmd.append("--registers")
    cmd.extend(str(t) for t in hw.get("register_targets", []))
    for exp in hw.get("register_expect", []):
        cmd += ["--expect", str(exp)]
    cmd.append("--json")
    return cmd


def _plan_capture_command(
    target: str,
    device: str,
    hw: dict[str, Any],
    evidence_dir: Path,
    base_dir: Path,
    build_cfg: dict[str, Any],
    backend_name: str = "jlink",
) -> list[str]:
    log_out = str(evidence_dir / "capture.log")
    if target == "esp32" and backend_name not in {"probe-rs", "openocd", "pyocd"}:
        port = str(hw.get("port", "<PORT>"))
        baud = str(hw.get("baud", 115200))
        return ["idf.py", "-p", port, "-b", baud, "monitor"]
    if backend_name == "probe-rs":
        elf_path = _locate_firmware_image(base_dir, build_cfg, prefer_elf=True)
        rtt_ch = hw.get("rtt_channel", 0)
        up_channels = [int(c) for c in hw["rtt_up_channels"]] if hw.get("rtt_up_channels") else ([int(rtt_ch)] if rtt_ch is not None else None)
        return plan_probe_rs_rtt_command(
            mode="attach",
            chip=device or None,
            elf_path=elf_path,
            probe=str(hw.get("probe") or hw.get("probe_serial")) if (hw.get("probe") or hw.get("probe_serial")) else None,
            protocol=str(hw.get("protocol") or hw.get("interface", "swd")).lower(),
            speed_khz=int(hw["speed"]) if hw.get("speed") is not None else None,
            connect_under_reset=bool(hw.get("connect_under_reset", False)),
            scan_region=str(hw.get("scan_region", "ram")),
            rtt_up_channels=up_channels,
            rtt_channel_mode=str(hw.get("rtt_channel_mode", "no-block-skip")),
        )
    if backend_name == "openocd":
        iface_cfg = str(hw.get("openocd_interface") or "interface/cmsis-dap.cfg")
        target_cfg = str(hw.get("openocd_target") or f"target/{(device or 'stm32f4x').lower()[:7]}x.cfg")
        return ["openocd", "-f", iface_cfg, "-f", target_cfg, "-c", "init; rtt setup 0x20000000 0x20000 \"SEGGER RTT\"; rtt start"]
    if backend_name == "pyocd":
        cmd = ["pyocd", "rtt", "-t", device]
        if hw.get("probe") or hw.get("probe_serial"):
            cmd += ["-u", str(hw.get("probe") or hw.get("probe_serial"))]
        return cmd
    rtt_bin = find_segger_tool("JLinkRTTLogger.exe") or find_segger_tool("JLinkRTTLogger") or "JLinkRTTLogger"
    cmd = [
        rtt_bin,
        "-Device",
        device,
        "-If",
        str(hw.get("interface", "SWD")),
        "-Speed",
        str(hw.get("speed", 4000)),
    ]
    if hw.get("probe_serial"):
        cmd += ["-USB", str(hw["probe_serial"])]
    cmd += ["-RTTChannel", str(hw.get("rtt_channel", 0)), log_out]
    return cmd


def _parse_gnu_size(output: str) -> dict[str, int] | None:
    for line in output.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+[0-9a-fA-F]+\s+\S+", line)
        if m:
            text_b, data_b, bss_b = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return {
                "text": text_b,
                "data": data_b,
                "bss": bss_b,
                "flash_bytes": text_b + data_b,
                "ram_bytes": data_b + bss_b,
            }
    return None


def _render_report_markdown(manifest: dict[str, Any]) -> str:
    mode = manifest["mode"]
    summary = manifest["summary"]
    hw_badge = (
        "VERIFIED"
        if manifest["hardware_verified"]
        else (
            "NOT VERIFIED (virtual simulation only)"
            if manifest.get("simulation_backend")
            else ("SKIPPED (not verified on target hardware)" if (mode["dry_run"] or mode["skip_hardware"]) else "NOT VERIFIED")
        )
    )
    virt_badge = (
        "VERIFIED"
        if manifest.get("virtual_verified")
        else ("NOT APPLICABLE (physical backend)" if not manifest.get("simulation_backend") else ("SKIPPED" if (mode["dry_run"] or mode["skip_hardware"]) else "NOT VERIFIED"))
    )

    lines = [
        f"# HIL Verification Report: {manifest['project']}",
        "",
        "## Overview",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Project | `{manifest['project']}` |",
        f"| Target / Device | `{manifest['target']}` / `{manifest['device']}` |",
        f"| Backend | `{manifest.get('backend', 'jlink')}` |",
        f"| Mode | `dry_run={mode['dry_run']}`, `skip_hardware={mode['skip_hardware']}`, `confirm_output_safe={mode['confirm_output_safe']}` |",
        f"| Overall Status | **{manifest['status'].upper()}** (`passed={manifest['passed']}`) |",
        f"| Software Gates | {'PASSED' if manifest['software_gates_passed'] else 'FAILED'} |",
        f"| Hardware Verification | **{hw_badge}** |",
        f"| Virtual Verification | **{virt_badge}** |",
        f"| Started / Finished (UTC) | `{manifest['started_at']}` -> `{manifest['finished_at']}` ({manifest['total_elapsed_ms']} ms) |",
        f"| Stage Counts | total={summary['total']}, passed={summary['passed']}, failed={summary['failed']}, skipped={summary['skipped']} |",
        "",
        "## Stage Summary",
        "",
        "| Stage | Kind | Status | Elapsed (ms) | Summary |",
        "|---|---|---|---|---|",
    ]
    for st in manifest["stages"]:
        lines.append(
            f"| `{st['name']}` | `{st['kind']}` | **{st['status'].upper()}** | {st['elapsed_ms']} | {st['summary']} |"
        )

    lines += ["", "## Stage Details", ""]
    for st in manifest["stages"]:
        lines.append(f"### {st['name']} ({st['status'].upper()})")
        lines.append("")
        lines.append(f"- Kind: `{st['kind']}`")
        lines.append(f"- Elapsed: `{st['elapsed_ms']} ms`")
        lines.append(f"- Summary: {st['summary']}")
        if st.get("error"):
            lines.append(f"- Error: `{st['error']}`")
        if st.get("planned_commands"):
            lines.append("- Planned commands:")
            for cmd in st["planned_commands"]:
                lines.append(f"  - `{' '.join(str(x) for x in cmd)}`")
        if st.get("artifacts"):
            lines.append("- Artifacts:")
            for art in st["artifacts"]:
                lines.append(f"  - `{Path(art).name}`")
        lines.append("")

    lines += ["## Evidence Artifacts", ""]
    for art in manifest["artifacts"]:
        lines.append(f"- `{Path(art).name}`")
    lines.append("")
    return "\n".join(lines)


def _finalize_and_write_bundle(
    *,
    cfg_path: Path,
    base_dir: Path,
    ev_dir: Path,
    project: str,
    target: str,
    device: str,
    dry_run: bool,
    skip_hardware: bool,
    confirm_output_safe: bool,
    started_at: str,
    t_start: float,
    stages: list[dict[str, Any]],
    artifacts: list[str],
    backend: str = "jlink",
    simulation_backend: str | None = None,
    safety_blocked: bool = False,
    top_error: str | None = None,
) -> dict[str, Any]:
    finished_at = _utc_now_iso()
    total_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

    passed_n = sum(1 for s in stages if s["status"] == "passed")
    failed_n = sum(1 for s in stages if s["status"] == "failed")
    skipped_n = sum(1 for s in stages if s["status"] == "skipped")

    sw_stages = [s for s in stages if s["kind"] in {"software", "build"}]
    hw_stages = [s for s in stages if s["kind"] == "hardware"]
    virt_stages = [s for s in stages if s["kind"] == "virtual"]

    software_gates_passed = all(s["status"] != "failed" for s in sw_stages)
    is_virtual = simulation_backend is not None
    hardware_verified = (
        not is_virtual
        and not dry_run
        and not skip_hardware
        and not safety_blocked
        and len(hw_stages) > 0
        and all(s["status"] == "passed" for s in hw_stages)
    )
    virtual_verified = (
        is_virtual
        and not dry_run
        and not skip_hardware
        and len(virt_stages) > 0
        and all(s["status"] == "passed" for s in virt_stages)
    )

    if safety_blocked:
        status = "safety_blocked"
        overall_passed = False
    elif failed_n > 0:
        status = "failed"
        overall_passed = False
    elif (hw_stages and any(s["status"] == "skipped" for s in hw_stages)) or (
        virt_stages and any(s["status"] == "skipped" for s in virt_stages)
    ):
        status = "dry_run_passed" if dry_run else "software_only_passed"
        overall_passed = True
    else:
        status = "virtual_passed" if virtual_verified else "passed"
        overall_passed = True

    manifest_path = ev_dir / "manifest.json"
    report_path = ev_dir / "report.md"
    all_artifacts = list(dict.fromkeys([*artifacts, str(manifest_path), str(report_path)]))

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "project": project,
        "target": target,
        "device": device,
        "backend": backend,
        "simulation_backend": simulation_backend,
        "config_path": str(cfg_path),
        "project_root": str(base_dir),
        "evidence_dir": str(ev_dir),
        "mode": {
            "dry_run": dry_run,
            "skip_hardware": skip_hardware,
            "confirm_output_safe": confirm_output_safe,
        },
        "started_at": started_at,
        "finished_at": finished_at,
        "total_elapsed_ms": total_ms,
        "status": status,
        "passed": overall_passed,
        "software_gates_passed": software_gates_passed,
        "hardware_verified": hardware_verified,
        "virtual_verified": virtual_verified,
        "safety_blocked": safety_blocked,
        "error": top_error,
        "summary": {
            "total": len(stages),
            "passed": passed_n,
            "failed": failed_n,
            "skipped": skipped_n,
        },
        "stages": stages,
        "artifacts": all_artifacts,
        "manifest_path": str(manifest_path),
        "report_path": str(report_path),
    }

    _write_json(manifest_path, manifest)
    _write_text(report_path, _render_report_markdown(manifest))
    return manifest


def run_hil_flow(
    config_path: str | Path,
    *,
    confirm_output_safe: bool = False,
    dry_run: bool = False,
    skip_hardware: bool = False,
    evidence_dir: str | Path | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    """Execute a declarative mcu_flow.json HIL workflow and emit manifest.json + report.md."""
    cfg_path = Path(config_path).resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"HIL config file not found: {cfg_path}")

    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(cfg, dict):
        raise ValueError("mcu_flow.json must contain a JSON object")

    project = str(cfg.get("project") or cfg_path.parent.name or "mcu_project")
    target = str(cfg.get("target") or "stm32").strip().lower()
    if target not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported target '{target}'; expected one of: {', '.join(sorted(SUPPORTED_TARGETS))}")
    device = str(cfg.get("device") or "")

    base_dir = _resolve_path(cfg_path.parent, cfg["project_root"]) if cfg.get("project_root") else cfg_path.parent
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    ev_dir = Path(evidence_dir).resolve() if evidence_dir is not None else (base_dir / "evidence" / f"hil-{stamp}").resolve()
    ev_dir.mkdir(parents=True, exist_ok=True)

    build_cfg: dict[str, Any] = dict(cfg.get("build") or {})
    gates: dict[str, Any] = dict(cfg.get("gates") or {})
    hw: dict[str, Any] = dict(cfg.get("hardware") or {})
    virtual_hw: dict[str, Any] = dict(cfg.get("virtual_hardware") or {})
    backend_name = resolve_hw_backend_name(hw, override=backend, virtual_hw=virtual_hw)
    is_virtual = backend_name in SUPPORTED_VIRTUAL_BACKENDS
    simulation_backend = backend_name if is_virtual else None
    ext_capture_raw = cfg.get("external_capture_cmd")
    ext_capture_cmd: list[str] = (
        _format_cmd_template(list(ext_capture_raw), evidence_dir=ev_dir, project_root=base_dir, device=device)
        if ext_capture_raw
        else []
    )

    started_at = _utc_now_iso()
    t_start = time.perf_counter()
    stages: list[dict[str, Any]] = []
    artifacts: list[str] = []

    flash_requested = (not is_virtual) and bool(hw) and hw.get("flash", True) is not False

    # Enforce hardware safety lock up-front when real flashing is requested
    if flash_requested and not dry_run and not skip_hardware and not confirm_output_safe:
        flash_cmds = _plan_flash_commands(
            target, device, hw, base_dir, build_cfg, ev_dir, backend_name=backend_name
        )
        msg = (
            "Safety lock engaged: flashing target hardware requires confirm_output_safe=True "
            "after confirming motors, relays, and power outputs are safe (or pass dry_run=True / skip_hardware=True)."
        )
        stages.append(
            {
                "name": "flash",
                "kind": "hardware",
                "status": "failed",
                "elapsed_ms": 0.0,
                "summary": "Blocked by safety lock (confirm_output_safe=False)",
                "planned_commands": flash_cmds,
                "artifacts": [],
                "details": {"safety_lock": True},
                "error": msg,
            }
        )
        _finalize_and_write_bundle(
            cfg_path=cfg_path,
            base_dir=base_dir,
            ev_dir=ev_dir,
            project=project,
            target=target,
            device=device,
            dry_run=dry_run,
            skip_hardware=skip_hardware,
            confirm_output_safe=confirm_output_safe,
            started_at=started_at,
            t_start=t_start,
            stages=stages,
            artifacts=artifacts,
            backend=backend_name,
            safety_blocked=True,
            top_error=msg,
        )
        raise SafetyLockError(msg)

    # ==================== 1. Software Gates (Real Mode) ====================

    if gates.get("repo_hygiene"):
        st_t0 = time.perf_counter()
        hyg_cfg = gates["repo_hygiene"] if isinstance(gates["repo_hygiene"], dict) else {}
        rep = check_repo_hygiene(
            base_dir,
            expected_ioc=hyg_cfg.get("expected_ioc"),
            allow_multiple_iocs=bool(hyg_cfg.get("allow_multiple_iocs", False)),
            bridge_checks=hyg_cfg.get("bridge_checks"),
            check_duplicates=bool(hyg_cfg.get("check_duplicates", True)),
        )
        art = _write_json(ev_dir / "repo_hygiene.json", rep)
        artifacts.append(art)
        ok = bool(rep["passed"])
        stages.append(
            {
                "name": "repo_hygiene",
                "kind": "software",
                "status": "passed" if ok else "failed",
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": f"iocs={len(rep['ioc_files'])}, errors={rep['errors']}, warnings={rep['warnings']}",
                "planned_commands": [["agent-mcu", "repo-hygiene", str(base_dir), "--json"]],
                "artifacts": [art],
                "details": {"errors": rep["errors"], "warnings": rep["warnings"]},
                "error": None if ok else f"Repository hygiene failed with {rep['errors']} error(s)",
            }
        )

    if gates.get("build_sync"):
        bs_cfg = gates["build_sync"] if isinstance(gates["build_sync"], dict) else {}
        bs_app = _resolve_path(base_dir, bs_cfg.get("app_dir", "app"))
        planned_bs = [["agent-mcu", "build-sync", str(bs_app), "--json"]]
        if dry_run:
            stages.append(
                {
                    "name": "build_sync",
                    "kind": "software",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": "Skipped (dry_run); dual-build sync not executed",
                    "planned_commands": planned_bs,
                    "artifacts": [],
                    "details": {"reason": "dry_run"},
                    "error": None,
                }
            )
        else:
            st_t0 = time.perf_counter()
            rep = sync_dual_build(
                bs_app,
                sources_file=_resolve_path(base_dir, bs_cfg["sources_file"]) if bs_cfg.get("sources_file") else None,
                uvprojx_path=_resolve_path(base_dir, bs_cfg["uvprojx"]) if bs_cfg.get("uvprojx") else None,
                ioc_path=_resolve_path(base_dir, bs_cfg["ioc_path"]) if bs_cfg.get("ioc_path") else None,
                hardware_spec=_resolve_path(base_dir, bs_cfg["hardware_spec"]) if bs_cfg.get("hardware_spec") else None,
                snapshot_md=_resolve_path(base_dir, bs_cfg["snapshot_md"]) if bs_cfg.get("snapshot_md") else None,
            )
            art = _write_json(ev_dir / "build_sync.json", rep)
            artifacts.append(art)
            ok = bool(rep["passed"])
            stages.append(
                {
                    "name": "build_sync",
                    "kind": "software",
                    "status": "passed" if ok else "failed",
                    "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                    "summary": f"cubemx_c={rep['cubemx_c_count']}, dups_removed={rep['duplicates_removed']}",
                    "planned_commands": planned_bs,
                    "artifacts": [art],
                    "details": rep,
                    "error": None if ok else "Dual-build sync failed IOC audit",
                }
            )

    if gates.get("arch_check"):
        st_t0 = time.perf_counter()
        arch_root = _resolve_path(base_dir, gates.get("arch_root", ".")) if gates.get("arch_root") else base_dir
        explicit_style = bool(gates.get("arch_explicit_style", False))
        rep = scan_architecture(arch_root, check_explicit_style=explicit_style)
        art = _write_json(ev_dir / "arch_check.json", rep)
        artifacts.append(art)
        strict = bool(gates.get("arch_strict", False))
        ok = rep["errors"] == 0 and (not strict or rep["warnings"] == 0)
        stages.append(
            {
                "name": "arch_check",
                "kind": "software",
                "status": "passed" if ok else "failed",
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": f"files={rep['files']}, errors={rep['errors']}, warnings={rep['warnings']}",
                "planned_commands": [["agent-mcu", "arch-check", str(arch_root), "--json"]],
                "artifacts": [art],
                "details": {"files": rep["files"], "errors": rep["errors"], "warnings": rep["warnings"]},
                "error": None if ok else f"Architecture gate failed (errors={rep['errors']}, warnings={rep['warnings']})",
            }
        )

    if gates.get("ioc_path"):
        st_t0 = time.perf_counter()
        ioc_p = _resolve_path(base_dir, gates["ioc_path"])
        spec_p = _resolve_path(base_dir, gates["hardware_spec"]) if gates.get("hardware_spec") else None
        spec_data = json.loads(spec_p.read_text(encoding="utf-8-sig")) if (spec_p and spec_p.is_file()) else None
        parsed = parse_ioc(ioc_p)
        issues = audit_ioc(
            parsed,
            spec_data,
            require_cmake=bool(gates.get("require_cmake", False)),
            require_under_root=bool(gates.get("require_under_root", False)),
        )
        err_cnt = sum(1 for item in issues if item["level"] == "E")
        warn_cnt = sum(1 for item in issues if item["level"] == "W")
        art_json = _write_json(ev_dir / "ioc_audit.json", {"parsed": parsed, "issues": issues, "errors": err_cnt})
        art_md = _write_text(ev_dir / "ioc_snapshot.md", render_ioc_markdown(parsed, issues))
        artifacts.extend([art_json, art_md])
        ok = err_cnt == 0
        stages.append(
            {
                "name": "ioc_audit",
                "kind": "software",
                "status": "passed" if ok else "failed",
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": f"mcu={parsed['mcu']['name']}, errors={err_cnt}, warnings={warn_cnt}",
                "planned_commands": [["agent-mcu", "ioc-audit", str(ioc_p), "--json"]],
                "artifacts": [art_json, art_md],
                "details": {"errors": err_cnt, "warnings": warn_cnt, "swd_enabled": parsed["swd_enabled"]},
                "error": None if ok else f"CubeMX .ioc audit failed with {err_cnt} error(s)",
            }
        )

    if gates.get("pin_audit"):
        st_t0 = time.perf_counter()
        pa_cfg = gates["pin_audit"] if isinstance(gates["pin_audit"], dict) else {}
        truth_p = _resolve_path(base_dir, pa_cfg.get("truth", "docs/hardware_spec.json"))
        fw_p = _resolve_path(base_dir, pa_cfg.get("firmware", "."))
        rep = audit_pin_contract(truth_p, fw_p, strict_missing=bool(pa_cfg.get("strict_missing", False)))
        art = _write_json(ev_dir / "pin_audit.json", rep)
        artifacts.append(art)
        ok = bool(rep["passed"])
        stages.append(
            {
                "name": "pin_audit",
                "kind": "software",
                "status": "passed" if ok else "failed",
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": f"matched={rep['matched_count']}/{rep['truth_pin_count']}, errors={rep['errors']}, warnings={rep['warnings']}",
                "planned_commands": [["agent-mcu", "pin-audit", str(truth_p), str(fw_p), "--json"]],
                "artifacts": [art],
                "details": {"errors": rep["errors"], "warnings": rep["warnings"], "matched_count": rep["matched_count"]},
                "error": None if ok else f"Pin contract audit failed with {rep['errors']} error(s)",
            }
        )

    if gates.get("pinmap_path"):
        st_t0 = time.perf_counter()
        pinmap_p = _resolve_path(base_dir, gates["pinmap_path"])
        pinmap_data = json.loads(pinmap_p.read_text(encoding="utf-8-sig"))
        rep = audit_esp32_pinmap(pinmap_data)
        art = _write_json(ev_dir / "esp_pin_audit.json", rep)
        artifacts.append(art)
        ok = bool(rep["passed"])
        stages.append(
            {
                "name": "esp_pin_audit",
                "kind": "software",
                "status": "passed" if ok else "failed",
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": f"variant={rep['variant']}, pins={rep['pin_count']}, errors={rep['errors']}, warnings={rep['warnings']}",
                "planned_commands": [["agent-mcu", "esp-pin-audit", str(pinmap_p), "--json"]],
                "artifacts": [art],
                "details": {"variant": rep["variant"], "errors": rep["errors"], "warnings": rep["warnings"]},
                "error": None if ok else f"ESP32 pinmap audit failed with {rep['errors']} error(s)",
            }
        )

    if gates.get("host_test"):
        st_t0 = time.perf_counter()
        tdir_rel = str(gates.get("host_test_dir", "tests/host"))
        rep = run_host_tests(base_dir, compiler=gates.get("host_compiler"), test_dir=tdir_rel)
        art = _write_json(ev_dir / "host_test.json", rep)
        artifacts.append(art)
        optional_host = str(gates.get("host_test")).strip().lower() == "optional"
        if rep["passed"]:
            st_status = "passed"
            st_err = None
            st_summary = f"passed={rep['tests_passed']}/{rep['tests_total']} ({rep['compiler']['name']})"
        elif not rep["available"] and optional_host:
            st_status = "skipped"
            st_err = None
            st_summary = f"Skipped: {rep.get('reason', 'No host C compiler found')}"
        else:
            st_status = "failed"
            st_err = rep.get("reason") or f"Host tests failed ({rep['tests_passed']}/{rep['tests_total']})"
            st_summary = st_err
        stages.append(
            {
                "name": "host_test",
                "kind": "software",
                "status": st_status,
                "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                "summary": st_summary,
                "planned_commands": [["agent-mcu", "host-test", str(base_dir), "--test-dir", tdir_rel]],
                "artifacts": [art],
                "details": {
                    "available": rep["available"],
                    "tests_total": rep["tests_total"],
                    "tests_passed": rep["tests_passed"],
                },
                "error": st_err,
            }
        )

    # ==================== 2. Build & Size Gate ====================

    if build_cfg:
        build_cmds = _plan_build_commands(base_dir, build_cfg, ev_dir)
        if dry_run:
            stages.append(
                {
                    "name": "build",
                    "kind": "build",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": f"Skipped (dry_run); system={build_cfg.get('system', 'cmake')}",
                    "planned_commands": build_cmds,
                    "artifacts": [],
                    "details": {"reason": "dry_run"},
                    "error": None,
                }
            )
        else:
            st_t0 = time.perf_counter()
            log_chunks: list[str] = []
            build_ok = True
            build_err: str | None = None
            for cmd in build_cmds:
                try:
                    proc = subprocess.run(cmd, cwd=str(base_dir), capture_output=True, text=True, timeout=300)
                    log_chunks.append(f"$ {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}\n")
                    if proc.returncode != 0:
                        build_ok = False
                        build_err = f"Build command exited with code {proc.returncode}: {' '.join(cmd)}"
                        break
                except (OSError, subprocess.SubprocessError) as exc:
                    log_chunks.append(f"$ {' '.join(cmd)}\n[ERROR] {exc}\n")
                    build_ok = False
                    build_err = str(exc)
                    break
            art_log = _write_text(ev_dir / "build.log", "\n".join(log_chunks))
            artifacts.append(art_log)
            stages.append(
                {
                    "name": "build",
                    "kind": "build",
                    "status": "passed" if build_ok else "failed",
                    "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                    "summary": "Build succeeded" if build_ok else (build_err or "Build failed"),
                    "planned_commands": build_cmds,
                    "artifacts": [art_log],
                    "details": {"system": build_cfg.get("system", "cmake")},
                    "error": build_err,
                }
            )

    if gates.get("keil_build"):
        kb_cfg = gates["keil_build"] if isinstance(gates["keil_build"], dict) else {}
        uvp = _resolve_path(base_dir, kb_cfg["uvprojx"])
        planned_keil = [["agent-mcu", "keil-build", str(uvp), "--json"]]
        if dry_run:
            stages.append(
                {
                    "name": "keil_build",
                    "kind": "build",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": "Skipped (dry_run); Keil UV4 build not executed",
                    "planned_commands": planned_keil,
                    "artifacts": [],
                    "details": {"reason": "dry_run"},
                    "error": None,
                }
            )
        else:
            st_t0 = time.perf_counter()
            rep = run_keil_build(
                uvp,
                uv4_exe=kb_cfg.get("uv4_exe"),
                target=kb_cfg.get("target"),
                rebuild=bool(kb_cfg.get("rebuild", False)),
                log_path=ev_dir / "keil_build.log",
            )
            art = _write_json(ev_dir / "keil_build.json", rep)
            artifacts.append(art)
            if not rep["available"] and kb_cfg.get("optional", True):
                kb_status = "skipped"
                kb_err = None
                kb_summary = f"Skipped: {rep.get('reason', 'UV4.exe not available')}"
            elif rep["passed"]:
                kb_status = "passed"
                kb_err = None
                kb_summary = f"0 Error(s), {rep.get('warnings', 0)} Warning(s)"
            else:
                kb_status = "failed"
                kb_err = rep.get("reason") or f"Keil build failed ({rep.get('errors', 1)} error(s))"
                kb_summary = kb_err
            stages.append(
                {
                    "name": "keil_build",
                    "kind": "build",
                    "status": kb_status,
                    "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                    "summary": kb_summary,
                    "planned_commands": planned_keil,
                    "artifacts": [art],
                    "details": rep,
                    "error": kb_err,
                }
            )

    if gates.get("size_gate"):
        sg_cfg = gates["size_gate"] if isinstance(gates["size_gate"], dict) else {}
        norm_sg = resolve_memory_budget(sg_cfg)
        elf_path = _resolve_path(base_dir, sg_cfg["elf"]) if sg_cfg.get("elf") else _locate_firmware_image(base_dir, build_cfg, prefer_elf=True)
        b_dir = _resolve_path(base_dir, sg_cfg.get("build_dir") or build_cfg.get("dir", "build"))
        map_path = _resolve_path(base_dir, sg_cfg["map"]) if sg_cfg.get("map") else None
        planned_size = [["agent-mcu", "size-gate", "--elf", str(elf_path or "<firmware.elf>"), "--build-dir", str(b_dir)]]
        if dry_run and (elf_path is None or not elf_path.is_file()):
            stages.append(
                {
                    "name": "size_gate",
                    "kind": "software",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": "Skipped (dry_run; ELF not present yet)",
                    "planned_commands": planned_size,
                    "artifacts": [],
                    "details": {"reason": "dry_run"},
                    "error": None,
                }
            )
        else:
            st_t0 = time.perf_counter()
            if elf_path is None or not elf_path.is_file():
                stages.append(
                    {
                        "name": "size_gate",
                        "kind": "software",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": "ELF binary not found for size gate",
                        "planned_commands": planned_size,
                        "artifacts": [],
                        "details": {},
                        "error": "ELF binary not found for size_gate",
                    }
                )
            else:
                try:
                    rep = evaluate_size_gate(
                        elf_path=elf_path,
                        build_dir=b_dir if b_dir.is_dir() else None,
                        map_path=map_path if (map_path and map_path.is_file()) else None,
                        mcu=sg_cfg.get("mcu") or device or None,
                        flash_kb=norm_sg.get("flash_kb"),
                        ram_kb=norm_sg.get("ram_kb"),
                        max_flash_pct=float(norm_sg.get("max_flash_pct", 85.0)),
                        max_ram_pct=float(norm_sg.get("max_ram_pct", 85.0)),
                        max_func_stack=int(norm_sg.get("max_func_stack_bytes", 512)),
                        forbid_dynamic_stack=bool(sg_cfg.get("forbid_dynamic_stack", True)),
                        dma_allowed_ranges=norm_sg.get("dma_allowed_ranges"),
                        dma_forbidden_ranges=norm_sg.get("dma_forbidden_ranges"),
                        dma_symbols=norm_sg.get("dma_symbols"),
                    )
                    art_sz = _write_json(ev_dir / "size_gate.json", rep)
                    artifacts.append(art_sz)
                    ok = bool(rep["passed"])
                    fl_b = (rep.get("flash") or {}).get("bytes", 0)
                    rm_b = (rep.get("ram") or {}).get("bytes", 0)
                    max_stk = rep["stack_top10"][0]["bytes"] if rep.get("stack_top10") else 0
                    stages.append(
                        {
                            "name": "size_gate",
                            "kind": "software",
                            "status": "passed" if ok else "failed",
                            "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                            "summary": f"flash={fl_b}B, ram={rm_b}B, max_func_stack={max_stk}B",
                            "planned_commands": planned_size,
                            "artifacts": [art_sz],
                            "details": {"flash": rep.get("flash"), "ram": rep.get("ram"), "violations": rep.get("violations")},
                            "error": None if ok else "; ".join(v["message"] for v in rep.get("violations", [])),
                        }
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    stages.append(
                        {
                            "name": "size_gate",
                            "kind": "software",
                            "status": "failed",
                            "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                            "summary": f"size_gate error: {exc}",
                            "planned_commands": planned_size,
                            "artifacts": [],
                            "details": {},
                            "error": str(exc),
                        }
                    )

    # ==================== 3. Hardware or Virtual Simulation Stages ====================

    skip_reason = "dry_run" if dry_run else ("skip_hardware" if skip_hardware else None)

    if is_virtual:
        # Build merged virtual configuration preserving project/build/hardware assertions
        merged_virt: dict[str, Any] = {
            "project": project,
            "target": target,
            "device": device,
            "build": build_cfg,
            "hardware": hw,
            **virtual_hw,
        }
        if virtual_hw.get("scenario_path"):
            sc_p = _resolve_path(base_dir, virtual_hw["scenario_path"])
            sc_data = json.loads(sc_p.read_text(encoding="utf-8-sig"))
            if isinstance(sc_data, dict):
                merged_virt = {**sc_data, **{k: v for k, v in merged_virt.items() if k != "scenario_path"}}

        fw_candidate = _locate_firmware_image(base_dir, build_cfg, prefer_elf=True) or (
            _resolve_path(base_dir, virtual_hw["firmware_path"]) if virtual_hw.get("firmware_path") else None
        )
        planned_virt_cmd = ["agent-mcu", "virtual-hil", str(cfg_path), "--backend", backend_name, "--out-dir", str(ev_dir), "--json"]

        if skip_reason is not None:
            stages.append(
                {
                    "name": "virtual_flash_check",
                    "kind": "virtual",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": f"Skipped ({skip_reason}); virtual flash image check not executed",
                    "planned_commands": [planned_virt_cmd],
                    "artifacts": [],
                    "details": {"reason": skip_reason, "simulation_backend": backend_name},
                    "error": None,
                }
            )
            stages.append(
                {
                    "name": "virtual_sim",
                    "kind": "virtual",
                    "status": "skipped",
                    "elapsed_ms": 0.0,
                    "summary": f"Skipped ({skip_reason}); virtual simulation ({backend_name}) not executed",
                    "planned_commands": [planned_virt_cmd],
                    "artifacts": [],
                    "details": {"reason": skip_reason, "simulation_backend": backend_name},
                    "error": None,
                }
            )
        else:
            st_t0 = time.perf_counter()
            allow_missing = bool(virtual_hw.get("allow_missing_image", True if fw_candidate is None else False))
            fc = check_virtual_flash_image(
                fw_candidate,
                target=target,
                base_address=virtual_hw.get("base_address"),
                allow_missing_image=allow_missing,
            )
            art_fc = _write_json(ev_dir / "virtual_flash_check.json", fc)
            artifacts.append(art_fc)
            stages.append(
                {
                    "name": "virtual_flash_check",
                    "kind": "virtual",
                    "status": "passed" if fc["passed"] else "failed",
                    "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                    "summary": f"format={fc['format']}, image_present={fc['image_present']}, arch={fc.get('arch') or 'n/a'}",
                    "planned_commands": [planned_virt_cmd],
                    "artifacts": [art_fc],
                    "details": fc,
                    "error": None if fc["passed"] else "; ".join(fc.get("errors") or ["Virtual flash check failed"]),
                }
            )

            st_t1 = time.perf_counter()
            if backend_name == "velxio":
                vel_cfg = merged_virt.get("velxio") if isinstance(merged_virt.get("velxio"), dict) else {}
                vrep = run_velxio_hil_session(
                    merged_virt,
                    firmware_path=fw_candidate,
                    url=vel_cfg.get("url"),
                    cli_path=vel_cfg.get("cli_path"),
                    mcp_script=vel_cfg.get("mcp_script"),
                    timeout_s=float(merged_virt.get("timeout_s", 5.0)),
                    allow_missing_image=allow_missing,
                    out_dir=ev_dir,
                    base_dir=base_dir,
                )
            else:
                vrep = run_virtual_hil_scenario(
                    merged_virt,
                    firmware_path=fw_candidate,
                    out_dir=ev_dir,
                    allow_missing_image=allow_missing,
                    base_dir=base_dir,
                )
            for art_path in (vrep.get("artifacts") or {}).values():
                if art_path:
                    artifacts.append(str(art_path))
            v_ok = bool(vrep["passed"])
            stages.append(
                {
                    "name": "virtual_sim",
                    "kind": "virtual",
                    "status": "passed" if v_ok else "failed",
                    "elapsed_ms": round((time.perf_counter() - st_t1) * 1000.0, 2),
                    "summary": (
                        f"backend={backend_name}, engine={vrep.get('engine')}, "
                        f"events={vrep.get('event_count', 0)}, assertions={len(vrep.get('assertions') or [])}"
                    ),
                    "planned_commands": [planned_virt_cmd],
                    "artifacts": [str(p) for p in (vrep.get("artifacts") or {}).values() if p],
                    "details": {
                        "status": vrep.get("status"),
                        "engine": vrep.get("engine"),
                        "virtual_verified": vrep.get("virtual_verified", False),
                        "hardware_verified": False,
                        "final_state": vrep.get("final_state"),
                        "final_pins": vrep.get("final_pins"),
                        "errors": vrep.get("errors"),
                        "setup_hints": vrep.get("setup_hints"),
                    },
                    "error": None if v_ok else "; ".join(vrep.get("errors") or [f"Virtual backend '{backend_name}' failed"]),
                }
            )

            # Reuse zero-dep clock-check & svd-read engines on virtual memory snapshot when available
            if backend_name == "virtual" and vrep.get("memory_hex"):
                v_backend = VirtualScenarioBackend({**merged_virt, "initial_memory": vrep["memory_hex"]})
                if target == "stm32" and (hw.get("expect_sysclk_mhz") is not None or hw.get("clock_check") is True):
                    st_tc = time.perf_counter()
                    try:
                        creq = analyze_stm32_clock(
                            str(hw.get("clock_family") or device),
                            v_backend,
                            hse_mhz=float(hw.get("hse_mhz", 8.0)),
                            expect_sysclk_mhz=float(hw["expect_sysclk_mhz"]) if hw.get("expect_sysclk_mhz") is not None else None,
                            tolerance_mhz=float(hw.get("tolerance_mhz", 0.5)),
                        )
                        art_c = _write_json(ev_dir / "clock_check.json", creq)
                        artifacts.append(art_c)
                        c_ok = bool(creq["passed"])
                        stages.append(
                            {
                                "name": "clock_check",
                                "kind": "virtual",
                                "status": "passed" if c_ok else "failed",
                                "elapsed_ms": round((time.perf_counter() - st_tc) * 1000.0, 2),
                                "summary": f"[virtual] SYSCLK={creq.get('clocks_mhz', {}).get('SYSCLK')} MHz",
                                "planned_commands": [_plan_clock_command(device, hw, backend_name="virtual")],
                                "artifacts": [art_c],
                                "details": creq.get("clocks_mhz", {}),
                                "error": None if c_ok else "Virtual SYSCLK verification failed",
                            }
                        )
                    except Exception as exc:
                        stages.append(
                            {
                                "name": "clock_check",
                                "kind": "virtual",
                                "status": "failed",
                                "elapsed_ms": round((time.perf_counter() - st_tc) * 1000.0, 2),
                                "summary": f"[virtual] clock_check error: {exc}",
                                "planned_commands": [_plan_clock_command(device, hw, backend_name="virtual")],
                                "artifacts": [],
                                "details": {},
                                "error": str(exc),
                            }
                        )

                reg_targets = list(hw.get("register_targets") or [])
                if reg_targets and hw.get("svd_path"):
                    st_ts = time.perf_counter()
                    try:
                        svd_file = discover_svd(device, str(_resolve_path(base_dir, hw["svd_path"])))
                        if not svd_file:
                            raise FileNotFoundError("SVD file not found")
                        srep = read_and_assert_registers(
                            svd_file,
                            v_backend,
                            reg_targets,
                            expectations=list(hw.get("register_expect") or []),
                        )
                        art_s = _write_json(ev_dir / "svd_read.json", srep)
                        artifacts.append(art_s)
                        s_ok = bool(srep["passed"])
                        stages.append(
                            {
                                "name": "svd_read",
                                "kind": "virtual",
                                "status": "passed" if s_ok else "failed",
                                "elapsed_ms": round((time.perf_counter() - st_ts) * 1000.0, 2),
                                "summary": f"[virtual] registers={len(srep['registers'])}, assertions={len(srep['assertions'])}",
                                "planned_commands": [_plan_svd_command(device, hw, base_dir, backend_name="virtual")],
                                "artifacts": [art_s],
                                "details": {"assertions": srep["assertions"]},
                                "error": None if s_ok else "Virtual SVD register assertion failed",
                            }
                        )
                    except Exception as exc:
                        stages.append(
                            {
                                "name": "svd_read",
                                "kind": "virtual",
                                "status": "failed",
                                "elapsed_ms": round((time.perf_counter() - st_ts) * 1000.0, 2),
                                "summary": f"[virtual] svd_read error: {exc}",
                                "planned_commands": [_plan_svd_command(device, hw, base_dir, backend_name="virtual")],
                                "artifacts": [],
                                "details": {},
                                "error": str(exc),
                            }
                        )

        return _finalize_and_write_bundle(
            cfg_path=cfg_path,
            base_dir=base_dir,
            ev_dir=ev_dir,
            project=project,
            target=target,
            device=device,
            dry_run=dry_run,
            skip_hardware=skip_hardware,
            confirm_output_safe=confirm_output_safe,
            started_at=started_at,
            t_start=t_start,
            stages=stages,
            artifacts=artifacts,
            backend=backend_name,
            simulation_backend=simulation_backend,
        )

    def _add_skipped_hw(name: str, planned_cmds: list[list[str]], note: str = "") -> None:
        extra = f" ({note})" if note else ""
        stages.append(
            {
                "name": name,
                "kind": "hardware",
                "status": "skipped",
                "elapsed_ms": 0.0,
                "summary": f"Skipped ({skip_reason}); hardware not executed{extra}",
                "planned_commands": planned_cmds,
                "artifacts": [],
                "details": {"reason": skip_reason, "hardware_executed": False},
                "error": None,
            }
        )

    # 3a. Flash
    if flash_requested:
        flash_cmds = _plan_flash_commands(
            target, device, hw, base_dir, build_cfg, ev_dir, backend_name=backend_name
        )
        if skip_reason is not None:
            note = "" if confirm_output_safe else "requires confirm_output_safe=True for real execution"
            _add_skipped_hw("flash", flash_cmds, note=note)
        else:
            st_t0 = time.perf_counter()
            try:
                if target in {"stm32", "mspm0"} and backend_name == "jlink":
                    image = _locate_firmware_image(base_dir, build_cfg)
                    if image is None:
                        raise FileNotFoundError("Firmware image not found for flashing")
                    _write_text(ev_dir / "flash.jlink", f'r\nh\nloadfile "{image}"\nr\ng\nq\n')
                proc = subprocess.run(flash_cmds[0], cwd=str(base_dir), capture_output=True, text=True, timeout=120)
                art_log = _write_text(ev_dir / "flash.log", proc.stdout + "\n" + proc.stderr)
                artifacts.append(art_log)
                ok = proc.returncode == 0
                stages.append(
                    {
                        "name": "flash",
                        "kind": "hardware",
                        "status": "passed" if ok else "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": "Flash succeeded" if ok else f"Flash failed (rc={proc.returncode})",
                        "planned_commands": flash_cmds,
                        "artifacts": [art_log],
                        "details": {"returncode": proc.returncode},
                        "error": None if ok else f"Flash command exited with code {proc.returncode}",
                    }
                )
            except (OSError, FileNotFoundError, subprocess.SubprocessError) as exc:
                stages.append(
                    {
                        "name": "flash",
                        "kind": "hardware",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"Flash error: {exc}",
                        "planned_commands": flash_cmds,
                        "artifacts": [],
                        "details": {},
                        "error": str(exc),
                    }
                )

    def _make_hw_backend():
        if hw.get("mock_json"):
            return MockBackend(_resolve_path(base_dir, hw["mock_json"]))
        if backend_name == "probe-rs":
            return ProbeRsBackend(
                device=device,
                probe=str(hw.get("probe") or hw.get("probe_serial")) if (hw.get("probe") or hw.get("probe_serial")) else None,
                protocol=str(hw.get("protocol") or hw.get("interface", "swd")).lower(),
                speed_khz=int(hw["speed"]) if hw.get("speed") is not None else None,
                connect_under_reset=bool(hw.get("connect_under_reset", False)),
            )
        if backend_name in {"openocd", "pyocd"}:
            raise NotImplementedError(
                f"Register/memory read backend '{backend_name}' is not wired for live reads yet; "
                "use backend='probe-rs' or 'jlink' (or provide hardware.mock_json for offline verification)."
            )
        return JLinkCommanderBackend(
            device=device,
            interface=str(hw.get("interface", "SWD")),
            speed=int(hw.get("speed", 4000)),
            usb_serial=hw.get("probe_serial"),
        )

    # 3b. Clock check (STM32)
    need_clock_check = target == "stm32" and (
        hw.get("expect_sysclk_mhz") is not None or hw.get("hse_mhz") is not None or hw.get("clock_check") is True
    )
    if need_clock_check:
        clk_cmd = _plan_clock_command(device, hw, backend_name=backend_name)
        if skip_reason is not None:
            _add_skipped_hw("clock_check", [clk_cmd])
        else:
            st_t0 = time.perf_counter()
            try:
                rep = analyze_stm32_clock(
                    str(hw.get("clock_family") or device),
                    _make_hw_backend(),
                    hse_mhz=float(hw.get("hse_mhz", 8.0)),
                    expect_sysclk_mhz=float(hw["expect_sysclk_mhz"]) if hw.get("expect_sysclk_mhz") is not None else None,
                    tolerance_mhz=float(hw.get("tolerance_mhz", 0.5)),
                )
                art = _write_json(ev_dir / "clock_check.json", rep)
                artifacts.append(art)
                ok = bool(rep["passed"])
                sysclk = rep.get("clocks_mhz", {}).get("SYSCLK")
                stages.append(
                    {
                        "name": "clock_check",
                        "kind": "hardware",
                        "status": "passed" if ok else "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"SYSCLK={sysclk} MHz, warnings={len(rep.get('warnings', []))}",
                        "planned_commands": [clk_cmd],
                        "artifacts": [art],
                        "details": rep.get("clocks_mhz", {}),
                        "error": None if ok else "SYSCLK verification failed",
                    }
                )
            except Exception as exc:
                stages.append(
                    {
                        "name": "clock_check",
                        "kind": "hardware",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"clock_check error: {exc}",
                        "planned_commands": [clk_cmd],
                        "artifacts": [],
                        "details": {},
                        "error": str(exc),
                    }
                )

    # 3c. SVD register readback & assertions
    reg_targets = list(hw.get("register_targets") or [])
    if reg_targets:
        svd_cmd = _plan_svd_command(device, hw, base_dir, backend_name=backend_name)
        if skip_reason is not None:
            _add_skipped_hw("svd_read", [svd_cmd])
        else:
            st_t0 = time.perf_counter()
            try:
                explicit_svd = str(_resolve_path(base_dir, hw["svd_path"])) if hw.get("svd_path") else None
                svd_file = discover_svd(device, explicit_svd)
                if not svd_file:
                    raise FileNotFoundError("SVD file not found")
                rep = read_and_assert_registers(
                    svd_file,
                    _make_hw_backend(),
                    reg_targets,
                    expectations=list(hw.get("register_expect") or []),
                )
                art = _write_json(ev_dir / "svd_read.json", rep)
                artifacts.append(art)
                ok = bool(rep["passed"])
                stages.append(
                    {
                        "name": "svd_read",
                        "kind": "hardware",
                        "status": "passed" if ok else "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"registers={len(rep['registers'])}, assertions={len(rep['assertions'])}",
                        "planned_commands": [svd_cmd],
                        "artifacts": [art],
                        "details": {"assertions": rep["assertions"]},
                        "error": None if ok else "One or more SVD register assertions failed",
                    }
                )
            except Exception as exc:
                stages.append(
                    {
                        "name": "svd_read",
                        "kind": "hardware",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"svd_read error: {exc}",
                        "planned_commands": [svd_cmd],
                        "artifacts": [],
                        "details": {},
                        "error": str(exc),
                    }
                )

    # 3d. Log capture & verification
    need_capture = (
        hw.get("capture_seconds") is not None
        or bool(hw.get("required_log_patterns"))
        or bool(hw.get("forbidden_log_patterns"))
    )
    if need_capture:
        cap_cmd = _plan_capture_command(
            target, device, hw, ev_dir, base_dir, build_cfg, backend_name=backend_name
        )
        if skip_reason is not None:
            _add_skipped_hw("capture_log", [cap_cmd])
        else:
            st_t0 = time.perf_counter()
            try:
                log_file = ev_dir / "capture.log"
                if hw.get("mock_log_path"):
                    captured_text = _resolve_path(base_dir, hw["mock_log_path"]).read_text(encoding="utf-8-sig", errors="replace")
                    _write_text(log_file, captured_text)
                else:
                    cap_secs = max(1, int(hw.get("capture_seconds", 5)))
                    proc = subprocess.Popen(cap_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        out_s, err_s = proc.communicate(timeout=cap_secs)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            out_s, err_s = proc.communicate(timeout=3)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            out_s, err_s = proc.communicate()
                    if not log_file.is_file():
                        _write_text(log_file, (out_s or "") + ("\n" + err_s if err_s else ""))
                    captured_text = log_file.read_text(encoding="utf-8", errors="replace")

                analysis = analyze_log(captured_text)
                rtt_audit_rep: dict[str, Any] | None = None
                if backend_name == "probe-rs":
                    converted = convert_probe_rs_rtt_to_jsonl(
                        captured_text,
                        out_jsonl_path=ev_dir / "capture.jsonl",
                        default_channel=int(hw.get("rtt_channel", 0)),
                        run_audit=True,
                    )
                    rtt_audit_rep = converted["audit"]
                    if converted["jsonl_path"]:
                        artifacts.append(converted["jsonl_path"])
                esp_fault = decode_esp32_fault(captured_text, chip=device or "esp32s3") if target == "esp32" else None
                failures: list[str] = []
                for pat in hw.get("required_log_patterns", []):
                    if not re.search(str(pat), captured_text):
                        failures.append(f"required pattern missing: {pat}")
                for pat in hw.get("forbidden_log_patterns", []):
                    if re.search(str(pat), captured_text):
                        failures.append(f"forbidden pattern matched: {pat}")

                art_log = str(log_file)
                cap_artifacts = [art_log]
                if rtt_audit_rep is not None and converted["jsonl_path"]:
                    cap_artifacts.append(converted["jsonl_path"])
                art_ana = _write_json(
                    ev_dir / "log_analysis.json",
                    {
                        "analysis": analysis,
                        "rtt_audit": rtt_audit_rep,
                        "esp32_fault": esp_fault,
                        "pattern_failures": failures,
                    },
                )
                cap_artifacts.append(art_ana)
                artifacts.extend(cap_artifacts)
                rtt_ok = True if rtt_audit_rep is None else bool(rtt_audit_rep["passed"])
                ok = not failures and rtt_ok and analysis["primary_issue"] not in {"crash", "watchdog", "memory"}
                stages.append(
                    {
                        "name": "capture_log",
                        "kind": "hardware",
                        "status": "passed" if ok else "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"lines={analysis['line_count']}, primary_issue={analysis['primary_issue']}, pattern_failures={len(failures)}",
                        "planned_commands": [cap_cmd],
                        "artifacts": cap_artifacts,
                        "details": {
                            "primary_issue": analysis["primary_issue"],
                            "pattern_failures": failures,
                            "rtt_audit_passed": rtt_audit_rep["passed"] if rtt_audit_rep is not None else None,
                        },
                        "error": None if ok else ("; ".join(failures) or f"Log issue detected: {analysis['primary_issue']}"),
                    }
                )
            except Exception as exc:
                stages.append(
                    {
                        "name": "capture_log",
                        "kind": "hardware",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"capture_log error: {exc}",
                        "planned_commands": [cap_cmd],
                        "artifacts": [],
                        "details": {},
                        "error": str(exc),
                    }
                )

    # 3e. External capture command (e.g., sigrok-cli / logic analyzer / serial harness)
    if ext_capture_cmd:
        if skip_reason is not None:
            _add_skipped_hw("external_capture", [ext_capture_cmd])
        else:
            st_t0 = time.perf_counter()
            try:
                proc = subprocess.run(
                    ext_capture_cmd,
                    cwd=str(base_dir),
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                art_ext = _write_text(ev_dir / "external_capture.log", proc.stdout + "\n" + proc.stderr)
                artifacts.append(art_ext)
                ok = proc.returncode == 0
                stages.append(
                    {
                        "name": "external_capture",
                        "kind": "hardware",
                        "status": "passed" if ok else "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"exit={proc.returncode}",
                        "planned_commands": [ext_capture_cmd],
                        "artifacts": [art_ext],
                        "details": {"returncode": proc.returncode},
                        "error": None if ok else f"External capture command exited with code {proc.returncode}",
                    }
                )
            except (OSError, subprocess.SubprocessError) as exc:
                stages.append(
                    {
                        "name": "external_capture",
                        "kind": "hardware",
                        "status": "failed",
                        "elapsed_ms": round((time.perf_counter() - st_t0) * 1000.0, 2),
                        "summary": f"external_capture error: {exc}",
                        "planned_commands": [ext_capture_cmd],
                        "artifacts": [],
                        "details": {},
                        "error": str(exc),
                    }
                )

    return _finalize_and_write_bundle(
        cfg_path=cfg_path,
        base_dir=base_dir,
        ev_dir=ev_dir,
        project=project,
        target=target,
        device=device,
        dry_run=dry_run,
        skip_hardware=skip_hardware,
        confirm_output_safe=confirm_output_safe,
        started_at=started_at,
        t_start=t_start,
        stages=stages,
        artifacts=artifacts,
        backend=backend_name,
        simulation_backend=simulation_backend,
    )
