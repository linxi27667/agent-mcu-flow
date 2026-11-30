# STM32F407ZET6 Dual-Track Pilot (`agent-mcu-flow`)

Two parallel implementations driven by the exact same hardware single source of truth ([hardware_spec.json](hardware_spec.json)):

1. **`track_a_cubemx_cmake/`**: Declarative CubeMX CLI (`STM32F407ZET6_HSE8_168MHz_CMake.ioc` golden clock base + UM1718 peripheral script) + zero-conflict `cmake/user_app.cmake` + 3-layer architecture.
2. **`track_b_baremetal_reg/`**: 100% self-contained RM0090 register-level C11 firmware (`PWR Scale 1 -> HSE 8MHz -> FLASH 5WS -> PLL 168MHz -> SysTick/DWT -> PG2 LED_RUN + USART1 115200`), cross-compiled automatically on every push in GitHub Actions with `arm-none-eabi-gcc`.

## Quick Verification Commands

```powershell
# Track A: Compile CubeMX UM1718 script from hardware_spec.json (add --execute on a machine with CubeMX)
agent-mcu cubemx-apply examples/stm32f407-dual-track/hardware_spec.json --out-dir examples/stm32f407-dual-track/track_a_cubemx_cmake

# Track B: Cross-compile real STM32F407ZET6 firmware (.elf / .hex / .bin)
cmake --preset Debug -S examples/stm32f407-dual-track/track_b_baremetal_reg
cmake --build --preset Debug --project-dir examples/stm32f407-dual-track/track_b_baremetal_reg

# Architecture gate on both tracks
agent-mcu arch-check examples/stm32f407-dual-track/track_a_cubemx_cmake
agent-mcu arch-check examples/stm32f407-dual-track/track_b_baremetal_reg

# On hardware with J-Link: verify real 168 MHz SYSCLK + Flash Wait States
agent-mcu clock-check --device STM32F407ZE --usb-serial <SERIAL> --hse-mhz 8 --expect-sysclk-mhz 168 --strict-warnings
```
