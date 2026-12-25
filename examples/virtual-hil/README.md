# Virtual HIL Examples (`virtual` & `velxio` Backends)

Boardless regression scenarios demonstrating `agent-mcu-flow` v0.6.0's two virtual HIL modes:

| File | Purpose |
|---|---|
| `stm32f407_safety_scenario.json` | Deterministic STM32F407 playbook with 168 MHz RCC/FLASH snapshot, `PA0` fault stimulus -> `PG13` LED toggle, FSM state transitions, RTT logs, and assertions. |
| `esp32s3_velxio_scenario.json` | Dual-use ESP32-S3 scenario runnable locally via `--backend virtual` or against a self-hosted Velxio Docker container via `--backend velxio`. |
| `mcu_flow.virtual.json` | Declarative `mcu_flow.json` running `arch_check` + `virtual_flash_check` + `virtual_sim` + `clock_check` with `hardware_verified: false` and `virtual_verified: true`. |
| `sample_jsonl_worker.py` | Minimal stdlib-only reference worker implementing the JSON Lines wire protocol in `docs/VIRTUAL_HIL_INTERFACE.md`. |
| `README.md` | Quickstart commands, Velxio self-hosting guide, and CI integration notes. |

## Quickstart (No Board Required)

```bash
# 1. Run deterministic STM32F407 playbook scenario
uv run agent-mcu virtual-hil examples/virtual-hil/stm32f407_safety_scenario.json --out-dir /tmp/vhil_stm32 --json

# 2. Run declarative mcu_flow.json via unified --backend virtual switching
uv run agent-mcu hil-run examples/virtual-hil/mcu_flow.virtual.json --backend virtual --evidence-dir /tmp/ev_vhil --json

# 3. Reuse zero-dependency clock-check directly against the virtual scenario
uv run agent-mcu clock-check --backend virtual --scenario examples/virtual-hil/stm32f407_safety_scenario.json --family STM32F407ZE --hse-mhz 8 --expect-sysclk-mhz 168 --json

# 4. Probe external Velxio service / CLI (returns honest offline hints if unavailable)
uv run agent-mcu velxio-probe --json
```

## Optional External Velxio Bridge (`--backend velxio`)

Velxio is AGPLv3 and is **never vendored** into MIT `agent-mcu-flow`. Run it as an external container/service only when you want browser/QEMU emulation:

```bash
docker run -d --name velxio -p 3080:80 \
  -v velxio-data:/app/data \
  -v velxio-arduino-libs:/root/.arduino15 \
  -v velxio-ccache:/var/cache/ccache \
  -v velxio-build:/var/lib/velxio-build \
  ghcr.io/davidmonterocrespo24/velxio:master

# Set endpoint explicitly (or rely on default http://127.0.0.1:3080 probe)
export VELXIO_URL=http://127.0.0.1:3080
uv run agent-mcu velxio-probe --json
uv run agent-mcu virtual-hil examples/virtual-hil/esp32s3_velxio_scenario.json --backend velxio --json
```

> **Honesty Boundary**: The self-hosted Velxio OSS image supports **AVR, RP2040, and ESP32/S3/C3**. STM32 and Raspberry Pi Linux require Velxio Pro/Desktop or an external QEMU/Renode JSONL worker. When `velxio` is offline, `agent-mcu` returns `passed: false`, `virtual_verified: false`, `hardware_verified: false`, and setup instructions instead of faking success.

## Reference JSON Lines Worker

To test a custom child-process worker (QEMU, Renode, or plant simulator) implementing `docs/VIRTUAL_HIL_INTERFACE.md` Section 2, add `"worker_cmd"` to any scenario JSON:

```json
{
  "worker_cmd": ["python3", "examples/virtual-hil/sample_jsonl_worker.py"]
}
```
