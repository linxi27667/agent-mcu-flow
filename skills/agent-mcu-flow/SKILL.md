---
name: agent-mcu-flow
description: End-to-end AI multi-MCU development and Hardware-in-the-Loop (HIL) workflow for STM32, ESP32, MSPM0, and RISC-V. Use for scaffolding decoupled dual-build projects, declarative CubeMX CLI + .ioc DMA/FreeRTOS NVIC auditing, FreeRTOS C/header heap/NVIC/hook auditing, raw + Pyqt_Rtt_Viewer JSONL RTT log auditing, native probe-rs flashing/RTT/SVD reads, boardless virtual/velxio HIL simulation and unified probe-rs/jlink/openocd/pyocd/virtual/velxio HIL switching, EDA-to-MCU pin-contract verification, single-source Keil5+CMake sync, pure-C host tests, ELF32/.map size+DMA gates, J-Link/SVD clock & register verification, Cortex-M/ESP32 fault decoding, and mcu_flow.json closed-loop HIL runs.
---

# agent-mcu-flow Skill (v0.6.0)

Drive embedded MCU engineering through deterministic CLI (`agent-mcu`, 29 subcommands) or stdio MCP (`agent-mcu mcp`, 28 tools) instead of guesswork:

1. **Discover environment & hardware**: `agent-mcu detect .` and `agent-mcu probe-list`.
2. **Freeze hardware truth & pin contract**: maintain `docs/hardware_spec.json` (with `memory_budget`); for STM32 run `agent-mcu ioc-audit` / `cubemx-apply` (checks DMA stream conflicts, FreeRTOS NVIC priorities, safety hooks, and HAL timebase) and `agent-mcu pin-audit` against `board_pins.h` / `board_config.h` / `.ioc`; for ESP32 run `agent-mcu esp-pin-audit`.
3. **Decoupled Dual-Build & Hygiene**:
   - Prefer `stm32-cubemx-dual` (`app/` CubeMX-owned + `app/user/` self-authored + top-level `tests/host/`).
   - Edit `app/build_sources.json` and run `agent-mcu build-sync app` (keeps Keil5 AC6 `.uvprojx` and CMake `cubemx_auto.cmake` / `user_app.cmake` / `variants.cmake` in sync).
   - Enforce `agent-mcu repo-hygiene .` (single `.ioc`, zero stray `MXTmpFiles`, zero duplicate compile items, intact `USER CODE` hooks).
4. **Shift-left software gates before flashing**:
   - `agent-mcu arch-check . --strict [--explicit-style] [--bsp-layer-check]` (3-layer boundaries + `BSP-APP-TASK` HAL isolation + `SAFE001`/`MEM001`/`LOOP001`)
   - `agent-mcu rtos-audit . [--strict]` (parses `FreeRTOSConfig.h`, verifies `xTaskCreate` dynamic heap budget, flags `FromISR` IRQ priority `< configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY`, and enforces stack-overflow/malloc hooks)
   - `agent-mcu host-test .` (pure-C11 host unit tests for FSMs & ring buffers)
   - `agent-mcu size-gate --elf <fw.elf> --map <fw.map> --build-dir <dir> --hardware-spec docs/hardware_spec.json` (Flash/RAM, `-fstack-usage`, and DMA SRAM vs CCMRAM/DTCM placement)
5. **Hardware-in-the-Loop closed loop**:
   - Switch unified HIL backend via `hardware.backend` in `mcu_flow.json` or `--backend probe-rs|jlink|openocd|pyocd|virtual|velxio` on `agent-mcu hil-run`.
   - Native `probe-rs` commands (v0.32.0 contract): `agent-mcu probe-rs-info` (live attach or offline `--chip`), `agent-mcu probe-rs-flash --chip <MCU> --confirm-output-safe` (or `--dry-run`), `agent-mcu probe-rs-reset`, and `agent-mcu probe-rs-rtt` (live `attach`/`run` or offline `--input-log` → `Pyqt_Rtt_Viewer v2.0` JSONL → `rtt-audit`).
   - Boardless virtual CI regression: run `agent-mcu virtual-hil examples/virtual-hil/stm32f407_safety_scenario.json --json` or `agent-mcu hil-run mcu_flow.json --backend virtual --json` (deterministic stdlib playbook or JSON Lines child-process worker per `docs/VIRTUAL_HIL_INTERFACE.md`). Use `agent-mcu velxio-probe --json` before selecting `--backend velxio`; offline Velxio never fakes connectivity, and virtual runs ALWAYS keep `hardware_verified: false` with `virtual_verified: true|false`.
   - Run `agent-mcu svd-read`/`clock-check`/`fault-decode` with `--backend probe-rs|jlink|virtual|mock` (`fault-decode` core-register dumps require `--backend jlink`, `gdb`, `virtual`, or `mock`), `agent-mcu hil-run mcu_flow.json --confirm-output-safe` (or `--dry-run` / `--backend virtual` without board), `agent-mcu rtt-audit <rtt.log|rtt.jsonl>`, and `esp-fault-decode` on any crash.
