# STM32 Target Pack (`targets/stm32`)

First-class target pack for STMicroelectronics STM32 Cortex-M MCUs under `agent-mcu-flow`.

## Golden Clock `.ioc` Templates (`base-ioc/`)

All five golden bases target **STM32CubeMX 6.16.1**, enforce **SWD on `PA13`/`PA14`** (debugger lockout protection), and generate **CMake** toolchains so CubeMX remains authoritative for PLL clock trees while AI applies peripherals declaratively via `agent-mcu cubemx-apply`:

| Template | MCU | HSE | SYSCLK | HCLK | APB1 | APB2 | Flash WS |
|---|---|---:|---:|---:|---:|---:|---|
| `STM32F407ZET6_HSE8_168MHz_CMake.ioc` | STM32F407ZET6 (LQFP144) | 8 MHz | 168 MHz | 168 MHz | 42 MHz | 84 MHz | `FLASH_LATENCY_5` |
| `STM32F407ZET6_HSE25_168MHz_CMake.ioc` | STM32F407ZET6 (LQFP144) | 25 MHz | 168 MHz | 168 MHz | 42 MHz | 84 MHz | `FLASH_LATENCY_5` |
| `STM32F103C8T6_HSE8_72MHz_CMake.ioc` | STM32F103C8T6 (LQFP48) | 8 MHz | 72 MHz | 72 MHz | 36 MHz | 72 MHz | `FLASH_LATENCY_2` |
| `STM32G431CBU6_HSE8_170MHz_CMake.ioc` | STM32G431CBU6 (UFQFPN48) | 8 MHz | 170 MHz | 170 MHz | 170 MHz | 170 MHz | `FLASH_LATENCY_4` |
| `STM32H743VIT6_HSE25_480MHz_CMake.ioc` | STM32H743VIT6 (LQFP100) | 25 MHz | 480 MHz | 240 MHz | 120 MHz | 120 MHz | `FLASH_LATENCY_4` |

> `templates/base-ioc/` is retained for backward compatibility; `find_golden_base_ioc()` searches `targets/stm32/base-ioc/` first.

## Recommended Workflow

```powershell
# 1. Scaffold a new project (Track A: CubeMX+CMake, or Track B: Bare-Metal Registers)
agent-mcu scaffold --track stm32-cubemx-cmake --out ./my_stm32_app --mcu STM32F407ZET6 --hse-mhz 8 --sysclk-mhz 168

# 2. Compile declarative CubeMX UM1718 script (add --execute when CubeMX is installed)
agent-mcu cubemx-apply ./my_stm32_app/docs/hardware_spec.json --out-dir ./my_stm32_app

# 3. Audit generated .ioc against hardware_spec.json
agent-mcu ioc-audit ./my_stm32_app/my_stm32_app.ioc --hardware-spec ./my_stm32_app/docs/hardware_spec.json --require-cmake

# 4. Run 3-layer architecture gate & host unit tests before flashing
agent-mcu arch-check ./my_stm32_app --strict
agent-mcu host-test ./my_stm32_app

# 5. Hardware-in-the-Loop verification via J-Link / SWD
agent-mcu clock-check --device STM32F407ZE --usb-serial <SERIAL> --hse-mhz 8 --expect-sysclk-mhz 168 --strict-warnings
agent-mcu fault-decode --device STM32F407ZE --usb-serial <SERIAL> --elf ./my_stm32_app/build/Debug/my_stm32_app.elf
```

## Reference Pilot

See [`examples/stm32f407-dual-track/`](../../examples/stm32f407-dual-track/) for both CubeMX+CMake (Track A) and pure RM0090 register-level C11 (Track B) implementations with `safety_fsm.c`, `-fstack-usage`, host tests, and `mcu_flow.json`.
