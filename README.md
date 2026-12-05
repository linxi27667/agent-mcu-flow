# agent-mcu-flow

[![CI](https://github.com/linxi27667/agent-mcu-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-mcu-flow/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

**AI-native end-to-end multi-MCU development & Hardware-in-the-Loop (HIL) workflow platform** for **STM32, ESP32, TI MSPM0, and RISC-V (CH32V)** — zero runtime pip dependencies, unified CLI (`agent-mcu`) + 16-tool stdio MCP server (`agent-mcu mcp`), pluggable single-`main` target packs (`targets/<mcu>/`), declarative STM32CubeMX CLI automation, CMSIS-SVD register/clock/HardFault verification, ELF32 + `-fstack-usage` memory/stack gate, pure-C host FSM unit tests, and declarative `mcu_flow.json` closed-loop execution.

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- [`agent-eda-flow`](https://github.com/linxi27667/agent-eda-flow) — EasyEDA Pro schematic, 13 EMC circuit blocks & 4-layer PCB / MCU handoff automation
- **`agent-mcu-flow`** — Embedded MCU firmware & J-Link/SVD/ESP-IDF hardware closed-loop automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Architecture: Single `main` + Pluggable `targets/<mcu>/`

Instead of fragmenting MCU support across diverging Git branches, `agent-mcu-flow` separates the chip-agnostic workflow engine from pluggable target packs:

```text
agent-mcu-flow/
├── src/agent_mcu_flow/          # Chip-agnostic engine (CLI, 16-tool MCP, SVD, Size/Stack Gate, Host C Tests, Log Analyzer, HIL Runner)
├── targets/                     # Pluggable MCU packs (add a new chip = add 1 folder, zero merge conflicts)
│   ├── stm32/                   # 5 Golden CubeMX .ioc clock bases (F1/F4/G4/H7) + UM1718 CLI + J-Link/SVD
│   ├── esp32/                   # ESP32/S2/S3/C3/C6/P4 anti-bricking pinmap audit + Guru Meditation decoder + ESP-IDF scripts
│   ├── mspm0/                   # TI MSPM0 Cortex-M0+ (ARMv6-M adaptive fault decoding, SysConfig CLI, J-Link SWD)
│   └── ch32_riscv/              # WCH CH32V RISC-V contributor extension blueprint
├── examples/
│   ├── stm32f407-dual-track/    # Track A (CubeMX+CMake) + Track B (RM0090 bare-metal registers) + Safety FSM + Host C tests
│   └── esp32s3-idf-pilot/       # ESP32-S3 pilot sharing the exact same pure-C Safety FSM + pinmap audit + Host C tests
├── docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md
└── skills/agent-mcu-flow/SKILL.md
```

---

## Core Capabilities (v0.2.0)

1. **Human-Readable GUI Drawings + AI-Driven CLI Execution**:
   - Golden CubeMX clock bases (`targets/stm32/base-ioc/` for F103 / F407 / G431 / H743) keep ST's clock solver authoritative while AI drives peripheral/pin edits via `agent-mcu cubemx-apply` (with `.ioc.bak` auto-rollback, stdout `KO` detection, and before/after `--diff`).
   - Humans can always double-click `.ioc` in CubeMX GUI or run `idf.py menuconfig` whenever needed.
2. **Hardware Truth Over Guesswork (Zero-Dependency SVD & Crash Diagnostics)**:
   - `agent-mcu probe-list`: Enumerate J-Link USB serials, ST-Link, `probe-rs`, and USB serial ports with VID/PID classification.
   - `agent-mcu svd-query` / `svd-read --expect`: Offline register bitfield lookup and live J-Link/GDB bitfield assertions.
   - `agent-mcu clock-check`: Verify real STM32 `SYSCLK / HCLK / PCLK1 / PCLK2` MHz and Flash wait states (F0/F1/F4/G4/L4/H7).
   - `agent-mcu fault-decode`: Auto-detects Cortex-M0/M0+/M23 vs M3/M4/M7/M33 via `CPUID (0xE000ED00)`, decodes SCB faults + `PSP/MSP` stacked frames + ELF line symbols.
   - `agent-mcu esp-pin-audit` / `esp-fault-decode`: Anti-bricking pin audit (GPIO12 trap, SPI Flash/Octal PSRAM, ADC2+Wi-Fi, strapping) and `Guru Meditation` / Task WDT / Brownout decoding.
3. **Shift-Left Engineering Gates (Catch Bugs Before Flashing)**:
   - `agent-mcu arch-check --strict`: 3-layer boundary gate (`config/ -> driver/ -> application/ -> task/`) + embedded safety rules (`SAFE001` banned `strcpy/sprintf/gets`, `MEM001` heap in driver/core, `LOOP001` unbounded polling, optional `cppcheck`).
   - `agent-mcu host-test`: Compile & run pure-C11 unit tests for explicit FSMs (`fsm_base.h` + `safety_fsm.c`) on PC in milliseconds.
   - `agent-mcu size-gate`: Pure-Python ELF32 Flash/RAM budget check + GCC `-fstack-usage` (`*.su`) single-function stack bound & dynamic VLA blocker.
4. **Declarative Closed-Loop HIL Runner & FSM Log Analyzer**:
   - `agent-mcu hil-run mcu_flow.json --confirm-output-safe`: Single cross-platform command running all software gates, build, size-gate, safe flash, clock/SVD checks, RTT/serial capture, optional external logic analyzer (`sigrok-cli`), and unified `manifest.json` + `report.md`.
   - `agent-mcu log-analyze`: Reconstruct `[FSM] <MOD> <OLD> -> <NEW> reason=... t=...ms` state timelines, dwell times, and crash summaries.

---

## Quick Start

```bash
# Install with uv (zero runtime pip dependencies)
uv sync --extra dev

# 1. Detect toolchains & connected probes/serial ports
uv run agent-mcu detect .
uv run agent-mcu probe-list

# 2. Scaffold a standardized project (4 tracks: stm32-cubemx-cmake | stm32-baremetal-reg | esp32-idf | mspm0-baremetal)
uv run agent-mcu scaffold --track stm32-cubemx-cmake --out ./my_fw --name lift_ctrl --mcu STM32F407ZET6 --hse-mhz 8 --sysclk-mhz 168

# 3. Run host-side pure-C state machine tests (on Linux/macOS/Windows with gcc/clang)
uv run agent-mcu host-test examples/stm32f407-dual-track/track_b_baremetal_reg --json

# 4. Run declarative HIL workflow dry-run (software gates + planned hardware commands + report.md)
uv run agent-mcu hil-run examples/stm32f407-dual-track/track_b_baremetal_reg/mcu_flow.json --dry-run --json

# 5. Audit ESP32 pinmap against anti-bricking rules
uv run agent-mcu esp-pin-audit examples/esp32s3-idf-pilot/docs/pinmap.json --json

# 6. Enforce ELF32 Flash/RAM + -fstack-usage single-function stack gate
uv run agent-mcu size-gate --elf <firmware.elf> --build-dir <build_dir> --hardware-spec <hardware_spec.json> --json

# 7. Start 16-tool zero-dependency stdio MCP server
uv run agent-mcu mcp
```

## MCP Server Tools (`agent-mcu mcp`, 16 Tools)

`mcu_detect_env` · `mcu_probe_list` · `mcu_svd_query` · `mcu_svd_read` · `mcu_clock_check` · `mcu_fault_decode` · `mcu_ioc_audit` · `mcu_cubemx_apply` · `mcu_esp_pin_audit` · `mcu_esp_fault_decode` · `mcu_arch_check` · `mcu_size_gate` · `mcu_host_test` · `mcu_log_analyze` · `mcu_hil_run` · `mcu_scaffold`

## Real Hardware Bring-Up Checklist

See [`docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md`](docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md) for the physical silicon validation checklist targeting `v1.0.0`.
