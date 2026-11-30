# agent-mcu-flow Repository Guide

- **Zero runtime dependencies**: `src/agent_mcu_flow/` MUST rely exclusively on the Python 3.11+ standard library so every CLI/MCP command runs out-of-the-box across developer workstations and CI runners.
- **No proprietary vendor blobs**: Do not commit ST/Keil/Espressif binary installers or proprietary HAL dumps; keep `examples/stm32f407-dual-track/track_b_baremetal_reg` 100% clean-room C11 + RM0090 register definitions so `arm-none-eabi-gcc` compiles it cleanly in CI.
- **Quality gates before commit**:
  1. `uv run ruff check src tests`
  2. `uv run pytest -v`
  3. `uv run agent-mcu arch-check examples/stm32f407-dual-track/track_b_baremetal_reg --strict`
  4. `uv run agent-mcu ioc-audit examples/stm32f407-dual-track/track_a_cubemx_cmake/stm32f407_pilot.ioc --hardware-spec examples/stm32f407-dual-track/hardware_spec.json --require-cmake`
