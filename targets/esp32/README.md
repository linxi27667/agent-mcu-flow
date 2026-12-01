# ESP32 Target Pack (`targets/esp32`)

First-class target pack for Espressif ESP32 / ESP32-S2 / ESP32-S3 / ESP32-C3 / ESP32-C6 / ESP32-P4 under `agent-mcu-flow`.

## Hardware Guardrails & Verification Flow

1. **Pinmap Pre-Flight Audit (`esp-pin-audit`)**:
   - Blocks integrated SPI Flash pins (`GPIO26-32` on ESP32-S3, `GPIO6-11` on ESP32), Octal PSRAM pins (`GPIO33-37` on `N16R8`/`N8R8` modules), `ADC2 + Wi-Fi` conflicts, input-only output/pull errors (`GPIO34-39` on ESP32), and ESP32 `GPIO12` flash-voltage traps.
   - Warns on boot strapping pins (`GPIO0`, `GPIO3`, `GPIO45`, `GPIO46` on ESP32-S3).
2. **Host-Side Pure C11 Testing (`host-test`)**:
   - Keep business state machines (e.g., `application/safety_fsm.c`) free of `esp_*.h` and `freertos/*.h` so they compile and run on the host workstation in milliseconds before touching flash.
3. **Closed-Loop Build, Flash, and Timed Serial Capture**:
   - Use [`scripts/espidf-cycle.ps1`](scripts/espidf-cycle.ps1) and [`scripts/serial-capture.py`](scripts/serial-capture.py) for non-interactive log capture and automated pattern acceptance (`BOOT_OK`, `[FSM]` transitions, zero `Guru Meditation Error` / `Task watchdog`).
4. **Crash & Panic Triage (`esp-fault-decode`)**:
   - Parses Guru Meditation (`EXCVADDR`, `PC`, `A0`, `Backtrace`), Task WDT, Stack Canary, Brownout, Heap OOM, and Boot Loops, with optional `xtensa-esp32s3-elf-addr2line` / `riscv32-esp-elf-addr2line` symbol resolution.

## Quick Commands

```powershell
# 1. Scaffold an ESP-IDF project
agent-mcu scaffold --track esp32-idf --out ./my_esp_app --mcu esp32s3

# 2. Run static gates before building
agent-mcu arch-check ./my_esp_app --strict
agent-mcu esp-pin-audit ./my_esp_app/docs/pinmap.json
agent-mcu host-test ./my_esp_app

# 3. Run timed UART capture (requires optional pyserial: pip install pyserial)
python targets/esp32/scripts/serial-capture.py --port COM6 --baud 115200 --seconds 15 --out ./logs/boot.log --required "BOOT_OK" --forbidden "Guru Meditation"

# 4. End-to-end ESP-IDF build -> flash -> capture cycle
pwsh -File targets/esp32/scripts/espidf-cycle.ps1 -Action Cycle -ProjectPath ./examples/esp32s3-idf-pilot -Port COM6 -Target esp32s3 -ConfirmOutputSafe -RequiredLogPattern @("BOOT_OK", "\[FSM\] SAFETY")

# 5. Decode captured panic log
agent-mcu esp-fault-decode ./logs/boot.log --chip esp32s3 --elf ./examples/esp32s3-idf-pilot/build/esp32s3_pilot.elf
```

## Reference Pilot

See [`examples/esp32s3-idf-pilot/`](../../examples/esp32s3-idf-pilot/) for a complete ESP32-S3-WROOM-1-N16R8 project with a conflict-free `docs/pinmap.json`, pure C11 `safety_fsm.c`, host unit tests, and `mcu_flow.json`.
