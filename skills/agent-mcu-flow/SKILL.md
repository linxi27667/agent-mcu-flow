---
name: agent-mcu-flow
description: End-to-end AI multi-MCU development and Hardware-in-the-Loop (HIL) workflow for STM32, ESP32, MSPM0, and RISC-V. Use for scaffolding projects, declarative CubeMX CLI + .ioc auditing, ESP32 anti-bricking pin checks, pure-C host FSM tests, ELF32 + -fstack-usage size gates, J-Link/SVD clock & register verification, Cortex-M/ESP32 fault decoding, and mcu_flow.json closed-loop HIL runs.
---

# agent-mcu-flow Skill (v0.2.0)

Drive embedded MCU engineering through deterministic CLI (`agent-mcu`) or stdio MCP (`agent-mcu mcp`, 16 tools) instead of guesswork:

1. **Discover environment & hardware**: `agent-mcu detect .` and `agent-mcu probe-list`.
2. **Freeze hardware truth & safety**: maintain `docs/hardware_spec.json` (with `memory_budget`); for ESP32 run `agent-mcu esp-pin-audit`; for STM32 run `agent-mcu ioc-audit` or `agent-mcu cubemx-apply`.
3. **Bottom-up setup**:
   - **Track A (CubeMX+CMake / ESP-IDF)**: use golden `.ioc` bases (`targets/stm32/base-ioc/`) + `cubemx-apply` (keeping `Core/Src/main.c` limited to `App_Init()`/`App_Poll()`) or `sdkconfig.defaults` for ESP32.
   - **Track B (Bare-Metal Registers)**: always run `agent-mcu svd-query` before writing register code.
4. **Shift-left software gates before flashing**:
   - `agent-mcu arch-check . --strict` (3-layer boundaries + `SAFE001`/`MEM001`/`LOOP001`)
   - `agent-mcu host-test .` (pure-C11 explicit FSM unit tests emitting `[FSM]` trace)
   - `agent-mcu size-gate --elf <fw.elf> --build-dir <dir> --hardware-spec docs/hardware_spec.json`
5. **Hardware-in-the-Loop closed loop**:
   - Run `agent-mcu hil-run mcu_flow.json --confirm-output-safe` (or `--dry-run` without board) to execute build, size-gate, flash, `clock-check`, `svd-read`, log capture, `log-analyze`, and generate `manifest.json` + `report.md`.
   - On any crash, run `agent-mcu fault-decode` (auto-adapts Cortex-M0+ vs M3/M4/M7/M33) or `agent-mcu esp-fault-decode`.
