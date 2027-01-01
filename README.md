# agent-mcu-flow

[![CI](https://github.com/linxi27667/agent-mcu-flow/actions/workflows/ci.yml/badge.svg)](https://github.com/linxi27667/agent-mcu-flow/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/Docs-GitHub_Pages-0E6B47.svg)](https://linxi27667.github.io/agent-mcu-flow/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)

**AI-native end-to-end multi-MCU development & Hardware-in-the-Loop (HIL) workflow platform** for **STM32, ESP32, TI MSPM0, and RISC-V (CH32V)** — zero runtime pip dependencies, unified CLI (`agent-mcu`, 32 subcommands) + **31-tool** stdio MCP server (`agent-mcu mcp`), build-to-build ELF32/.map footprint & `-fstack-usage` regression diff (`elf-diff`), mechanical hardware-to-firmware `board_pins.h` codegen & SHA-256 drift gate (`pin-codegen`), turnkey firmware CI & local verification gate bootstrap (`init-ci` for GitHub Actions / Makefile / Justfile), unified backend switching (`probe-rs | jlink | openocd | pyocd | virtual | velxio`), boardless deterministic virtual HIL simulator + optional external Velxio bridge (`virtual-hil`, `velxio-probe`), pluggable single-`main` target packs (`targets/<mcu>/`), bidirectional EDA-to-MCU pin-drift contract (`pin-audit`), single-source Keil5 AC6 + CMake ARM-GCC dual-build sync (`build-sync`), `.ioc` + FreeRTOS C/header static auditor (`ioc-audit`, `rtos-audit`), raw + `Pyqt_Rtt_Viewer v2.3` JSONL RTT bridge (`rtt-audit`), ELF32 + `.map` DMA SRAM vs CCMRAM/DTCM placement gate (`size-gate`), pure-C host FSM/ring-buffer tests, and declarative `mcu_flow.json` closed-loop execution.

> **Interactive Docs & 6-Backend HIL Matrix**: [linxi27667.github.io/agent-mcu-flow](https://linxi27667.github.io/agent-mcu-flow/) (zero-CDN offline HTML5+SVG)

Part of the `agent-*` cross-surface & hardware-to-firmware automation suite:
- [`agent-eda-flow`](https://github.com/linxi27667/agent-eda-flow) — EasyEDA Pro schematic, EMC circuit blocks & 4-layer PCB / MCU handoff automation
- **`agent-mcu-flow`** — Embedded MCU firmware, dual-build sync & J-Link/SVD/ESP-IDF hardware closed-loop automation
- [`agent-solidworks-flow`](https://github.com/linxi27667/agent-solidworks-flow) — SolidWorks CAD/STEP/DXF & DFM automation
- [`agent-browser-bridge`](https://github.com/linxi27667/agent-browser-bridge) — Browser CDP & semantic snapshot automation
- [`agent-desktop`](https://github.com/linxi27667/agent-desktop) — Windows UIA/vision desktop automation
- [`agent-mobile-auto`](https://github.com/linxi27667/agent-mobile-auto) — Android/iOS mobile automation

---

## Architecture: Single `main` + Pluggable `targets/<mcu>/`

Instead of fragmenting MCU support across diverging Git branches, `agent-mcu-flow` separates the chip-agnostic workflow engine from pluggable target packs:

```text
agent-mcu-flow/
├── src/agent_mcu_flow/          # Chip-agnostic engine (CLI 32 cmds, 31-tool MCP, elf-diff, pin-codegen, init-ci, probe-rs + virtual/velxio HIL, Pin Contract, Dual-Build Sync, Hygiene, RTOS/RTT Audit, SVD, Size/DMA Gate, Host C Tests, HIL Runner)
├── targets/                     # Pluggable MCU packs (add a new chip = add 1 folder, zero merge conflicts)
│   ├── stm32/                   # 5 Golden CubeMX .ioc clock bases (F1/F4/G4/H7) + UM1718 CLI + J-Link/SVD
│   ├── esp32/                   # ESP32/S2/S3/C3/C6/P4 anti-bricking pinmap audit + Guru Meditation decoder + ESP-IDF scripts
│   ├── mspm0/                   # TI MSPM0 Cortex-M0+ (ARMv6-M adaptive fault decoding, SysConfig CLI, J-Link SWD)
│   └── ch32_riscv/              # WCH CH32V RISC-V contributor extension blueprint
├── examples/
│   ├── stm32f407-dual-track/    # Track A (CubeMX+CMake) + Track B (RM0090 bare-metal registers) + Safety FSM + Host C tests
│   ├── esp32s3-idf-pilot/       # ESP32-S3 pilot sharing the exact same pure-C Safety FSM + pinmap audit + Host C tests
│   └── virtual-hil/             # Boardless deterministic STM32/ESP32 scenarios, mcu_flow.virtual.json & sample JSONL worker
├── docs/index.html              # Zero-CDN GitHub Pages interactive engineering docs & 6-backend HIL matrix
├── docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md
├── docs/VIRTUAL_HIL_INTERFACE.md
└── skills/agent-mcu-flow/SKILL.md
```

---

## Core Capabilities (`v0.8.0`)

1. **Build-to-Build ELF32/.map Footprint & Stack Regression Diff + Mechanical Pin Codegen (`v0.8.0`)**:
   - `agent-mcu elf-diff --base-elf <base.elf> --head-elf <head.elf> [--base-build-dir <dir> --head-build-dir <dir>]`: Zero-dependency ELF32 `SHT_SYMTAB` + GNU ld / Keil armlink `.map` + GCC `-fstack-usage` (`*.su`) regression engine comparing total Flash/RAM/section deltas, top grown/shrunk/added/removed symbols, and per-function stack regressions. Fails CI (`DIFF_FLASH001` / `DIFF_RAM001` / `DIFF_SYM001` / `DIFF_STACK001..003`) when deltas exceed budgets and renders PR-ready Markdown via `--out-md`. Also exposed via MCP `mcu_elf_diff`.
   - `agent-mcu pin-codegen <hardware_spec.json|.enet|.ioc> --out <board_pins.h> [--check]`: Mechanically generates deterministic C11 `board_pins.h` stamped with `BOARD_PINS_SPEC_SHA256` & `BOARD_PINS_COUNT` while running static pin conflict analysis (`CONFLICT_DUP_PIN`, `CONFLICT_RESERVED_PIN` including STM32 `PA13`/`PA14` SWD guards, `CONFLICT_LABEL_COLLISION`, `CONFLICT_INVALID_PIN`). Pass `--check` in CI to fail on any SHA-256 or body drift against hardware truth. Also exposed via MCP `mcu_pin_codegen`.
2. **Bidirectional EDA-to-MCU Pin Contract & Industrial CubeMX Audits**:
   - `agent-mcu pin-audit <hardware_spec.json|.enet> <firmware_dir>`: Detects post-revision pin drift (`PIN_DRIFT`), duplicate pin bindings (`PIN_DUP`), signal conflicts (`PIN_SIGNAL_CONFLICT`), and reserved-pin misuse (`PIN_RESERVED`) across `board_pins.h`, `board_config.h`, CubeMX `main.h`, and `.ioc`, and emits canonical `board_pins.h` with SHA-256 provenance.
   - `agent-mcu ioc-audit`: Normalizes signal aliases (`ADCx_IN0` ↔ `ADC1_IN0`), detects DMA stream collisions (`DMA001`), checks FreeRTOS NVIC priorities against `configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY` (`NVIC001`), audits stack/malloc hooks (`RTOS001`), HAL timebase conflicts (`RTOS002`), and `ProjectManager.UnderRoot` (`IOC001`).
   - Golden CubeMX clock bases (`targets/stm32/base-ioc/` for F103 / F407 / G431 / H743) + `agent-mcu cubemx-apply` (`.ioc.bak` auto-rollback, `KO` detection, `MXTmpFiles` cleanup, semantic `--diff`).
2. **Decoupled Dual-Build Sync & Repository Hygiene (`stm32-cubemx-dual`)**:
   - `agent-mcu build-sync <app_dir>`: Treats `build_sources.json` as the single source of truth to idempotently update Keil5 `.uvprojx` (Arm Compiler 6, C11, MicroLIB, custom `.sct`, RVDS→GCC `port.c` swap, duplicate `<File>` deduplication) and generate `cmake/cubemx_auto.cmake`, `cmake/user_app.cmake` (`-Werror -fstack-usage` on self-authored code), and `cmake/variants.cmake` (single codebase → N production `.hex` images).
   - `agent-mcu keil-build`: Headless `UV4.exe` execution with structured `Error(s)` / `Warning(s)` log diagnostics.
   - `agent-mcu repo-hygiene`: Enforces single-`.ioc` invariant (`HYG001`), catches stray `MXTmpFiles` / nested CubeMX dirs (`HYG002`), duplicate compile entries (`HYG003`), intact `USER CODE` bridges (`HYG004`), and FreeRTOS safety hooks (`HYG005`).
3. **FreeRTOS Static/NVIC Audit, Shift-Left Memory & Architecture Gates**:
   - `agent-mcu rtos-audit <project_dir> [--strict]`: Parses `FreeRTOSConfig.h` macros (`configTOTAL_HEAP_SIZE`, `configMINIMAL_STACK_SIZE`, `configMAX_PRIORITIES`, `configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY`, `configKERNEL_INTERRUPT_PRIORITY`, `configCHECK_FOR_STACK_OVERFLOW`, `configUSE_MALLOC_FAILED_HOOK`), calculates `xTaskCreate`/`xTaskCreateStatic` stack allocations (`RTOS_HEAP_OVERCOMMIT` / `RTOS_HEAP_HIGH`), flags `HAL_NVIC_SetPriority`/`NVIC_SetPriority` `< configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY` when `*_IRQHandler` calls `FromISR` APIs (`RTOS_NVIC_PRIORITY_VIOLATION`), and enforces stack-overflow/malloc-failed safety hooks.
   - `agent-mcu size-gate --elf <fw.elf> --map <fw.map> --mcu STM32F407ZET6`: Enforces ELF32 Flash/RAM budgets, GCC `-fstack-usage` (`*.su`) bounds, and `.map` (GNU ld + Keil armlink) DMA placement audit (`DMA_MEM001` — catches DMA buffers accidentally placed in STM32F4 CCMRAM `0x10000000` or STM32H7 DTCM `0x20000000`).
   - `agent-mcu arch-check --strict [--explicit-style] [--bsp-layer-check]`: Layer-accurate 3-layer boundary gate (`config/ -> driver/bsp/ -> application/ -> task/`, supports both flat and `app/user/` decoupled layouts while auto-skipping `third_party/` & `MDK-ARM/`), `SAFE001`/`MEM001`/`LOOP001`, optional `--bsp-layer-check` (`BSP001` — forbids vendor HAL headers inside `bsp_*.c`/`bsp_*.h` for `BSP-APP-TASK` portability), optional `--explicit-style` (`STYLE001`/`STYLE002`), and `cppcheck`.
   - `agent-mcu host-test`: Compile & run pure-C11 unit tests (`HOST_TEST=1`, `HOST_UNIT_TEST=1`) for FSMs and lock-free ring buffers on PC in milliseconds.
4. **Hardware Truth, RTT Telemetry Bridge & Declarative Closed-Loop HIL Runner**:
   - `agent-mcu rtt-audit <rtt.log|rtt.jsonl>`: Parses both raw SEGGER RTT logs and `Pyqt_Rtt_Viewer v2.0` (`rtt-viewer-cli decode-log --jsonl`) JSONL captures for per-channel stats, `E/W/I/D` level histograms, repeated boot banners / `IWDG`/`WWDG` reset loops, and `HardFault`/`BusFault`/`MemManage`/`UsageFault`/`assert_failed`/`Guru Meditation`/`Backtrace` panic signatures with actionable next steps.
   - `agent-mcu probe-list` / `svd-query` / `svd-read --expect` / `clock-check` / `fault-decode` (Cortex-M0+/M3/M4/M7/M33) / `esp-pin-audit` / `esp-fault-decode` / `log-analyze` / `hil-run mcu_flow.json --confirm-output-safe`.
5. **Native `probe-rs` Backend & Unified Multi-Probe Switching (`v0.5.0`)**:
   - Aligned with the real `probe-rs` v0.32.0 CLI contract (`mi meta`, `mi info`, `mi chip-info`, `info --verbose`, `list`, `download`, `attach`/`run`, `read b32`, `reset`).
   - `agent-mcu probe-rs-info` (live auto-detection or offline `--chip` registry lookup), `agent-mcu probe-rs-flash` (safety-locked `download --verify`, requires `--confirm-output-safe` or `--dry-run`, rejects raw `.bin` without `--base-address`), `agent-mcu probe-rs-reset`, and `agent-mcu probe-rs-rtt` (`attach`/`run` live capture or offline `--input-log` conversion to `Pyqt_Rtt_Viewer v2.0` JSONL fed straight into `rtt-audit`).
   - `svd-read --backend probe-rs` and `clock-check --backend probe-rs` coalesce contiguous 32-bit addresses via `probe-rs read b32 --format hex-table`. (`fault-decode` core-register dumps remain explicit: `probe-rs` CLI does not expose a single-shot register dump, so use `--backend jlink` / `gdb`.)
   - `hil-run mcu_flow.json --backend probe-rs|jlink|openocd|pyocd|virtual|velxio` (or `hardware.backend` / `virtual_hardware.enabled` in `mcu_flow.json`, preserving legacy `hardware.flasher` compatibility).
   - Graceful install diagnostics when `probe-rs` is absent: OS-recommended installer command, `cargo install probe-rs-tools --locked`, Linux udev pointer, verification command, and boardless `--backend virtual` fallback (<https://probe.rs/docs/getting-started/installation/>).
6. **Boardless Virtual HIL Simulation & Optional Velxio Bridge (`v0.6.0`)**:
   - `agent-mcu virtual-hil <scenario.json|mcu_flow.json> [--backend virtual|velxio]`:
     - **`virtual` (offline, pure stdlib)**: Validates firmware headers/architecture/SHA-256 (`virtual_flash_check`), runs deterministic state-machine/playbook stimuli & rules (or an isolated JSON Lines child-process worker per [`docs/VIRTUAL_HIL_INTERFACE.md`](docs/VIRTUAL_HIL_INTERFACE.md)), converts UART/RTT events into `Pyqt_Rtt_Viewer v2.0` JSONL fed into `rtt-audit` + `log-analyze`, verifies GPIO/FSM/event/memory assertions, and emits structured artifacts.
     - **`velxio` (optional external AGPLv3 bridge)**: Auto-probes `VELXIO_URL` (`http://127.0.0.1:3080/health`), `VELXIO_CLI` / `velxio`, or `VELXIO_MCP_SCRIPT` using stdlib HTTP + RFC 6455 WebSocket (`/api/simulation/ws/{client_id}`). Never vendors Velxio source, never fakes connectivity when offline, and honestly flags STM32/RPi OSS limitations.
   - Strict honesty in every manifest and report: virtual runs ALWAYS keep `"hardware_verified": false` and record `"virtual_verified": true|false` plus `"simulation_backend": "virtual"|"velxio"`.
   - `svd-read`, `clock-check`, and `fault-decode` accept `--backend virtual --scenario <scenario.json>` to reuse zero-dependency SVD/clock/fault engines directly on virtual register snapshots.
   - `agent-mcu velxio-probe [--url ...] [--cli ...] [--json]` checks external Velxio readiness and prints Docker/env setup hints when offline.
7. **Turnkey Firmware CI & Project Bootstrap Generator + Zero-CDN Interactive Docs (`v0.7.0`)**:
   - `agent-mcu init-ci --target stm32|esp32|mspm0|ch32v [--out <dir>] [--formats github-actions,makefile,justfile] [--dry-run]`: Generates ready-to-use GitHub Actions workflows (`.github/workflows/mcu-ci.yml`), literal-tab `Makefile`, and `Justfile` verification gates wiring `arch-check --bsp-layer-check`, `pin-audit` / `esp-pin-audit`, `rtos-audit`, `size-gate` (ELF32 + `-fstack-usage` + DMA SRAM), `host-test`, and boardless `virtual-hil` smoke verification. Also exposed via MCP `mcu_init_ci`.
   - Zero-CDN offline GitHub Pages showcase (`docs/index.html` + `docs/.nojekyll`) covering the 6-backend HIL architecture, CMSIS-SVD/HardFault pipeline, `BSP-APP-TASK` layer gate, `init-ci` target previewer, and searchable 30 CLI / 29 MCP reference.

---

## Quick Start

```bash
# Install with uv (zero runtime pip dependencies)
uv sync --extra dev

# 1. Detect toolchains & connected probes/serial ports
uv run agent-mcu detect .
uv run agent-mcu probe-list

# 2. Scaffold a decoupled dual-build STM32 project (5 tracks: stm32-cubemx-dual | stm32-cubemx-cmake | stm32-baremetal-reg | esp32-idf | mspm0-baremetal)
uv run agent-mcu scaffold --track stm32-cubemx-dual --out ./my_dual_fw --name lift_ctrl --mcu STM32F407ZET6 --hse-mhz 8 --sysclk-mhz 168

# 3. Run repository hygiene, architecture, pin-contract, and host C11 gates
uv run agent-mcu repo-hygiene ./my_dual_fw --json
uv run agent-mcu arch-check ./my_dual_fw/app/user --strict --explicit-style --json
uv run agent-mcu pin-audit ./my_dual_fw/docs/hardware_spec.json ./my_dual_fw/app/user/config/board_pins.h --json
uv run agent-mcu host-test ./my_dual_fw --json

# 4. Run declarative HIL workflow dry-run (all software gates + planned hardware commands + report.md)
uv run agent-mcu hil-run ./my_dual_fw/mcu_flow.json --dry-run --json

# 5. Enforce ELF32 Flash/RAM + -fstack-usage + DMA SRAM placement gate
uv run agent-mcu size-gate --elf <firmware.elf> --map <firmware.map> --build-dir <build_dir> --hardware-spec <hardware_spec.json> --json

# 6. Audit FreeRTOS config/heap/NVIC and RTT raw or JSONL logs
uv run agent-mcu rtos-audit ./my_dual_fw/app --strict --json
uv run agent-mcu rtt-audit ./rtt_capture.jsonl --json

# 7. Native probe-rs workflows & unified HIL backend switching
uv run agent-mcu probe-rs-info --chip STM32F407ZETx --json
uv run agent-mcu probe-rs-flash ./firmware.elf --chip STM32F407ZETx --dry-run --json
uv run agent-mcu probe-rs-rtt --input-log ./probe_rs_raw.log --out-jsonl ./rtt.jsonl --json
uv run agent-mcu hil-run ./my_dual_fw/mcu_flow.json --backend probe-rs --dry-run --json

# 8. Boardless virtual HIL simulation & optional external Velxio probe
uv run agent-mcu virtual-hil examples/virtual-hil/stm32f407_safety_scenario.json --out-dir /tmp/vhil_stm32 --json
uv run agent-mcu hil-run examples/virtual-hil/mcu_flow.virtual.json --backend virtual --evidence-dir /tmp/ev_vhil --json
uv run agent-mcu clock-check --backend virtual --scenario examples/virtual-hil/stm32f407_safety_scenario.json --family STM32F407ZE --hse-mhz 8 --expect-sysclk-mhz 168 --json
uv run agent-mcu velxio-probe --json

# 9. Bootstrap firmware CI (GitHub Actions + Makefile + Justfile) for STM32 / ESP32 / MSPM0 / CH32V
uv run agent-mcu init-ci --target stm32 --mcu STM32F407ZET6 --name lift_ctrl --out ./my_dual_fw --json
uv run agent-mcu init-ci --target esp32 --mcu esp32s3 --dry-run --json

# 10. Start 29-tool zero-dependency stdio MCP server
uv run agent-mcu mcp
```

## MCP Server Tools (`agent-mcu mcp`, 29 Tools)

`mcu_detect_env` · `mcu_probe_list` · `mcu_svd_query` · `mcu_svd_read` · `mcu_clock_check` · `mcu_fault_decode` · `mcu_ioc_audit` · `mcu_cubemx_apply` · `mcu_esp_pin_audit` · `mcu_esp_fault_decode` · `mcu_arch_check` · `mcu_size_gate` · `mcu_host_test` · `mcu_log_analyze` · `mcu_hil_run` · `mcu_scaffold` · `mcu_pin_audit` · `mcu_build_sync` · `mcu_keil_build` · `mcu_repo_hygiene` · `mcu_rtos_audit` · `mcu_rtt_audit` · `mcu_probe_rs_info` · `mcu_probe_rs_flash` · `mcu_probe_rs_rtt` · `mcu_probe_rs_reset` · `mcu_virtual_hil_run` · `mcu_velxio_probe` · `mcu_init_ci`

## Real Hardware Bring-Up Checklist

See [`docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md`](docs/REAL_HARDWARE_BRINGUP_CHECKLIST.md) for the physical silicon validation checklist targeting `v1.0.0`.
