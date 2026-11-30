---
name: agent-mcu-flow
description: End-to-end AI MCU development and J-Link/SVD hardware closed-loop workflow for STM32 and ESP32. Use when starting MCU projects from CubeMX or bare-metal registers, auditing .ioc files against schematics, verifying clocks/registers via CMSIS-SVD, enforcing 3-layer C architecture, or decoding Cortex-M HardFaults.
---

# agent-mcu-flow Skill

Drive embedded MCU engineering through deterministic CLI/MCP verification instead of guesswork:

1. **Detect environment**: `agent-mcu detect <project_path>`
2. **Freeze hardware truth**: maintain `docs/hardware_spec.json` (MCU, HSE, target SYSCLK, SWD pins, peripherals).
3. **Bottom-up setup (choose track)**:
   - **Track A (CubeMX + CMake)**: use golden base `.ioc` + `agent-mcu cubemx-apply <spec> --out-dir <dir>` (with `--execute` if CubeMX is installed), then verify with `agent-mcu ioc-audit`. Keep `Core/Src/main.c` limited to `App_Init()` / `App_Poll()`.
   - **Track B (Bare-Metal Registers)**: always run `agent-mcu svd-query` before writing register code.
4. **Static gate before flashing**: `agent-mcu arch-check <project_path> --strict`.
5. **Hardware-in-the-Loop Bring-up**:
   - Verify real clock tree & Flash wait states: `agent-mcu clock-check --device <MCU> --usb-serial <SN> --hse-mhz <MHz> --expect-sysclk-mhz <MHz> --strict-warnings`
   - Assert peripheral registers: `agent-mcu svd-read --device <MCU> --usb-serial <SN> --svd <file.svd> -r ... -e ...`
   - Triage crashes immediately: `agent-mcu fault-decode --device <MCU> --usb-serial <SN> --elf <firmware.elf>`
