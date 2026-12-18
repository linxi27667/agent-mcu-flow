---
name: agent-mcu-flow
description: End-to-end AI multi-MCU development and Hardware-in-the-Loop (HIL) workflow for STM32, ESP32, MSPM0, and RISC-V. Use for scaffolding decoupled dual-build projects, declarative CubeMX CLI + .ioc DMA/FreeRTOS NVIC auditing, EDA-to-MCU pin-contract verification, single-source Keil5+CMake sync, pure-C host tests, ELF32/.map size+DMA gates, J-Link/SVD clock & register verification, Cortex-M/ESP32 fault decoding, and mcu_flow.json closed-loop HIL runs.
---

# agent-mcu-flow Skill (v0.3.0)

Drive embedded MCU engineering through deterministic CLI (`agent-mcu`) or stdio MCP (`agent-mcu mcp`, 20 tools) instead of guesswork:

1. **Discover environment & hardware**: `agent-mcu detect .` and `agent-mcu probe-list`.
2. **Freeze hardware truth & pin contract**: maintain `docs/hardware_spec.json` (with `memory_budget`); for STM32 run `agent-mcu ioc-audit` / `cubemx-apply` (checks DMA stream conflicts, FreeRTOS NVIC priorities, safety hooks, and HAL timebase) and `agent-mcu pin-audit` against `board_pins.h` / `board_config.h` / `.ioc`; for ESP32 run `agent-mcu esp-pin-audit`.
3. **Decoupled Dual-Build & Hygiene**:
   - Prefer `stm32-cubemx-dual` (`app/` CubeMX-owned + `app/user/` self-authored + top-level `tests/host/`).
   - Edit `app/build_sources.json` and run `agent-mcu build-sync app` (keeps Keil5 AC6 `.uvprojx` and CMake `cubemx_auto.cmake` / `user_app.cmake` / `variants.cmake` in sync).
   - Enforce `agent-mcu repo-hygiene .` (single `.ioc`, zero stray `MXTmpFiles`, zero duplicate compile items, intact `USER CODE` hooks).
4. **Shift-left software gates before flashing**:
   - `agent-mcu arch-check . --strict [--explicit-style]` (3-layer boundaries + `SAFE001`/`MEM001`/`LOOP001`)
   - `agent-mcu host-test .` (pure-C11 host unit tests for FSMs & ring buffers)
   - `agent-mcu size-gate --elf <fw.elf> --map <fw.map> --build-dir <dir> --hardware-spec docs/hardware_spec.json` (Flash/RAM, `-fstack-usage`, and DMA SRAM vs CCMRAM/DTCM placement)
5. **Hardware-in-the-Loop closed loop**:
   - Run `agent-mcu hil-run mcu_flow.json --confirm-output-safe` (or `--dry-run` without board) and `agent-mcu fault-decode` / `esp-fault-decode` on any crash.
