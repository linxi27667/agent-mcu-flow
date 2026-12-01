# Real Hardware Bring-Up & Silicon Validation Checklist (v1.0.0 Sign-Off)

This checklist defines the required real-silicon acceptance evidence before tagging `v1.0.0`. Every hardware step requires a physical board, pinned probe serial / serial port, and saved JSON/log evidence under `evidence/`.

> **Safety Pre-Check (Mandatory Before Any Flash)**
> - Disconnect or interlock high-current loads, motors, heaters, and relay outputs.
> - Confirm probe voltage reference (`VTref = 3.3V`) and common ground (`GND`).
> - Pass `--confirm-output-safe` / `-ConfirmOutputSafe` only after visual bench verification.

---

## 1. STM32F407ZET6 Validation (Track A CubeMX+CMake + Track B Bare-Metal)

### Bench Setup
- Board: STM32F407ZET6 (HSE = 8 MHz crystal, `PG2` LED_RUN, `PA9/PA10` USART1, `PA13/PA14` SWD)
- Probe: SEGGER J-Link connected via SWD + NRST
- Host tools: STM32CubeMX 6.16.1, STM32CubeCLT (`arm-none-eabi-gcc`, `cmake`, `ninja`), SEGGER J-Link Software Pack

### Sign-Off Steps

- [ ] **1.1 Probe Discovery & Serial Pinning**
  ```powershell
  agent-mcu probe-list --json
  ```
  - **Pass criteria**: J-Link probe appears with unique USB serial number `<SN>`. Record `<SN>` for all downstream commands (never rely on implicit auto-selection).

- [ ] **1.2 Declarative CubeMX 6.16.1 Headless Apply (`-q`) — Track A**
  ```powershell
  agent-mcu cubemx-apply examples/stm32f407-dual-track/hardware_spec.json `
    --out-dir examples/stm32f407-dual-track/track_a_cubemx_cmake `
    --execute --json
  agent-mcu ioc-audit examples/stm32f407-dual-track/track_a_cubemx_cmake/stm32f407_pilot.ioc `
    --hardware-spec examples/stm32f407-dual-track/hardware_spec.json `
    --require-cmake --json
  ```
  - **Pass criteria**: CubeMX exits 0 with zero `KO`/`Exception` tokens in output; `ioc-audit` reports `errors == 0`, `swd_enabled == true`, `SYSCLK == 168 MHz`, `toolchain == CMake`.

- [ ] **1.3 Static Gates, Host Tests & CMake Cross-Compile — Track B**
  ```powershell
  agent-mcu arch-check examples/stm32f407-dual-track/track_b_baremetal_reg --strict --json
  agent-mcu host-test examples/stm32f407-dual-track/track_b_baremetal_reg --json
  cmake --preset Debug -S examples/stm32f407-dual-track/track_b_baremetal_reg
  cmake --build --preset Debug --project-dir examples/stm32f407-dual-track/track_b_baremetal_reg
  agent-mcu size-gate `
    --elf examples/stm32f407-dual-track/track_b_baremetal_reg/build/Debug/stm32f407_baremetal.elf `
    --build-dir examples/stm32f407-dual-track/track_b_baremetal_reg/build/Debug `
    --flash-kb 512 --ram-kb 128 --max-flash-pct 85 --max-ram-pct 85 --max-func-stack 512 --json
  ```
  - **Pass criteria**: `arch-check` 0 errors / 0 warnings; `host-test` 100% pass (lifecycle + fault latch + wraparound); CMake produces `.elf/.hex/.bin/.su` with zero warnings; `size-gate` reports `passed == true` and zero dynamic stacks.

- [ ] **1.4 Flash & Live Clock Tree Verification (`168 MHz` + Flash 5WS)**
  ```powershell
  # Flash via declarative HIL runner or scripts/jlink-closed-loop.ps1 with -ConfirmOutputSafe
  agent-mcu clock-check --backend jlink --device STM32F407ZE --usb-serial <SN> `
    --hse-mhz 8 --expect-sysclk-mhz 168 --strict-warnings --json
  ```
  - **Pass criteria**: `passed == true`, `warnings == []`, `SYSCLK == 168.0`, `HCLK == 168.0`, `PCLK1 == 42.0`, `PCLK2 == 84.0`, `FLASH_ACR.LATENCY == 5`.

- [ ] **1.5 CMSIS-SVD Peripheral Register Readback**
  ```powershell
  agent-mcu svd-read --backend jlink --device STM32F407ZE --usb-serial <SN> `
    --svd <STM32F407.svd> `
    -r RCC.CR RCC.CFGR GPIOG.MODER USART1.CR1 `
    -e RCC.CR.HSERDY=1 -e RCC.CR.PLLRDY=1 -e RCC.CFGR.SWS=2 -e GPIOG.MODER.MODER2=1 --json
  ```
  - **Pass criteria**: `passed == true`; all bitfield assertions evaluate `PASS` on live silicon.

- [ ] **1.6 Runtime Boot & FSM Log Verification**
  - Capture USART1 (`115200 8N1`) or SEGGER RTT CH0 for 10 seconds and run `agent-mcu log-analyze <log>`.
  - **Pass criteria**: `[BOOT] STM32F407ZET6 SYSCLK=168MHz ... BOOT_OK` present; `[FSM] SAFETY SAFETY_IDLE -> SAFETY_PRECHECK` and `SAFETY_PRECHECK -> SAFETY_ACTIVE` observed; `PG2` LED toggles at 1 Hz; `primary_issue == "clean"`.

- [ ] **1.7 Injected HardFault Triage (`fault-decode --elf`)**
  - Temporarily flash a test build with a deliberate invalid dereference (e.g., `*(volatile uint32_t *)0x200FFFF0UL = 0xDEADBEEFUL;`) or `UDF` instruction, allow MCU to trap in `HardFault_Handler`, then run:
  ```powershell
  agent-mcu fault-decode --backend jlink --device STM32F407ZE --usb-serial <SN> `
    --elf examples/stm32f407-dual-track/track_b_baremetal_reg/build/Debug/stm32f407_baremetal.elf --json
  ```
  - **Pass criteria**: `has_fault == true`; `CFSR` / `HFSR` / `BFAR` (if precise bus fault) decoded; `fault_pc` resolves via `arm-none-eabi-addr2line` to the exact injected C source file and line number. Revert test fault and re-flash clean firmware afterward.

---

## 2. ESP32-S3 Validation (`examples/esp32s3-idf-pilot`)

### Bench Setup
- Board: ESP32-S3-WROOM-1-N16R8 DevKit connected via USB-Serial/JTAG or UART0 (`<PORT>`, e.g., `COM6` / `/dev/ttyACM0`)
- Host tools: ESP-IDF 5.x (`idf.py`), Python + optional `pyserial` (`targets/esp32/scripts/serial-capture.py`)

### Sign-Off Steps

- [ ] **2.1 Static Architecture, Pinmap Audit & Host Unit Tests**
  ```powershell
  agent-mcu arch-check examples/esp32s3-idf-pilot --strict --json
  agent-mcu esp-pin-audit examples/esp32s3-idf-pilot/docs/pinmap.json --json
  agent-mcu host-test examples/esp32s3-idf-pilot --json
  ```
  - **Pass criteria**: `arch-check` 0 errors / 0 warnings; `esp-pin-audit` `passed == true`, `errors == 0`, `warnings == 0` (no Flash/PSRAM/strapping/ADC2+Wi-Fi traps); `host-test` 100% pass.

- [ ] **2.2 ESP-IDF Build & Flash**
  ```powershell
  cd examples/esp32s3-idf-pilot
  idf.py set-target esp32s3
  idf.py build
  idf.py -p <PORT> flash
  ```
  - **Pass criteria**: Clean build with zero errors; flash verification succeeds on `<PORT>`.

- [ ] **2.3 Timed Serial Boot & FSM Log Capture**
  ```powershell
  python targets/esp32/scripts/serial-capture.py `
    --port <PORT> --baud 115200 --seconds 15 --reset `
    --out evidence/esp32s3-boot.log `
    --required "BOOT_OK" --required "\[FSM\] SAFETY" `
    --forbidden "Guru Meditation Error" --forbidden "Task watchdog" --json
  agent-mcu log-analyze evidence/esp32s3-boot.log --json
  ```
  - **Pass criteria**: `[BOOT] ESP32-S3 ... BOOT_OK` and `HEAP internal=... psram=...` captured; `[FSM] SAFETY` transitions logged; zero watchdog, brownout, or panic events.

- [ ] **2.4 Injected Panic Capture & `esp-fault-decode`**
  - Flash a temporary test build with a NULL dereference (`*(volatile int *)0 = 1;`), capture the Guru Meditation serial dump to `evidence/esp32s3-panic.log`, then run:
  ```powershell
  agent-mcu esp-fault-decode evidence/esp32s3-panic.log `
    --chip esp32s3 --elf examples/esp32s3-idf-pilot/build/esp32s3_idf_pilot.elf --json
  ```
  - **Pass criteria**: `has_fault == true`, `"guru_meditation"` in `categories`, `EXCVADDR` / `PC` / `Backtrace` extracted, and `resolved_symbols` maps the faulting PC back to the injected C source file and line via `xtensa-esp32s3-elf-addr2line`. Revert test fault and re-flash clean firmware.

---

## 3. TI MSPM0G3507 Validation (Cortex-M0+ / ARMv6-M)

### Bench Setup
- Board: LP-MSPM0G3507 LaunchPad or custom MSPM0G3507 board (`PA19` SWDIO, `PA20` SWCLK, `NRST`)
- Probe: SEGGER J-Link (connected to SWD header; remove LaunchPad XDS110 jumpers if using external J-Link)

### Sign-Off Steps

- [ ] **3.1 Scaffold & Static Gates**
  ```powershell
  agent-mcu scaffold --track mspm0-baremetal --out ./tmp/mspm0_verify --mcu MSPM0G3507 --sysclk-mhz 80 --json
  agent-mcu arch-check ./tmp/mspm0_verify --strict --json
  agent-mcu host-test ./tmp/mspm0_verify --json
  ```
  - **Pass criteria**: Scaffold succeeds; `arch-check --strict` reports 0 errors / 0 warnings; host tests pass.

- [ ] **3.2 Probe Attach & SVD Clock Status Readback**
  ```powershell
  agent-mcu svd-read --backend jlink --device MSPM0G3507 --usb-serial <SN> `
    --svd <MSPM0G350X.svd> -r SYSCTL.CLKSTATUS --json
  ```
  - **Pass criteria**: SWD connects cleanly without disabling `PA19`/`PA20`; `SYSCTL.CLKSTATUS` reads back valid oscillator lock status.

- [ ] **3.3 Cortex-M0+ (ARMv6-M) Stack-Frame HardFault Decode**
  - Trigger a deliberate unaligned 32-bit read or invalid bus access on MSPM0G3507 so the CPU enters `HardFault_Handler`, then run:
  ```powershell
  agent-mcu fault-decode --backend jlink --device MSPM0G3507 --usb-serial <SN> `
    --elf <mspm0_firmware.elf> --json
  ```
  - **Pass criteria**: `fault-decode` identifies **ARMv6-M / Cortex-M0+** (gracefully handling absence of `CFSR`/`HFSR`/`BFAR`), inspects `ICSR.VECTACTIVE == 3` and `EXC_RETURN` (`MSP` vs `PSP`), unwinds the 8-word stacked frame (`R0-R3, R12, LR, PC, xPSR`), and resolves `fault_pc` via `arm-none-eabi-addr2line` to the injected fault site.

---

## 4. Release Sign-Off Record

| Target | Board Revision | Probe / Port | Firmware Git SHA | Result | Operator / Date |
|---|---|---|---|---|---|
| STM32F407ZET6 | | | | `[ ] PASS` | |
| ESP32-S3-WROOM-1 | | | | `[ ] PASS` | |
| MSPM0G3507 | | | | `[ ] PASS` | |
