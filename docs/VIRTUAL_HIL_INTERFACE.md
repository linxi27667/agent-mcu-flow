# Pluggable Virtual Simulation HIL Interface (v0.6.0 Implemented Contract)

This document defines the pluggable **virtual simulation HIL backend** contract implemented in `src/agent_mcu_flow/virtual_hil.py`, enabling boardless CI regression runs alongside physical probe backends (`probe-rs | jlink | openocd | pyocd | virtual | velxio`).

> **Clean-room & License Note**: Architectural concepts in this contract (process-isolated emulator workers communicating via newline-delimited JSON over `stdin`/`stdout` with dedicated `stderr` diagnostics) were informed by studying open-source multi-board emulators such as Velxio (AGPLv3). No Velxio source code, binaries, or proprietary assets are copied into `agent-mcu-flow` (MIT).

---

## 1. Design Goals & Honesty Boundaries

1. **Zero runtime Python dependencies**: The host-side adapter inside `src/agent_mcu_flow/` MUST remain stdlib-only (`subprocess`, `json`, `threading`).
2. **Process isolation**: Each emulator instance runs in its own child process so native emulator state (e.g., QEMU libraries, Renode instances, or WASM workers) never pollutes the Python runner or other test cases.
3. **Strict honesty in HIL manifests**:
   - Physical probe runs (`probe-rs`, `jlink`, `openocd`, `pyocd`) set `"hardware_verified": true` only when all hardware stages pass against connected silicon.
   - Virtual simulation runs MUST keep `"hardware_verified": false` and report `"virtual_verified": true` plus `"simulation_backend": "<adapter>"` so CI artifacts never masquerade as physical silicon sign-off.
4. **Unified telemetry pipeline**: Simulated UART/RTT output streams directly into the existing `rtt-audit` (JSONL) and `log-analyze` (`[BOOT]` / `[FSM]` timelines) gates without separate assertions.

---

## 2. Worker Subprocess Wire Protocol (JSON Lines)

A virtual HIL worker executable accepts a single JSON configuration object on `stdin` line 1, then processes JSON command objects on subsequent lines and emits JSON event objects on `stdout`. Debug diagnostics go exclusively to `stderr`.

### 2.1 Startup Configuration (`stdin` line 1)

```json
{
  "schema_version": "1.0",
  "target": "stm32",
  "device": "STM32F407ZE",
  "firmware_path": "/abs/path/to/firmware.elf",
  "machine": "stm32f407-discovery",
  "clock_hz": 168000000,
  "peripherals": [
    {"kind": "i2c_slave", "bus": 1, "address": 104, "model": "mpu6050"},
    {"kind": "uart", "bus": 1, "baud": 115200}
  ],
  "max_virtual_ms": 5000
}
```

### 2.2 Host-to-Worker Commands (`stdin` line 2+)

| Command `cmd` | Required Fields | Optional Fields | Semantics |
|---|---|---|---|
| `set_pin` | `pin` (str or int), `value` (`0 \| 1`) | `pull` (`none \| up \| down`) | Drive an external digital stimulus onto an MCU input pin. |
| `set_adc` | `channel` (int), `millivolts` (int) | — | Inject analog voltage into an ADC channel. |
| `uart_send` | `uart` (int), `data_b64` (str) | — | Push RX bytes into a simulated UART peripheral. |
| `i2c_response` | `bus` (int), `addr` (int), `data_b64` (str) | `nack` (bool) | Override next response bytes from a virtual I2C slave. |
| `spi_response` | `bus` (int), `cs` (str or int), `data_b64` (str) | — | Provide MISO bytes for the next SPI transaction. |
| `reset` | — | `mode` (`pin \| core`) | Assert simulated reset and restart execution from reset vector. |
| `read_mem` | `address` (int), `words` (int) | `width` (`8 \| 16 \| 32`) | Read simulated memory/peripheral registers for SVD assertions. |
| `step_ms` | `duration_ms` (int) | — | Advance simulation clock deterministically when lock-step mode is supported. |
| `stop` | — | — | Shut down the worker cleanly and flush final events. |

### 2.3 Worker-to-Host Events (`stdout`, one JSON object per line)

| Event `type` | Key Fields | Notes |
|---|---|---|
| `system` | `event` (`booted \| halted \| fault \| reboot \| stopped`), `virtual_ms`, `reason` | Lifecycle transitions and simulated crash notifications. |
| `gpio_change` | `pin`, `state` (`0 \| 1`), `virtual_ms` | Driven pin output transition for timing/FSM checks. |
| `gpio_dir` | `pin`, `dir` (`in \| out \| af \| analog`), `virtual_ms` | Direction/mux reconfiguration event. |
| `uart_tx` | `uart`, `data_b64` or `text`, `virtual_ms` | Batched or line-buffered UART TX bytes. |
| `rtt_tx` | `channel`, `level`, `message`, `virtual_ms` | Maps directly to `Pyqt_Rtt_Viewer v2.0` JSONL records for `rtt-audit`. |
| `i2c_trace` | `bus`, `addr`, `op`, `data_hex`, `virtual_ms` | Bus-level protocol assertion trace. |
| `spi_event` | `bus`, `cs`, `tx_hex`, `rx_hex`, `virtual_ms` | SPI transfer verification record. |
| `mem_read_reply` | `request_id`, `address`, `words_u32` | Reply to `read_mem` enabling `svd-read` / `clock-check` parity. |
| `error` | `message`, `fatal` (bool) | Worker startup or runtime failure. |

---

## 3. Python Adapter Interface (`src/agent_mcu_flow/virtual_hil.py`)

Implemented under `src/agent_mcu_flow/virtual_hil.py` compatible with `TargetBackend` and `hil_runner.py`:

- **`VirtualScenarioBackend` (`backend="virtual"`, `engine="playbook"`)**: Pure-stdlib deterministic state machine and timeline/stimulus replayer supporting `read_words`, `read_core_regs`, `set_pin`, `set_adc`, `send_uart`, `drain_events`, and `stop`.
- **`run_jsonl_worker_session` (`backend="virtual"`, `engine="worker"`)**: Process-isolated child runner speaking Section 2 JSON Lines over `stdin`/`stdout` with dedicated `stderr` diagnostics.
- **`probe_velxio` / `run_velxio_hil_session` (`backend="velxio"`)**: Optional external bridge adapter probing `VELXIO_URL` (default `http://127.0.0.1:3080` `/health`), `VELXIO_CLI` / `velxio`, or `VELXIO_MCP_SCRIPT`. Uses a minimal pure-stdlib RFC 6455 WebSocket client for `/api/simulation/ws/{client_id}` and never fabricates connections when offline.

```python
from typing import Protocol, Any

class VirtualHilBackend(Protocol):
    name: str  # e.g., "qemu", "renode", "custom-worker"

    def start(self, config: dict[str, Any]) -> None: ...
    def read_words(self, addresses: list[int], *, halt: bool = False) -> dict[int, int]: ...
    def read_core_regs(self) -> dict[str, int]: ...
    def set_pin(self, pin: str | int, value: int) -> None: ...
    def send_uart(self, uart: int, payload: bytes) -> None: ...
    def drain_events(self, timeout_s: float = 0.5) -> list[dict[str, Any]]: ...
    def stop(self) -> None: ...
```

Integrating `read_words` / `read_core_regs` reuses the existing zero-dependency `SvdDevice`, `analyze_stm32_clock`, and `decode_cortex_m_fault` engines unchanged.

---

## 4. Candidate Pluggable Virtual Backends

| Adapter | Best For | License / Packaging | Notes |
|---|---|---|---|
| **QEMU** (`qemu-system-arm` / Espressif QEMU) | STM32F1/F4 basic peripherals, ESP32/ESP32-S3/ESP32-C3 | GPLv2 (external binary) | Strong CI availability via prebuilt container images; limited analog/DMA fidelity. |
| **Renode** | Multi-node STM32/MSPM0/RISC-V peripheral models + Robot-style scenarios | BSD-3-Clause (external binary) | Excellent peripheral modeling and deterministic virtual time. |
| **Custom JSONL Worker** | Domain-specific plant models (motors, relays, CAN peers) | Repo-local | Implements Section 2 protocol in Python, Rust, or C. |
| **Browser/Desktop Simulators (e.g., Velxio)** | Interactive circuit + sensor visualization | AGPLv3 (external service only) | Integrate solely via external CLI/HTTP/stdio boundary; never vendor into MIT core. |

---

## 5. `mcu_flow.json` Configuration Extension (Implemented)

```json
{
  "project": "stm32f407_ci_virtual",
  "target": "stm32",
  "device": "STM32F407ZETx",
  "hardware": {
    "backend": "virtual",
    "hse_mhz": 8,
    "expect_sysclk_mhz": 168
  },
  "virtual_hardware": {
    "enabled": true,
    "backend": "virtual",
    "worker_cmd": ["python3", "examples/virtual-hil/sample_jsonl_worker.py"],
    "virtual_ms": 2000,
    "stimuli": [
      {"at_ms": 200, "cmd": "set_pin", "pin": "PA0", "value": 1}
    ],
    "assertions": {
      "required_log_patterns": ["\\[BOOT\\].*BOOT_OK", "\\[FSM\\] SAFETY"],
      "forbidden_log_patterns": ["HardFault", "assert_failed"]
    }
  }
}
```

When `--backend virtual` or `--backend velxio` is selected in `hil-run` (or `agent-mcu virtual-hil`), `manifest.json` records `hardware_verified: false`, `virtual_verified: true|false`, and `simulation_backend: "virtual"|"velxio"`, preserving strict separation between software/simulation CI passes and physical bench sign-off.

### External Velxio OSS vs Pro Honesty Note

Self-hosted Velxio OSS (`ghcr.io/davidmonterocrespo24/velxio:master`) supports **AVR, RP2040, and ESP32/S3/C3** via QEMU/browser workers. **STM32 and Raspberry Pi Linux** are only enabled in Velxio Pro/Desktop. When `--backend velxio` detects an OSS endpoint for `stm32`, `agent-mcu` returns `status: "unsupported_board"`, `passed: false`, and `virtual_verified: false`, pointing to `--backend virtual` or a custom QEMU/Renode JSONL worker.
