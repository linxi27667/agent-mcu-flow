# ESP32-S3 ESP-IDF Pilot (`agent-mcu-flow`)

End-to-end reference firmware for **ESP32-S3-WROOM-1-N16R8** (16 MB Flash, 8 MB Octal PSRAM, Wi-Fi enabled) demonstrating:

1. **Zero-conflict Pinmap Audit (`docs/pinmap.json`)**: Avoids SPI Flash (`GPIO26-32`), Octal PSRAM (`GPIO33-37`), strapping pins (`GPIO0/3/45/46`), and `ADC2 + Wi-Fi` (`GPIO11-20`) traps.
2. **Strict 3-Layer C11 Architecture**: `application/safety_fsm.c` has zero ESP-IDF or FreeRTOS includes and runs natively on the host PC via `agent-mcu host-test`.
3. **Declarative HIL Orchestration (`mcu_flow.json`)**: Chains `arch-check --strict`, `esp-pin-audit`, `host-test`, `idf.py build`, `idf.py flash`, and timed UART capture/fault decoding.

## Quick Verification Commands

```powershell
# 1. Static architecture & ESP32-S3 pinmap gates (zero hardware needed)
agent-mcu arch-check examples/esp32s3-idf-pilot --strict
agent-mcu esp-pin-audit examples/esp32s3-idf-pilot/docs/pinmap.json --json

# 2. Native PC host unit tests on safety_fsm.c (with FSM_ENABLE_HOST_PRINTF trace)
agent-mcu host-test examples/esp32s3-idf-pilot

# 3. Declarative HIL dry-run (generates evidence/manifest.json + report.md)
agent-mcu hil-run examples/esp32s3-idf-pilot/mcu_flow.json --dry-run

# 4. Real ESP32-S3 build, flash, and capture cycle (requires ESP-IDF + pyserial)
pwsh -File targets/esp32/scripts/espidf-cycle.ps1 -Action Cycle -ProjectPath examples/esp32s3-idf-pilot -Port COM6 -Target esp32s3 -ConfirmOutputSafe -PreBuildArchCheck -PreBuildPinAudit -RequiredLogPattern @("BOOT_OK", "\[FSM\] SAFETY")
```
