# WCH CH32V RISC-V Target Extension Guide (`targets/ch32_riscv`)

This directory serves two roles:
1. Quick-start reference for **WCH CH32V** RISC-V MCUs (`CH32V003`, `CH32V203`, `CH32V307`) with `wlink` / OpenOCD.
2. **Contributor blueprint** showing how to add any new MCU architecture to `agent-mcu-flow` on the single `main` branch **without modifying the core Python engine**.

## 1. Zero-Core-Edit Target Extension Pattern

`agent-mcu-flow` keeps core verifiers (`arch-check`, `host-test`, `size-gate`, `log-analyze`, `svd-query`) architecture-agnostic. To add a new MCU family:

1. Create `targets/<family>/target.json` describing `id`, `name`, `family`, `arch`, `toolchains`, and `probes`.
2. Add `targets/<family>/README.md` with wiring, flashing, and fault-triage commands.
3. Optionally add `hardware_spec.template.json` or target helper scripts under `targets/<family>/scripts/`.
4. Use `mcu_flow.json`'s `external_capture_cmd` and custom `build.cmd` / `flash.cmd` hooks to plug your probe directly into the declarative HIL pipeline without touching `src/agent_mcu_flow/`.

## 2. WCH CH32V Build, Flash (`wlink` / OpenOCD), and Verification

### Toolchain & Architecture Flags
- **CH32V003**: `riscv-none-elf-gcc -march=rv32ec_zicsr -mabi=ilp32e -fstack-usage -Wall -Wextra -Werror`
- **CH32V203 / CH32V307**: `riscv-none-elf-gcc -march=rv32imac_zicsr -mabi=ilp32 -fstack-usage -Wall -Wextra -Werror`

### Flashing & Debug with `wlink` (WCH-LinkE)

```powershell
# Probe detection & chip info
wlink status

# Flash compiled ELF/BIN
wlink flash ./build/Debug/ch32_firmware.elf

# Optional SDI print capture (WCH single-wire debug console)
wlink sdi-print --watch
```

### Alternative: OpenOCD (WCH Fork) + RISC-V CSR Fault Triage

```powershell
# Start OpenOCD with WCH-LinkE
openocd -f wch-riscv.cfg -c "init; halt; reg mcause; reg mepc; reg mtval; exit"

# Resolve faulting mepc address to C source line
riscv-none-elf-addr2line -f -C -e ./build/Debug/ch32_firmware.elf <MEPC_HEX>
```

### Core `agent-mcu` Gates That Work Out-of-the-Box on CH32V

```powershell
# 1. 3-layer architecture & safety rules (DEP001, SAFE001, LOOP001, MEM001, SIZE001)
agent-mcu arch-check ./my_ch32_project --strict

# 2. Pure-business C11 host unit tests (zero hardware needed)
agent-mcu host-test ./my_ch32_project

# 3. Zero-dependency ELF32 Flash/RAM + GCC -fstack-usage budget gate
agent-mcu size-gate --elf ./my_ch32_project/build/Debug/ch32_firmware.elf --build-dir ./my_ch32_project/build/Debug --flash-kb 64 --ram-kb 20 --max-func-stack 512

# 4. Structured [BOOT] / [FSM] log analysis
agent-mcu log-analyze ./logs/ch32_uart.log
```
