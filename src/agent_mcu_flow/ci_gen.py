"""Firmware CI & Local Verification Gate Generator (`agent-mcu init-ci`).

Zero-dependency generator producing ready-to-use GitHub Actions workflow files,
local Makefiles (with strict recipe tab indentation), and Justfiles for
STM32, ESP32, TI MSPM0, and WCH CH32V RISC-V firmware repositories.

Each generated template wires `agent-mcu-flow` shift-left gates:
  - Repository & 3-layer `BSP-APP-TASK` architecture gate (`arch-check`)
  - Hardware-to-firmware pin contract check (`pin-audit` / `esp-pin-audit`)
  - FreeRTOS static heap & NVIC priority audit (`rtos-audit`)
  - ELF32 Flash/RAM, `-fstack-usage`, and DMA SRAM placement gate (`size-gate`)
  - Pure-C11 host unit tests (`host-test`)
  - Boardless deterministic virtual HIL smoke verification (`virtual-hil`)
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SUPPORTED_CI_TARGETS: tuple[str, ...] = ("stm32", "esp32", "mspm0", "ch32v")
SUPPORTED_CI_FORMATS: tuple[str, ...] = ("github-actions", "makefile", "justfile")

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class TargetProfile:
    target: str
    display_name: str
    arch: str
    default_mcu: str
    default_firmware_dir: str
    default_hardware_spec: str
    default_build_dir: str
    default_elf: str
    default_map: str
    default_scenario: str
    default_rtos: bool
    toolchain_hint: str
    dma_note: str


TARGET_PROFILES: dict[str, TargetProfile] = {
    "stm32": TargetProfile(
        target="stm32",
        display_name="STM32 (ARM Cortex-M + CubeMX/CMake/Keil)",
        arch="ARM Cortex-M",
        default_mcu="STM32F407ZET6",
        default_firmware_dir="app/user",
        default_hardware_spec="docs/hardware_spec.json",
        default_build_dir="build",
        default_elf="build/firmware.elf",
        default_map="build/firmware.map",
        default_scenario="tests/virtual_hil/stm32_smoke.json",
        default_rtos=True,
        toolchain_hint="arm-none-eabi-gcc + CMake/Ninja (or STM32CubeCLT / Keil AC6)",
        dma_note="Enforces DMA SRAM placement (blocks STM32F4 CCMRAM 0x10000000 and STM32H7 DTCM 0x20000000)",
    ),
    "esp32": TargetProfile(
        target="esp32",
        display_name="ESP32 / S2 / S3 / C3 / C6 / P4 (ESP-IDF)",
        arch="Xtensa / RISC-V",
        default_mcu="esp32s3",
        default_firmware_dir="main",
        default_hardware_spec="docs/pinmap.json",
        default_build_dir="build",
        default_elf="build/firmware.elf",
        default_map="build/firmware.map",
        default_scenario="tests/virtual_hil/esp32_smoke.json",
        default_rtos=True,
        toolchain_hint="ESP-IDF v5.x + idf.py",
        dma_note="Includes strapping-pin / flash-SPI / USB-D+-D- anti-bricking pinmap audit",
    ),
    "mspm0": TargetProfile(
        target="mspm0",
        display_name="TI MSPM0 (ARM Cortex-M0+)",
        arch="ARM Cortex-M0+",
        default_mcu="MSPM0G3507",
        default_firmware_dir="src",
        default_hardware_spec="docs/hardware_spec.json",
        default_build_dir="build",
        default_elf="build/firmware.elf",
        default_map="build/firmware.map",
        default_scenario="tests/virtual_hil/mspm0_smoke.json",
        default_rtos=False,
        toolchain_hint="arm-none-eabi-gcc / TI Arm Clang + SysConfig CLI",
        dma_note="ARMv6-M Cortex-M0+ Flash/SRAM and stack-usage budget enforcement",
    ),
    "ch32v": TargetProfile(
        target="ch32v",
        display_name="WCH CH32V (RISC-V RV32EC / RV32IMAC)",
        arch="RISC-V",
        default_mcu="CH32V307VCT6",
        default_firmware_dir="User",
        default_hardware_spec="docs/hardware_spec.json",
        default_build_dir="build",
        default_elf="build/firmware.elf",
        default_map="build/firmware.map",
        default_scenario="tests/virtual_hil/ch32v_smoke.json",
        default_rtos=False,
        toolchain_hint="riscv-none-elf-gcc + CMake/Ninja + wlink / OpenOCD-WCH",
        dma_note="RISC-V ELF32 section + static stack-usage gate",
    ),
}


def _sanitize_project_name(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name.strip()).strip("_")
    return cleaned or "mcu_firmware"


def _normalize_formats(formats: list[str] | tuple[str, ...] | None) -> list[str]:
    if not formats:
        return list(SUPPORTED_CI_FORMATS)
    out: list[str] = []
    for raw in formats:
        for tok in str(raw).split(","):
            fmt = tok.strip().lower()
            if not fmt:
                continue
            if fmt not in SUPPORTED_CI_FORMATS:
                raise ValueError(
                    f"Unsupported CI format '{fmt}'. Choose from: {', '.join(SUPPORTED_CI_FORMATS)}"
                )
            if fmt not in out:
                out.append(fmt)
    if not out:
        raise ValueError("At least one CI format must be selected")
    return out


def _render_github_actions(cfg: dict[str, Any], profile: TargetProfile) -> str:
    target = profile.target
    project = cfg["project_name"]
    mcu = cfg["mcu"]
    fw_dir = cfg["firmware_dir"]
    hw_spec = cfg["hardware_spec"]
    build_dir = cfg["build_dir"]
    elf_path = cfg["elf_path"]
    map_path = cfg["map_path"]
    scenario = cfg["scenario_path"]
    py_ver = cfg["python_version"]
    arch_flags = "--strict --bsp-layer-check" if cfg["include_bsp_check"] else "--strict"

    lines: list[str] = [
        f"name: Firmware Verification CI ({project} / {target.upper()})",
        "",
        "on:",
        "  push:",
        "    branches: [main, master]",
        "  pull_request:",
        "  workflow_dispatch:",
        "",
        "permissions:",
        "  contents: read",
        "",
        "env:",
        f'  PROJECT_NAME: "{project}"',
        f'  TARGET_FAMILY: "{target}"',
        f'  MCU_PART: "{mcu}"',
        f'  FIRMWARE_DIR: "{fw_dir}"',
        f'  HARDWARE_SPEC: "{hw_spec}"',
        f'  BUILD_DIR: "{build_dir}"',
        f'  ELF_PATH: "{elf_path}"',
        f'  MAP_PATH: "{map_path}"',
        f'  VHIL_SCENARIO: "{scenario}"',
        "",
        "jobs:",
        "  shift-left-gates:",
        f"    name: agent-mcu-flow gates ({target.upper()} / {mcu})",
        "    runs-on: ubuntu-latest",
        "    steps:",
        "      - name: Checkout repository",
        "        uses: actions/checkout@v4",
        "",
        "      - name: Set up Python",
        "        uses: actions/setup-python@v5",
        "        with:",
        f'          python-version: "{py_ver}"',
        "",
        "      - name: Install agent-mcu-flow (zero runtime dependencies)",
        "        run: |",
        "          python -m pip install --upgrade pip",
        "          python -m pip install agent-mcu-flow",
        "          agent-mcu --version",
        "",
        "      - name: Environment detection",
        "        run: agent-mcu detect . --json",
        "",
        "      - name: 3-layer architecture & BSP-APP-TASK gate",
        "        run: |",
        '          if [ -d "${FIRMWARE_DIR}" ]; then',
        f'            agent-mcu arch-check "${{FIRMWARE_DIR}}" {arch_flags} --json',
        "          else",
        f'            agent-mcu arch-check . {arch_flags} --json',
        "          fi",
        "",
    ]

    if target == "stm32":
        lines.extend([
            "      - name: STM32 repository hygiene & CubeMX .ioc audit",
            "        run: |",
            "          agent-mcu repo-hygiene . --json",
            '          IOC_FILE="$(find . -maxdepth 3 -name \'*.ioc\' | head -n 1 || true)"',
            '          if [ -n "${IOC_FILE}" ]; then',
            '            if [ -f "${HARDWARE_SPEC}" ]; then',
            '              agent-mcu ioc-audit "${IOC_FILE}" --hardware-spec "${HARDWARE_SPEC}" --json',
            "            else",
            '              agent-mcu ioc-audit "${IOC_FILE}" --json',
            "            fi",
            "          fi",
            "",
        ])

    if cfg["include_pin_audit"]:
        if target == "esp32":
            lines.extend([
                "      - name: ESP32 strapping-pin & pin-contract audit",
                "        run: |",
                '          if [ -f "${HARDWARE_SPEC}" ]; then',
                '            agent-mcu esp-pin-audit "${HARDWARE_SPEC}" --json',
                '            agent-mcu pin-audit "${HARDWARE_SPEC}" "${FIRMWARE_DIR}" --json',
                "          else",
                '            echo "Skipping pin-audit: ${HARDWARE_SPEC} not found yet"',
                "          fi",
                "",
            ])
        else:
            lines.extend([
                "      - name: Bidirectional EDA-to-MCU pin contract audit",
                "        run: |",
                '          if [ -f "${HARDWARE_SPEC}" ]; then',
                '            agent-mcu pin-audit "${HARDWARE_SPEC}" "${FIRMWARE_DIR}" --json',
                "          else",
                '            echo "Skipping pin-audit: ${HARDWARE_SPEC} not found yet"',
                "          fi",
                "",
            ])

    if cfg["include_rtos"]:
        lines.extend([
            "      - name: FreeRTOS static heap & NVIC FromISR priority audit",
            "        run: |",
            '          if find . -maxdepth 4 -name "FreeRTOSConfig.h" | grep -q .; then',
            "            agent-mcu rtos-audit . --strict --json",
            "          else",
            '            echo "No FreeRTOSConfig.h detected; skipping rtos-audit"',
            "          fi",
            "",
        ])

    lines.extend([
        "      - name: Pure-C11 host unit tests (FSM / ring-buffer)",
        "        run: |",
        '          if [ -d "tests/host" ]; then',
        "            agent-mcu host-test . --json",
        "          else",
        '            echo "No tests/host directory yet; skipping host-test"',
        "          fi",
        "",
    ])

    if cfg["include_size_gate"]:
        size_cmd = (
            f'agent-mcu size-gate --elf "${{ELF_PATH}}" --build-dir "${{BUILD_DIR}}" '
            f'--mcu "${{MCU_PART}}" '
            f'--max-flash-pct {cfg["max_flash_pct"]:g} '
            f'--max-ram-pct {cfg["max_ram_pct"]:g} '
            f'--max-func-stack {cfg["max_func_stack"]}'
        )
        lines.extend([
            "      - name: ELF32 Flash/RAM, -fstack-usage & DMA SRAM gate",
            "        run: |",
            '          if [ -f "${ELF_PATH}" ]; then',
            '            MAP_ARG=""',
            '            if [ -f "${MAP_PATH}" ]; then MAP_ARG="--map ${MAP_PATH}"; fi',
            f"            {size_cmd} ${{MAP_ARG}} --json",
            "          else",
            '            echo "No firmware ELF found at ${ELF_PATH}; build firmware first to activate size-gate"',
            "          fi",
            "",
        ])

    if cfg["include_virtual_hil"]:
        lines.extend([
            "      - name: Boardless virtual HIL smoke check (hardware_verified=false)",
            "        run: |",
            '          if [ -f "${VHIL_SCENARIO}" ]; then',
            '            agent-mcu virtual-hil "${VHIL_SCENARIO}" --backend virtual --out-dir artifacts/virtual-hil --json',
            "          else",
            '            echo "No virtual HIL scenario at ${VHIL_SCENARIO}; add one to enable boardless HIL CI"',
            "          fi",
            "",
            "      - name: Upload virtual HIL evidence artifacts",
            "        if: always()",
            "        uses: actions/upload-artifact@v4",
            "        with:",
            f"          name: virtual-hil-{target}-evidence",
            "          path: artifacts/virtual-hil",
            "          if-no-files-found: ignore",
        ])

    return "\n".join(lines).rstrip() + "\n"


def _render_makefile(cfg: dict[str, Any], profile: TargetProfile) -> str:
    target = profile.target
    arch_flags = "--strict --bsp-layer-check" if cfg["include_bsp_check"] else "--strict"

    gate_targets: list[str] = ["detect", "arch-check"]
    if target == "stm32":
        gate_targets.append("hygiene")
    if cfg["include_pin_audit"]:
        gate_targets.append("pin-audit")
    if cfg["include_rtos"]:
        gate_targets.append("rtos-audit")
    gate_targets.append("host-test")
    if cfg["include_size_gate"]:
        gate_targets.append("size-gate")
    if cfg["include_virtual_hil"]:
        gate_targets.append("virtual-hil")

    phony = " ".join(["all", "verify", "help", *gate_targets])

    lines: list[str] = [
        f"# Local Firmware Verification Gates — {cfg['project_name']} ({profile.display_name})",
        "# Generated by `agent-mcu init-ci` (agent-mcu-flow).",
        f"# Toolchain hint: {profile.toolchain_hint}",
        f"# Memory/Pin note: {profile.dma_note}",
        "",
        "AGENT_MCU ?= agent-mcu",
        f"MCU ?= {cfg['mcu']}",
        f"FIRMWARE_DIR ?= {cfg['firmware_dir']}",
        f"HARDWARE_SPEC ?= {cfg['hardware_spec']}",
        f"BUILD_DIR ?= {cfg['build_dir']}",
        f"ELF ?= {cfg['elf_path']}",
        f"MAP ?= {cfg['map_path']}",
        f"VHIL_SCENARIO ?= {cfg['scenario_path']}",
        f"MAX_FLASH_PCT ?= {cfg['max_flash_pct']:g}",
        f"MAX_RAM_PCT ?= {cfg['max_ram_pct']:g}",
        f"MAX_FUNC_STACK ?= {cfg['max_func_stack']}",
        "",
        f".PHONY: {phony}",
        "",
        "all: verify",
        "",
        f"verify: {' '.join(gate_targets)}",
        '\t@echo "[OK] All agent-mcu-flow verification gates passed for $(MCU)"',
        "",
        "help:",
        '\t@echo "Available verification targets: verify ' + " ".join(gate_targets) + '"',
        "",
        "detect:",
        "\t$(AGENT_MCU) detect . --json",
        "",
        "arch-check:",
        f"\t$(AGENT_MCU) arch-check $(FIRMWARE_DIR) {arch_flags} --json",
        "",
    ]

    if target == "stm32":
        lines.extend([
            "hygiene:",
            "\t$(AGENT_MCU) repo-hygiene . --json",
            "",
        ])

    if cfg["include_pin_audit"]:
        if target == "esp32":
            lines.extend([
                "pin-audit:",
                "\t$(AGENT_MCU) esp-pin-audit $(HARDWARE_SPEC) --json",
                "\t$(AGENT_MCU) pin-audit $(HARDWARE_SPEC) $(FIRMWARE_DIR) --json",
                "",
            ])
        else:
            lines.extend([
                "pin-audit:",
                "\t$(AGENT_MCU) pin-audit $(HARDWARE_SPEC) $(FIRMWARE_DIR) --json",
                "",
            ])

    if cfg["include_rtos"]:
        lines.extend([
            "rtos-audit:",
            "\t$(AGENT_MCU) rtos-audit . --strict --json",
            "",
        ])

    lines.extend([
        "host-test:",
        "\t$(AGENT_MCU) host-test . --json",
        "",
    ])

    if cfg["include_size_gate"]:
        lines.extend([
            "size-gate:",
            "\t$(AGENT_MCU) size-gate --elf $(ELF) --map $(MAP) --build-dir $(BUILD_DIR) --mcu $(MCU) --max-flash-pct $(MAX_FLASH_PCT) --max-ram-pct $(MAX_RAM_PCT) --max-func-stack $(MAX_FUNC_STACK) --json",
            "",
        ])

    if cfg["include_virtual_hil"]:
        lines.extend([
            "virtual-hil:",
            "\t$(AGENT_MCU) virtual-hil $(VHIL_SCENARIO) --backend virtual --out-dir artifacts/virtual-hil --json",
            "",
        ])

    return "\n".join(lines).rstrip() + "\n"


def _render_justfile(cfg: dict[str, Any], profile: TargetProfile) -> str:
    target = profile.target
    arch_flags = "--strict --bsp-layer-check" if cfg["include_bsp_check"] else "--strict"

    gate_recipes: list[str] = ["detect", "arch-check"]
    if target == "stm32":
        gate_recipes.append("hygiene")
    if cfg["include_pin_audit"]:
        gate_recipes.append("pin-audit")
    if cfg["include_rtos"]:
        gate_recipes.append("rtos-audit")
    gate_recipes.append("host-test")
    if cfg["include_size_gate"]:
        gate_recipes.append("size-gate")
    if cfg["include_virtual_hil"]:
        gate_recipes.append("virtual-hil")

    lines: list[str] = [
        f"# Justfile verification gates — {cfg['project_name']} ({profile.display_name})",
        "# Generated by `agent-mcu init-ci` (agent-mcu-flow).",
        f"# Toolchain hint: {profile.toolchain_hint}",
        "",
        'agent_mcu := env_var_or_default("AGENT_MCU", "agent-mcu")',
        f'mcu := "{cfg["mcu"]}"',
        f'firmware_dir := "{cfg["firmware_dir"]}"',
        f'hardware_spec := "{cfg["hardware_spec"]}"',
        f'build_dir := "{cfg["build_dir"]}"',
        f'elf := "{cfg["elf_path"]}"',
        f'map := "{cfg["map_path"]}"',
        f'vhil_scenario := "{cfg["scenario_path"]}"',
        f'max_flash_pct := "{cfg["max_flash_pct"]:g}"',
        f'max_ram_pct := "{cfg["max_ram_pct"]:g}"',
        f'max_func_stack := "{cfg["max_func_stack"]}"',
        "",
        "default:",
        "    @just --list",
        "",
        "# Run the full shift-left firmware verification pipeline",
        f"verify: {' '.join(gate_recipes)}",
        '    @echo "[OK] All verification gates passed for {{mcu}}"',
        "",
        "# Detect toolchains, probes, and project layout",
        "detect:",
        "    {{agent_mcu}} detect . --json",
        "",
        "# Enforce 3-layer BSP-APP-TASK architecture boundaries",
        "arch-check:",
        f"    {{{{agent_mcu}}}} arch-check {{{{firmware_dir}}}} {arch_flags} --json",
        "",
    ]

    if target == "stm32":
        lines.extend([
            "# Check single-.ioc invariant and CubeMX bridge hygiene",
            "hygiene:",
            "    {{agent_mcu}} repo-hygiene . --json",
            "",
        ])

    if cfg["include_pin_audit"]:
        if target == "esp32":
            lines.extend([
                "# Audit ESP32 strapping pins and firmware pin contract",
                "pin-audit:",
                "    {{agent_mcu}} esp-pin-audit {{hardware_spec}} --json",
                "    {{agent_mcu}} pin-audit {{hardware_spec}} {{firmware_dir}} --json",
                "",
            ])
        else:
            lines.extend([
                "# Audit firmware pin macros against hardware_spec.json",
                "pin-audit:",
                "    {{agent_mcu}} pin-audit {{hardware_spec}} {{firmware_dir}} --json",
                "",
            ])

    if cfg["include_rtos"]:
        lines.extend([
            "# Audit FreeRTOSConfig.h heap budget and FromISR NVIC priorities",
            "rtos-audit:",
            "    {{agent_mcu}} rtos-audit . --strict --json",
            "",
        ])

    lines.extend([
        "# Run pure-C11 host FSM and ring-buffer unit tests",
        "host-test:",
        "    {{agent_mcu}} host-test . --json",
        "",
    ])

    if cfg["include_size_gate"]:
        lines.extend([
            "# Enforce ELF32 Flash/RAM, -fstack-usage, and DMA SRAM placement",
            "size-gate:",
            "    {{agent_mcu}} size-gate --elf {{elf}} --map {{map}} --build-dir {{build_dir}} --mcu {{mcu}} --max-flash-pct {{max_flash_pct}} --max-ram-pct {{max_ram_pct}} --max-func-stack {{max_func_stack}} --json",
            "",
        ])

    if cfg["include_virtual_hil"]:
        lines.extend([
            "# Run deterministic boardless virtual HIL smoke scenario",
            "virtual-hil:",
            "    {{agent_mcu}} virtual-hil {{vhil_scenario}} --backend virtual --out-dir artifacts/virtual-hil --json",
            "",
        ])

    return "\n".join(lines).rstrip() + "\n"


def validate_ci_bundle(files: dict[str, str]) -> dict[str, Any]:
    """Validate rendered CI templates (YAML structure, Makefile tab recipes, Justfile syntax)."""
    issues: list[str] = []
    for rel, text in files.items():
        if not text.strip():
            issues.append(f"{rel}: generated file is empty")
            continue
        if rel.endswith((".yml", ".yaml")):
            if "\t" in text:
                issues.append(f"{rel}: YAML workflow must not contain tab characters")
            if "jobs:" not in text or "steps:" not in text:
                issues.append(f"{rel}: missing required GitHub Actions jobs/steps keys")
            if "agent-mcu" not in text:
                issues.append(f"{rel}: workflow does not invoke agent-mcu")
        elif Path(rel).name == "Makefile":
            in_recipe = False
            recipe_count = 0
            for idx, line in enumerate(text.splitlines(), start=1):
                if not line.strip() or line.lstrip().startswith("#"):
                    in_recipe = False
                    continue
                if line.startswith("\t"):
                    recipe_count += 1
                    continue
                if re.match(r"^[A-Za-z0-9_.-]+:\s*", line) and not line.startswith(".PHONY"):
                    in_recipe = True
                    continue
                if in_recipe and line.startswith(" "):
                    issues.append(f"{rel}:{idx}: Makefile recipe line uses spaces instead of a literal tab")
            if recipe_count == 0:
                issues.append(f"{rel}: Makefile contains no tab-indented recipes")
        elif Path(rel).name == "Justfile":
            if "verify:" not in text:
                issues.append(f"{rel}: Justfile missing verify recipe")
    return {"valid": len(issues) == 0, "issues": issues}


def generate_ci_templates(
    target: str,
    *,
    out_dir: str | Path | None = None,
    project_name: str = "mcu_firmware",
    mcu: str | None = None,
    formats: list[str] | tuple[str, ...] | None = None,
    firmware_dir: str | None = None,
    hardware_spec: str | None = None,
    build_dir: str | None = None,
    elf_path: str | None = None,
    map_path: str | None = None,
    scenario_path: str | None = None,
    include_rtos: bool | None = None,
    include_virtual_hil: bool = True,
    include_bsp_check: bool = True,
    include_pin_audit: bool = True,
    include_size_gate: bool = True,
    max_flash_pct: float = 85.0,
    max_ram_pct: float = 80.0,
    max_func_stack: int = 1024,
    python_version: str = "3.12",
    workflow_filename: str = "mcu-ci.yml",
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate GitHub Actions workflow, Makefile, and Justfile firmware verification gates."""
    norm_target = str(target).strip().lower()
    if norm_target not in TARGET_PROFILES:
        raise ValueError(
            f"Unsupported target '{target}'. Supported targets: {', '.join(SUPPORTED_CI_TARGETS)}"
        )
    profile = TARGET_PROFILES[norm_target]
    selected_formats = _normalize_formats(formats)

    if max_flash_pct <= 0 or max_flash_pct > 100:
        raise ValueError("max_flash_pct must be in (0, 100]")
    if max_ram_pct <= 0 or max_ram_pct > 100:
        raise ValueError("max_ram_pct must be in (0, 100]")
    if max_func_stack <= 0:
        raise ValueError("max_func_stack must be > 0")

    wf_name = Path(workflow_filename).name
    if not wf_name.endswith((".yml", ".yaml")):
        wf_name = f"{wf_name}.yml"

    cfg: dict[str, Any] = {
        "target": norm_target,
        "display_name": profile.display_name,
        "arch": profile.arch,
        "project_name": _sanitize_project_name(project_name),
        "mcu": (mcu or profile.default_mcu).strip(),
        "firmware_dir": (firmware_dir or profile.default_firmware_dir).strip(),
        "hardware_spec": (hardware_spec or profile.default_hardware_spec).strip(),
        "build_dir": (build_dir or profile.default_build_dir).strip(),
        "elf_path": (elf_path or profile.default_elf).strip(),
        "map_path": (map_path or profile.default_map).strip(),
        "scenario_path": (scenario_path or profile.default_scenario).strip(),
        "include_rtos": profile.default_rtos if include_rtos is None else bool(include_rtos),
        "include_virtual_hil": bool(include_virtual_hil),
        "include_bsp_check": bool(include_bsp_check),
        "include_pin_audit": bool(include_pin_audit),
        "include_size_gate": bool(include_size_gate),
        "max_flash_pct": float(max_flash_pct),
        "max_ram_pct": float(max_ram_pct),
        "max_func_stack": int(max_func_stack),
        "python_version": str(python_version).strip() or "3.12",
        "formats": selected_formats,
    }

    rendered: dict[str, str] = {}
    if "github-actions" in selected_formats:
        rendered[f".github/workflows/{wf_name}"] = _render_github_actions(cfg, profile)
    if "makefile" in selected_formats:
        rendered["Makefile"] = _render_makefile(cfg, profile)
    if "justfile" in selected_formats:
        rendered["Justfile"] = _render_justfile(cfg, profile)

    validation = validate_ci_bundle(rendered)
    written: list[str] = []
    skipped: list[str] = []
    resolved_out: str | None = None

    if out_dir is not None and not dry_run:
        root = Path(out_dir).resolve()
        resolved_out = str(root)
        root.mkdir(parents=True, exist_ok=True)
        for rel, content in rendered.items():
            dest = root / rel
            if dest.exists() and not force:
                skipped.append(rel)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8", newline="\n")
            written.append(rel)
    elif out_dir is not None:
        resolved_out = str(Path(out_dir).resolve())

    gates_enabled = ["detect", "arch-check"]
    if norm_target == "stm32":
        gates_enabled.extend(["repo-hygiene", "ioc-audit"])
    if cfg["include_pin_audit"]:
        if norm_target == "esp32":
            gates_enabled.append("esp-pin-audit")
        gates_enabled.append("pin-audit")
    if cfg["include_rtos"]:
        gates_enabled.append("rtos-audit")
    gates_enabled.append("host-test")
    if cfg["include_size_gate"]:
        gates_enabled.append("size-gate")
    if cfg["include_virtual_hil"]:
        gates_enabled.append("virtual-hil")

    return {
        "passed": validation["valid"] and len(skipped) == 0,
        "target": norm_target,
        "profile": {
            "display_name": profile.display_name,
            "arch": profile.arch,
            "toolchain_hint": profile.toolchain_hint,
            "dma_note": profile.dma_note,
        },
        "config": cfg,
        "gates_enabled": gates_enabled,
        "dry_run": bool(dry_run or out_dir is None),
        "out_dir": resolved_out,
        "files_planned": sorted(rendered.keys()),
        "files_written": sorted(written),
        "files_skipped": sorted(skipped),
        "validation": validation,
        "rendered": rendered if (dry_run or out_dir is None) else {k: len(v) for k, v in rendered.items()},
    }


def list_ci_targets_summary() -> list[dict[str, Any]]:
    """Return metadata summary for all supported firmware CI targets."""
    return [
        {
            "target": p.target,
            "display_name": p.display_name,
            "arch": p.arch,
            "default_mcu": p.default_mcu,
            "default_rtos": p.default_rtos,
            "toolchain_hint": p.toolchain_hint,
            "dma_note": p.dma_note,
        }
        for p in TARGET_PROFILES.values()
    ]


__all__ = [
    "SUPPORTED_CI_FORMATS",
    "SUPPORTED_CI_TARGETS",
    "TARGET_PROFILES",
    "TargetProfile",
    "generate_ci_templates",
    "list_ci_targets_summary",
    "validate_ci_bundle",
]
