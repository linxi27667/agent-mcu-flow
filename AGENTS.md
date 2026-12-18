# agent-mcu-flow Repository Guide

- **Zero runtime dependencies**: `src/agent_mcu_flow/` MUST rely exclusively on the Python 3.11+ standard library.
- **Single `main` + pluggable `targets/<mcu>/`**: Never split MCU families into separate Git branches. Add new MCU families under `targets/<family>/` with `target.json`, templates, and scripts.
- **No proprietary vendor blobs or personal paths**: Keep every file clean-room open-source (zero personal directories, zero company strings, zero secrets).
- **Quality gates before commit**:
  1. `uv run ruff check src tests targets/esp32/scripts/serial-capture.py`
  2. `uv run python -m pytest -v`
  3. `uv run agent-mcu arch-check examples/stm32f407-dual-track/track_b_baremetal_reg --strict --bsp-layer-check`
  4. `uv run agent-mcu arch-check examples/esp32s3-idf-pilot --strict --bsp-layer-check`
  5. `uv run agent-mcu esp-pin-audit examples/esp32s3-idf-pilot/docs/pinmap.json`
  6. `uv run agent-mcu ioc-audit examples/stm32f407-dual-track/track_a_cubemx_cmake/stm32f407_pilot.ioc --hardware-spec examples/stm32f407-dual-track/hardware_spec.json --require-cmake`
  7. `uv run agent-mcu repo-hygiene examples/stm32f407-dual-track/track_a_cubemx_cmake --expected-ioc stm32f407_pilot.ioc`
