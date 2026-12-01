# TI MSPM0 Target Pack (`targets/mspm0`)

Target pack for Texas Instruments **MSPM0** (ARM Cortex-M0+ / ARMv6-M) microcontrollers such as **MSPM0G3507** (80 MHz, 128 KB Flash, 32 KB SRAM) and **MSPM0L1306**.

## 1. Declarative Peripheral Generation with SysConfig CLI

TI MSPM0 projects use `.syscfg` files instead of STM32 `.ioc` files. Keep `docs/hardware_spec.json` as the single source of truth (start from [`hardware_spec.template.json`](hardware_spec.template.json)) and regenerate driver glue deterministically with TI SysConfig CLI:

```powershell
# Example headless SysConfig generation (paths depend on TI SDK & SysConfig installation)
sysconfig_cli -s "$env:MSPM0_SDK_PATH/.metadata/product.json" -o ./generated ./project.syscfg
```

Keep generated DriverLib / `ti_msp_dl_config.c` isolated below `driver/`, and enforce clean 3-layer separation (`config/ -> driver/ -> application/ -> task/`) with `agent-mcu arch-check . --strict`.

## 2. Toolchains: Arm GNU GCC + CMake or Keil MDK

- **Arm GNU GCC + CMake (`mspm0-baremetal` scaffold track)**:
  - Compiler flags: `-mcpu=cortex-m0plus -mthumb -ffreestanding -ffunction-sections -fdata-sections -fstack-usage -Wall -Wextra -Werror -Wshadow -Wdouble-promotion`
  - Verify Flash/RAM budgets and per-function stack usage via `agent-mcu size-gate` against `hardware_spec.json` (`memory_budget`).
- **Keil MDK-ARM (`UV4.exe`)**:
  - Install `TexasInstruments.MSPM0G1X0X_G3X0X_DFP` pack, then run `scripts/jlink-closed-loop.ps1 -Action Build -BuildSystem Keil` or `Cycle`.

## 3. SWD Debug Wiring & J-Link Bring-Up

| MSPM0G3507 Pin | Function | Notes |
|---|---|---|
| `PA19` | `SWDIO` | Keep reserved for SWD; never repurpose as GPIO during bring-up |
| `PA20` | `SWCLK` | Keep reserved for SWD |
| `NRST` | Hardware Reset | Required for recovery if low-power sleep or bad clock disables SWD |
| `PA10` / `PA11` | `UART0_TX` / `UART0_RX` | Default LaunchPad backchannel UART (115200 8N1) |

```powershell
# List connected J-Link probes (always pin --usb-serial)
agent-mcu probe-list

# Inspect MSPM0 peripherals offline via TI CMSIS-SVD (from MSPM0 SDK or DFP)
agent-mcu svd-query --svd MSPM0G350X.svd -p SYSCTL
agent-mcu svd-read --device MSPM0G3507 --usb-serial <SERIAL> --svd MSPM0G350X.svd -r SYSCTL.CLKSTATUS
```

## 4. ARMv6-M (Cortex-M0+) Stack-Frame HardFault Triage

Unlike Cortex-M3/M4/M7 (ARMv7-M), **Cortex-M0+ (ARMv6-M) does NOT implement `CFSR`, `HFSR`, `MMFAR`, or `BFAR`** — every synchronous bus error, unaligned access (`LDR`/`STR` on non-4-byte aligned address!), or undefined instruction escalates directly to `HardFault` (`VECTACTIVE == 3`).

`agent-mcu fault-decode` detects ARMv6-M automatically (via `SCB.CPUID` architecture field `0xC`) and performs stack-frame triage:

1. Read `SCB.ICSR` (`0xE000ED04`) to confirm `VECTACTIVE == 3` (`HardFault`).
2. Inspect `LR` (`EXC_RETURN`) bit 2:
   - `0xFFFFFFF9` -> exception frame is on **MSP**
   - `0xFFFFFFFD` -> exception frame is on **PSP**
3. Unwind the 8-word hardware-stacked frame (`R0`, `R1`, `R2`, `R3`, `R12`, `LR`, `PC`, `xPSR`) from the active stack pointer.
4. Resolve `stacked_pc` and `stacked_lr` against the compiled ELF using `arm-none-eabi-addr2line`:

```powershell
agent-mcu fault-decode --device MSPM0G3507 --usb-serial <SERIAL> --elf ./build/Debug/mspm0_firmware.elf
```

Common MSPM0G3507 HardFault root causes to check immediately from the decoded `PC`:
- **Unaligned 16-bit/32-bit access** (ARMv6-M has NO hardware unaligned access support; cast byte buffers via `memcpy` or byte shifts instead of `(uint32_t *)ptr`).
- **Uninitialized peripheral power domain** (`GPRCM.PWREN` not enabled before accessing GPIO/UART/TIMG registers).
- **Stack overflow** corrupting return frames (audit `.su` stack report via `agent-mcu size-gate`).

## 5. Quick Scaffold

```powershell
agent-mcu scaffold --track mspm0-baremetal --out ./mspm0_pilot --mcu MSPM0G3507 --sysclk-mhz 80
agent-mcu arch-check ./mspm0_pilot --strict
agent-mcu host-test ./mspm0_pilot
```
