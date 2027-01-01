"""Zero-dependency CMSIS-SVD register snapshot comparator & Bring-up root-cause analyzer.

Compares two MCU register dumps (e.g., healthy reference board vs. faulty board)
against a CMSIS-SVD definition to produce:
  - Per-register & bitfield-level diffs (with enum decoding and changed bit masks)
  - Undocumented / reserved changed bit detection
  - Automated Bring-up diagnostic hints (RCC clock/gate, NVIC IRQ/priority,
    GPIO MODER/AFR/OTYPER/PUPDR, DMA CR/NDTR/PAR/M0AR/error flags, bus enables)
  - Markdown & zero-CDN single-file offline HTML+SVG reports
"""
from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

from agent_mcu_flow.svd import (
    SvdDevice,
    SvdPeripheral,
    SvdRegister,
    TargetBackend,
    parse_int,
)

_GPIO_MODER_LABELS = {
    0: "Input",
    1: "Output",
    2: "AlternateFunction",
    3: "Analog",
}

_GPIO_PUPDR_LABELS = {
    0: "NoPull",
    1: "PullUp",
    2: "PullDown",
    3: "Reserved",
}

_GPIO_OSPEED_LABELS = {
    0: "Low",
    1: "Medium",
    2: "High",
    3: "VeryHigh",
}

_TEXT_ADDR_VAL_RE = re.compile(
    r"^\s*(?:0x)?([0-9a-fA-F]{8})(?:\s*<[^>]*>)?\s*[:=]\s*(?:0x)?([0-9a-fA-F]{1,8})\b"
)
_TEXT_NAMED_VAL_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*)\s*[:=]\s*(0x[0-9a-fA-F]+|\d+)\b"
)


def _escape_no_url(text: Any) -> str:
    raw = str(text or "")
    defanged = raw.replace("https://", "hxxps://").replace("http://", "hxxp://")
    return html.escape(defanged, quote=True)


def load_register_snapshot(
    source: str | Path | dict[str, Any] | TargetBackend,
    *,
    svd: SvdDevice | None = None,
) -> dict[str, Any]:
    """Load register values from JSON snapshot, svd-read output, raw text dump, dict, or TargetBackend.

    Returns ``{"by_address": {int: int}, "by_name": {"PERIPH.REG": int}, "source": str}``.
    """
    by_addr: dict[int, int] = {}
    by_name: dict[str, int] = {}
    source_desc = "inline"

    if isinstance(source, TargetBackend):
        if svd is None:
            raise ValueError("TargetBackend snapshot loading requires an SvdDevice instance")
        addrs = sorted(
            {
                p.base_address + r.address_offset
                for p in svd.peripherals.values()
                for r in p.registers.values()
            }
        )
        for addr in addrs:
            try:
                vals = source.read_words([addr], halt=False)
                by_addr[addr] = vals[addr] & 0xFFFFFFFF
            except KeyError:
                continue
        return {"by_address": by_addr, "by_name": by_name, "source": type(source).__name__}

    if isinstance(source, dict):
        payload: Any = source
        source_desc = "dict"
    else:
        path = Path(source).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Register snapshot file not found: {source}")
        source_desc = str(path)
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        stripped = raw_text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            payload = json.loads(raw_text)
        else:
            for line in raw_text.splitlines():
                m_named = _TEXT_NAMED_VAL_RE.match(line)
                if m_named:
                    val = parse_int(m_named.group(2))
                    if val is not None:
                        by_name[m_named.group(1).upper()] = val & 0xFFFFFFFF
                    continue
                m_addr = _TEXT_ADDR_VAL_RE.match(line)
                if m_addr:
                    addr = int(m_addr.group(1), 16)
                    val = int(m_addr.group(2), 16)
                    by_addr[addr] = val & 0xFFFFFFFF
            return {"by_address": by_addr, "by_name": by_name, "source": source_desc}

    def _ingest_kv(key: str, val_raw: Any) -> None:
        val = val_raw if isinstance(val_raw, int) else parse_int(str(val_raw))
        if val is None:
            return
        val32 = int(val) & 0xFFFFFFFF
        k_str = str(key).strip()
        if "." in k_str:
            by_name[k_str.upper()] = val32
            return
        addr = parse_int(k_str)
        if addr is not None:
            by_addr[int(addr)] = val32

    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_v = item.get("raw", item.get("value", item.get("hex")))
            val = raw_v if isinstance(raw_v, int) else parse_int(str(raw_v))
            if val is None:
                continue
            val32 = int(val) & 0xFFFFFFFF
            if item.get("address") is not None:
                addr = parse_int(str(item["address"]))
                if addr is not None:
                    by_addr[addr] = val32
            if item.get("peripheral") and item.get("register"):
                by_name[f"{str(item['peripheral']).upper()}.{str(item['register']).upper()}"] = val32
    elif isinstance(payload, dict):
        # 1. MockBackend format: {"memory": {"0x40023800": "0x..."}}
        if isinstance(payload.get("memory"), dict):
            for k, v in payload["memory"].items():
                _ingest_kv(str(k), v)
        # 2. svd-read output format: {"registers": [{"peripheral": ..., "register": ..., "raw": ...}]}
        regs_node = payload.get("registers")
        if isinstance(regs_node, list):
            for item in regs_node:
                if not isinstance(item, dict):
                    continue
                raw_v = item.get("raw", item.get("value", item.get("hex")))
                val = raw_v if isinstance(raw_v, int) else parse_int(str(raw_v))
                if val is None:
                    continue
                val32 = int(val) & 0xFFFFFFFF
                if item.get("address") is not None:
                    addr = parse_int(str(item["address"]))
                    if addr is not None:
                        by_addr[addr] = val32
                if item.get("peripheral") and item.get("register"):
                    by_name[f"{str(item['peripheral']).upper()}.{str(item['register']).upper()}"] = val32
        elif isinstance(regs_node, dict):
            for k, v in regs_node.items():
                _ingest_kv(str(k), v)
        # 3. Flat map: {"RCC.CR": "0x...", "0x40023800": "0x..."}
        for k, v in payload.items():
            if k in {"memory", "registers", "core_regs", "svd", "assertions", "passed", "meta"}:
                continue
            if isinstance(v, (int, str)):
                _ingest_kv(str(k), v)

    # Cross-populate address <-> name if SVD is provided
    if svd is not None:
        for periph in svd.peripherals.values():
            for reg in periph.registers.values():
                full_name = f"{periph.name.upper()}.{reg.name.upper()}"
                addr = periph.base_address + reg.address_offset
                if full_name in by_name and addr not in by_addr:
                    by_addr[addr] = by_name[full_name]
                elif addr in by_addr and full_name not in by_name:
                    by_name[full_name] = by_addr[addr]

    return {"by_address": by_addr, "by_name": by_name, "source": source_desc}


def _bit_positions(mask: int) -> list[int]:
    return [bit for bit in range(32) if (mask >> bit) & 1]


def _diagnose_register_diff(
    periph: SvdPeripheral,
    reg: SvdRegister,
    good_val: int,
    bad_val: int,
    field_diffs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Generate human-readable Bring-up diagnostics for RCC, NVIC, GPIO, DMA, FLASH, and bus diffs."""
    diags: list[dict[str, Any]] = []
    pname = periph.name.upper()
    rname = reg.name.upper()
    reg_key = f"{periph.name}.{reg.name}"
    xor_mask = (good_val ^ bad_val) & 0xFFFFFFFF
    if xor_mask == 0:
        return diags

    fdiff_by_name = {f["field"].upper(): f for f in field_diffs}

    # 1. RCC clock source / PLL / peripheral clock gating
    if pname.startswith("RCC"):
        if rname == "CFGR":
            for clk_fld in ("SWS", "SW"):
                if clk_fld in fdiff_by_name:
                    fd = fdiff_by_name[clk_fld]
                    g_lbl = fd.get("good_enum") or fd["good_hex"]
                    b_lbl = fd.get("bad_enum") or fd["bad_hex"]
                    diags.append({
                        "category": "clock",
                        "severity": "critical",
                        "register": reg_key,
                        "field": fd["field"],
                        "summary": f"System clock source mismatch ({clk_fld}: {g_lbl} -> {b_lbl})",
                        "hint": "Check HSE crystal startup, PLL lock timeout, or SystemClock_Config() fallback to HSI.",
                    })
            for pre_fld in ("HPRE", "PPRE1", "PPRE2"):
                if pre_fld in fdiff_by_name:
                    fd = fdiff_by_name[pre_fld]
                    diags.append({
                        "category": "clock",
                        "severity": "warning",
                        "register": reg_key,
                        "field": fd["field"],
                        "summary": f"Bus clock prescaler mismatch ({pre_fld}: {fd['good_hex']} -> {fd['bad_hex']})",
                        "hint": "AHB/APB divider mismatch changes UART/SPI/TIM peripheral clocks and baud rates.",
                    })
        elif rname == "CR":
            for rdy in ("HSERDY", "PLLRDY", "PLL1RDY", "HSIRDY", "HSEON", "PLLON"):
                if rdy in fdiff_by_name:
                    fd = fdiff_by_name[rdy]
                    sev = "critical" if fd["good_value"] == 1 and fd["bad_value"] == 0 else "warning"
                    diags.append({
                        "category": "clock",
                        "severity": sev,
                        "register": reg_key,
                        "field": fd["field"],
                        "summary": f"Oscillator/PLL flag '{rdy}' changed ({fd['good_value']} -> {fd['bad_value']})",
                        "hint": "Verify external crystal load caps, HSE bypass mode, and VOS power scaling before PLL enable.",
                    })
        elif "PLL" in rname:
            diags.append({
                "category": "clock",
                "severity": "critical",
                "register": reg_key,
                "field": ", ".join(f["field"] for f in field_diffs[:6]) or "RAW",
                "summary": f"PLL configuration drift in {reg_key} ({good_val:#010x} -> {bad_val:#010x})",
                "hint": "Verify HSE_VALUE macro and PLLM/PLLN/PLLP/PLLQ dividers match board crystal.",
            })
        elif rname.endswith("ENR") or "ENR" in rname:
            disabled_clocks = [f["field"] for f in field_diffs if f["good_value"] == 1 and f["bad_value"] == 0]
            enabled_clocks = [f["field"] for f in field_diffs if f["good_value"] == 0 and f["bad_value"] == 1]
            if disabled_clocks:
                diags.append({
                    "category": "clock_gate",
                    "severity": "critical",
                    "register": reg_key,
                    "field": ", ".join(disabled_clocks),
                    "summary": f"Peripheral clock(s) DISABLED in {reg_key}: {', '.join(disabled_clocks)}",
                    "hint": "Enable __HAL_RCC_*_CLK_ENABLE() before writing peripheral registers; unclocked writes are silently dropped.",
                })
            if enabled_clocks:
                diags.append({
                    "category": "clock_gate",
                    "severity": "info",
                    "register": reg_key,
                    "field": ", ".join(enabled_clocks),
                    "summary": f"Extra peripheral clock(s) enabled in {reg_key}: {', '.join(enabled_clocks)}",
                    "hint": "Confirm whether additional peripheral clock enable is intentional.",
                })

    # 2. FLASH wait states
    if pname.startswith("FLASH") and rname == "ACR":
        if "LATENCY" in fdiff_by_name:
            fd = fdiff_by_name["LATENCY"]
            diags.append({
                "category": "clock",
                "severity": "critical" if fd["bad_value"] < fd["good_value"] else "warning",
                "register": reg_key,
                "field": fd["field"],
                "summary": f"Flash latency wait states changed ({fd['good_value']} WS -> {fd['bad_value']} WS)",
                "hint": "Insufficient FLASH_ACR.LATENCY for high HCLK causes HardFault / instruction fetch corruption.",
            })

    # 3. NVIC interrupt enable & priority
    if pname.startswith("NVIC"):
        m_iser = re.match(r"^(?:NVIC_)?ISER(\d*)$", rname)
        if m_iser:
            bank = int(m_iser.group(1) or "0")
            disabled_irqs = [bank * 32 + b for b in range(32) if ((good_val >> b) & 1) == 1 and ((bad_val >> b) & 1) == 0]
            enabled_irqs = [bank * 32 + b for b in range(32) if ((good_val >> b) & 1) == 0 and ((bad_val >> b) & 1) == 1]
            if disabled_irqs:
                diags.append({
                    "category": "nvic",
                    "severity": "critical",
                    "register": reg_key,
                    "field": ",".join(f"IRQ{i}" for i in disabled_irqs[:8]),
                    "summary": f"NVIC interrupt(s) DISABLED on faulty board: {', '.join(f'IRQ{i}' for i in disabled_irqs[:8])}",
                    "hint": "Call NVIC_EnableIRQ() / HAL_NVIC_EnableIRQ() and check peripheral MspInit linkage.",
                })
            if enabled_irqs:
                diags.append({
                    "category": "nvic",
                    "severity": "warning",
                    "register": reg_key,
                    "field": ",".join(f"IRQ{i}" for i in enabled_irqs[:8]),
                    "summary": f"Unexpected NVIC interrupt(s) enabled: {', '.join(f'IRQ{i}' for i in enabled_irqs[:8])}",
                    "hint": "Check for unhandled IRQ vectors defaulting to Default_Handler infinite loop.",
                })
        elif "IPR" in rname:
            diags.append({
                "category": "nvic",
                "severity": "warning",
                "register": reg_key,
                "field": ", ".join(f["field"] for f in field_diffs[:6]) or "IPR",
                "summary": f"NVIC interrupt priority mismatch in {reg_key} ({good_val:#010x} -> {bad_val:#010x})",
                "hint": "With FreeRTOS, verify FromISR interrupts have numeric priority >= configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY.",
            })

    # 4. GPIO MODER / AFRL / AFRH / OTYPER / PUPDR / OSPEEDR per-pin decoding
    if re.match(r"^GPIO[A-K]$", pname):
        port_letter = pname[-1]
        if rname == "MODER":
            pin_changes: list[str] = []
            for pin in range(16):
                gm = (good_val >> (pin * 2)) & 0x3
                bm = (bad_val >> (pin * 2)) & 0x3
                if gm != bm:
                    pin_changes.append(
                        f"P{port_letter}{pin}: {_GPIO_MODER_LABELS[gm]}({gm})->{_GPIO_MODER_LABELS[bm]}({bm})"
                    )
            if pin_changes:
                diags.append({
                    "category": "gpio",
                    "severity": "critical",
                    "register": reg_key,
                    "field": "MODER",
                    "summary": f"GPIO mode mismatch on {len(pin_changes)} pin(s): {'; '.join(pin_changes[:6])}",
                    "hint": "Check GPIO_InitStruct.Mode (AlternateFunction vs Input/Output) and pin mux conflicts.",
                })
        elif rname in ("AFRL", "AFRH", "AFR0", "AFR1"):
            pin_base = 8 if rname in ("AFRH", "AFR1") else 0
            af_changes: list[str] = []
            for idx in range(8):
                ga = (good_val >> (idx * 4)) & 0xF
                ba = (bad_val >> (idx * 4)) & 0xF
                if ga != ba:
                    af_changes.append(f"P{port_letter}{pin_base + idx}: AF{ga}->AF{ba}")
            if af_changes:
                diags.append({
                    "category": "gpio",
                    "severity": "critical",
                    "register": reg_key,
                    "field": rname,
                    "summary": f"GPIO Alternate Function mismatch: {'; '.join(af_changes[:6])}",
                    "hint": "Verify GPIO_AFx_* mapping against the MCU datasheet alternate-function table.",
                })
        elif rname == "OTYPER":
            ot_changes = []
            for pin in range(16):
                go = (good_val >> pin) & 1
                bo = (bad_val >> pin) & 1
                if go != bo:
                    ot_changes.append(
                        f"P{port_letter}{pin}: {'OpenDrain' if go else 'PushPull'}->{'OpenDrain' if bo else 'PushPull'}"
                    )
            if ot_changes:
                diags.append({
                    "category": "gpio",
                    "severity": "warning",
                    "register": reg_key,
                    "field": "OTYPER",
                    "summary": f"GPIO output driver type mismatch: {'; '.join(ot_changes[:6])}",
                    "hint": "I2C SDA/SCL require Open-Drain; SPI/UART TX normally require Push-Pull.",
                })
        elif rname == "PUPDR":
            pu_changes = []
            for pin in range(16):
                gp = (good_val >> (pin * 2)) & 0x3
                bp = (bad_val >> (pin * 2)) & 0x3
                if gp != bp:
                    pu_changes.append(
                        f"P{port_letter}{pin}: {_GPIO_PUPDR_LABELS[gp]}->{_GPIO_PUPDR_LABELS[bp]}"
                    )
            if pu_changes:
                diags.append({
                    "category": "gpio",
                    "severity": "warning",
                    "register": reg_key,
                    "field": "PUPDR",
                    "summary": f"GPIO pull-up/pull-down mismatch: {'; '.join(pu_changes[:6])}",
                    "hint": "Check external/internal pull-ups for floating inputs, UART RX idle-high, or I2C lines.",
                })
        elif rname == "OSPEEDR":
            sp_changes = []
            for pin in range(16):
                gs = (good_val >> (pin * 2)) & 0x3
                bs = (bad_val >> (pin * 2)) & 0x3
                if gs != bs:
                    sp_changes.append(
                        f"P{port_letter}{pin}: {_GPIO_OSPEED_LABELS[gs]}->{_GPIO_OSPEED_LABELS[bs]}"
                    )
            if sp_changes:
                diags.append({
                    "category": "gpio",
                    "severity": "info",
                    "register": reg_key,
                    "field": "OSPEEDR",
                    "summary": f"GPIO slew-rate speed mismatch: {'; '.join(sp_changes[:6])}",
                    "hint": "High-speed SPI/SDIO/RMII/FMC pins typically require High/VeryHigh output speed.",
                })

    # 5. DMA Stream/Channel configuration, remaining count (NDTR), buffer addresses, and error flags
    if pname.startswith("DMA"):
        if rname.endswith("NDTR") or rname.endswith("CNDTR"):
            diags.append({
                "category": "dma",
                "severity": "critical" if (bad_val == 0 and good_val > 0) or (good_val == 0 and bad_val > 0) else "warning",
                "register": reg_key,
                "field": "NDTR",
                "summary": f"DMA transfer remaining count mismatch in {reg_key}: {good_val} -> {bad_val}",
                "hint": "Unchanged NDTR indicates DMA trigger/request not firing; NDTR=0 without CIRC indicates one-shot stop.",
            })
        elif re.search(r"(?:^|_)S?\d*CR$|^CCR\d*$", rname):
            key_bits = [f["field"] for f in field_diffs if f["field"].upper() in {"EN", "DIR", "CIRC", "MINC", "PINC", "CHSEL", "PSIZE", "MSIZE", "TCIE", "TEIE", "PL"}]
            sev = "critical" if any(f["field"].upper() in {"EN", "DIR", "CHSEL", "MINC", "CIRC"} for f in field_diffs) else "warning"
            diags.append({
                "category": "dma",
                "severity": sev,
                "register": reg_key,
                "field": ", ".join(key_bits or [f["field"] for f in field_diffs[:6]]) or "CR",
                "summary": f"DMA control configuration diff in {reg_key} ({good_val:#010x} -> {bad_val:#010x})",
                "hint": "Verify DMA stream EN bit, channel/DMAMUX mapping, direction (DIR), circular mode (CIRC), and memory increment (MINC).",
            })
        elif re.search(r"(?:PAR|M0AR|M1AR|CPAR|CMAR)$", rname):
            diags.append({
                "category": "dma",
                "severity": "critical",
                "register": reg_key,
                "field": rname,
                "summary": f"DMA buffer/peripheral address mismatch in {reg_key}: 0x{good_val:08X} -> 0x{bad_val:08X}",
                "hint": "Confirm buffer lies in DMA-accessible SRAM (not CCMRAM/DTCM) and matches peripheral DR address.",
            })
        elif rname in ("LISR", "HISR", "ISR"):
            err_flags = [
                f["field"]
                for f in field_diffs
                if any(tok in f["field"].upper() for tok in ("TEIF", "FEIF", "DMEIF", "TE"))
                and f["bad_value"] == 1
            ]
            if err_flags:
                diags.append({
                    "category": "dma",
                    "severity": "critical",
                    "register": reg_key,
                    "field": ", ".join(err_flags),
                    "summary": f"DMA error flag(s) raised on faulty board: {', '.join(err_flags)}",
                    "hint": "Transfer/FIFO/Direct-Mode error (TEIF/FEIF/DMEIF): check SRAM bus access, alignment, and FIFO threshold.",
                })

    # 6. Common serial / timer peripheral enable or baud mismatch
    if any(pname.startswith(pfx) for pfx in ("USART", "UART", "LPUART", "SPI", "I2C", "TIM", "CAN", "FDCAN")):
        if rname == "CR1":
            for en_bit in ("UE", "SPE", "PE", "CEN", "TE", "RE"):
                if en_bit in fdiff_by_name and fdiff_by_name[en_bit]["good_value"] == 1 and fdiff_by_name[en_bit]["bad_value"] == 0:
                    diags.append({
                        "category": "peripheral",
                        "severity": "critical",
                        "register": reg_key,
                        "field": en_bit,
                        "summary": f"{periph.name} enable bit '{en_bit}' is CLEARED on faulty board (1 -> 0)",
                        "hint": f"Verify {periph.name} initialization sequence completed and no error callback disabled the peripheral.",
                    })
        elif rname in ("BRR", "PSC", "ARR", "BTR"):
            diags.append({
                "category": "peripheral",
                "severity": "warning",
                "register": reg_key,
                "field": rname,
                "summary": f"{periph.name} timing/baud register {rname} differs (0x{good_val:08X} -> 0x{bad_val:08X})",
                "hint": "Check peripheral input clock (PCLK1/PCLK2) and baud/bitrate prescaler calculation.",
            })

    return diags


def diff_svd_snapshots(
    svd_path: str | Path,
    good_snapshot: str | Path | dict[str, Any] | TargetBackend,
    bad_snapshot: str | Path | dict[str, Any] | TargetBackend,
    *,
    peripherals: list[str] | None = None,
    registers: list[str] | None = None,
    ignore_fields: list[str] | None = None,
    include_unchanged: bool = False,
    good_label: str = "good_board",
    bad_label: str = "faulty_board",
) -> dict[str, Any]:
    """Compare two MCU register snapshots against CMSIS-SVD bitfields and emit Bring-up diagnostics."""
    dev = SvdDevice(svd_path)
    good = load_register_snapshot(good_snapshot, svd=dev)
    bad = load_register_snapshot(bad_snapshot, svd=dev)

    periph_filter = {p.strip().upper() for p in (peripherals or []) if p.strip()}
    reg_filter = {r.strip().upper() for r in (registers or []) if r.strip()}
    ignore_set = {f.strip().upper() for f in (ignore_fields or []) if f.strip()}

    def _field_ignored(pname: str, rname: str, fname: str) -> bool:
        return (
            f"{pname}.{rname}.{fname}" in ignore_set
            or f"{rname}.{fname}" in ignore_set
            or fname in ignore_set
        )

    all_good_addrs = set(good["by_address"].keys())
    all_bad_addrs = set(bad["by_address"].keys())
    svd_matched_addrs: set[int] = set()

    register_diffs: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    periph_stats: dict[str, dict[str, int]] = {}

    total_compared = 0
    changed_regs = 0
    unchanged_regs = 0
    missing_in_good = 0
    missing_in_bad = 0
    total_changed_fields = 0

    for periph in sorted(dev.peripherals.values(), key=lambda p: (p.base_address, p.name)):
        pname_up = periph.name.upper()
        if periph_filter and pname_up not in periph_filter:
            continue
        for reg in sorted(periph.registers.values(), key=lambda r: (r.address_offset, r.name)):
            rname_up = reg.name.upper()
            full_key = f"{pname_up}.{rname_up}"
            if reg_filter and full_key not in reg_filter and pname_up not in reg_filter:
                continue

            addr = periph.base_address + reg.address_offset
            g_val = good["by_address"].get(addr, good["by_name"].get(full_key))
            b_val = bad["by_address"].get(addr, bad["by_name"].get(full_key))

            if g_val is None and b_val is None:
                continue

            svd_matched_addrs.add(addr)
            total_compared += 1
            pstat = periph_stats.setdefault(
                periph.name,
                {"compared": 0, "changed": 0, "missing": 0, "changed_fields": 0},
            )
            pstat["compared"] += 1

            if g_val is None or b_val is None:
                status = "missing_in_good" if g_val is None else "missing_in_bad"
                if g_val is None:
                    missing_in_good += 1
                else:
                    missing_in_bad += 1
                pstat["missing"] += 1
                register_diffs.append({
                    "peripheral": periph.name,
                    "register": reg.name,
                    "address": f"0x{addr:08X}",
                    "offset": f"0x{reg.address_offset:04X}",
                    "reset_value": f"0x{reg.reset_value:08X}" if reg.reset_value is not None else None,
                    "status": status,
                    "good_raw": g_val,
                    "good_hex": f"0x{g_val:08X}" if g_val is not None else None,
                    "bad_raw": b_val,
                    "bad_hex": f"0x{b_val:08X}" if b_val is not None else None,
                    "xor_mask": None,
                    "changed_bits": [],
                    "undocumented_changed_bits": [],
                    "field_diffs": [],
                    "description": reg.description,
                })
                continue

            xor_mask = (g_val ^ b_val) & 0xFFFFFFFF
            covered_mask = 0
            field_diffs: list[dict[str, Any]] = []
            ignored_mask = 0

            for fld in reg.fields:
                f_mask = ((1 << fld.bit_width) - 1) << fld.bit_offset
                covered_mask |= f_mask
                if _field_ignored(pname_up, rname_up, fld.name.upper()):
                    ignored_mask |= f_mask
                    continue
                gv = fld.extract(g_val)
                bv = fld.extract(b_val)
                if gv != bv:
                    f_entry: dict[str, Any] = {
                        "field": fld.name,
                        "bits": f"[{fld.msb}:{fld.lsb}]" if fld.bit_width > 1 else f"[{fld.lsb}]",
                        "offset": fld.bit_offset,
                        "width": fld.bit_width,
                        "good_value": gv,
                        "bad_value": bv,
                        "good_hex": f"0x{gv:X}",
                        "bad_hex": f"0x{bv:X}",
                        "access": fld.access,
                        "description": fld.description,
                    }
                    if gv in fld.enums:
                        f_entry["good_enum"] = fld.enums[gv]
                    if bv in fld.enums:
                        f_entry["bad_enum"] = fld.enums[bv]
                    field_diffs.append(f_entry)

            effective_xor = xor_mask & ~ignored_mask
            changed_bits = _bit_positions(effective_xor)
            undoc_bits = _bit_positions(effective_xor & ~covered_mask)

            if effective_xor == 0:
                unchanged_regs += 1
                if not include_unchanged:
                    continue
                status = "unchanged"
            else:
                changed_regs += 1
                pstat["changed"] += 1
                pstat["changed_fields"] += len(field_diffs)
                total_changed_fields += len(field_diffs)
                status = "changed"
                diagnostics.extend(_diagnose_register_diff(periph, reg, g_val, b_val, field_diffs))

            register_diffs.append({
                "peripheral": periph.name,
                "register": reg.name,
                "address": f"0x{addr:08X}",
                "offset": f"0x{reg.address_offset:04X}",
                "reset_value": f"0x{reg.reset_value:08X}" if reg.reset_value is not None else None,
                "status": status,
                "good_raw": g_val,
                "good_hex": f"0x{g_val:08X}",
                "bad_raw": b_val,
                "bad_hex": f"0x{b_val:08X}",
                "xor_mask": f"0x{effective_xor:08X}",
                "changed_bits": changed_bits,
                "undocumented_changed_bits": undoc_bits,
                "field_diffs": field_diffs,
                "description": reg.description,
            })

    # Unmapped raw addresses present in snapshots but not matched to SVD (when no peripheral filter restricts)
    unmapped_diffs: list[dict[str, Any]] = []
    if not periph_filter and not reg_filter:
        for addr in sorted((all_good_addrs | all_bad_addrs) - svd_matched_addrs):
            g_val = good["by_address"].get(addr)
            b_val = bad["by_address"].get(addr)
            if g_val == b_val:
                continue
            xor_v = ((g_val ^ b_val) & 0xFFFFFFFF) if (g_val is not None and b_val is not None) else None
            unmapped_diffs.append({
                "address": f"0x{addr:08X}",
                "good_hex": f"0x{g_val:08X}" if g_val is not None else None,
                "bad_hex": f"0x{b_val:08X}" if b_val is not None else None,
                "xor_mask": f"0x{xor_v:08X}" if xor_v is not None else None,
                "changed_bits": _bit_positions(xor_v) if xor_v is not None else [],
            })

    sev_rank = {"critical": 0, "warning": 1, "info": 2}
    diagnostics.sort(key=lambda d: (sev_rank.get(d["severity"], 9), d["register"], d["field"]))

    critical_count = sum(1 for d in diagnostics if d["severity"] == "critical")
    warning_count = sum(1 for d in diagnostics if d["severity"] == "warning")
    identical = changed_regs == 0 and missing_in_good == 0 and missing_in_bad == 0 and len(unmapped_diffs) == 0

    peripherals_summary = [
        {"peripheral": k, **v}
        for k, v in sorted(periph_stats.items(), key=lambda kv: (-kv[1]["changed"], -kv[1]["changed_fields"], kv[0]))
    ]

    return {
        "passed": identical,
        "identical": identical,
        "svd": str(dev.path),
        "device": dev.name,
        "good_label": good_label,
        "bad_label": bad_label,
        "good_source": good["source"],
        "bad_source": bad["source"],
        "summary": {
            "total_registers_compared": total_compared,
            "changed_registers": changed_regs,
            "unchanged_registers": unchanged_regs,
            "missing_in_good": missing_in_good,
            "missing_in_bad": missing_in_bad,
            "unmapped_changed_addresses": len(unmapped_diffs),
            "total_changed_fields": total_changed_fields,
            "diagnostics_count": len(diagnostics),
            "critical_diagnostics": critical_count,
            "warning_diagnostics": warning_count,
        },
        "peripherals_summary": peripherals_summary,
        "diagnostics": diagnostics,
        "register_diffs": register_diffs,
        "unmapped_diffs": unmapped_diffs,
    }


def render_svd_diff_markdown(report: dict[str, Any]) -> str:
    """Render CMSIS-SVD register snapshot diff as a clean Markdown diagnostic report."""
    verdict = "IDENTICAL" if report.get("identical") else "DIFF DETECTED"
    s = report["summary"]
    lines = [
        f"# CMSIS-SVD Register Snapshot Diff — {report['device']} ({verdict})",
        "",
        f"- **Reference (`{report['good_label']}`) vs Target (`{report['bad_label']}`)**",
        f"- Compared: **{s['total_registers_compared']}** registers | Changed: **{s['changed_registers']}** | Changed bitfields: **{s['total_changed_fields']}** | Critical hints: **{s['critical_diagnostics']}**",
        "",
    ]

    diags = report.get("diagnostics") or []
    if diags:
        lines.extend(["## Bring-up Root-Cause Diagnostics", ""])
        for d in diags:
            tag = d["severity"].upper()
            lines.append(f"- **[{tag} · {d['category']}] `{d['register']}` ({d['field']})**: {d['summary']}")
            lines.append(f"  - *Hint*: {d['hint']}")
        lines.append("")

    reg_diffs = [r for r in (report.get("register_diffs") or []) if r["status"] != "unchanged"]
    if reg_diffs:
        lines.extend([
            "## Register & Bitfield Differences",
            "",
            f"| Register | Address | {report['good_label']} | {report['bad_label']} | XOR Mask | Changed Bitfields |",
            "| --- | --- | --- | --- | --- | --- |",
        ])
        for r in reg_diffs:
            if r["field_diffs"]:
                f_txt = "; ".join(
                    f"`{f['field']}`{f['bits']}: {f.get('good_enum') or f['good_hex']} -> {f.get('bad_enum') or f['bad_hex']}"
                    for f in r["field_diffs"][:6]
                )
            elif r["status"] != "changed":
                f_txt = r["status"]
            else:
                f_txt = f"raw bits {r['changed_bits']}"
            lines.append(
                f"| `{r['peripheral']}.{r['register']}` | `{r['address']}` | "
                f"`{r['good_hex'] or 'N/A'}` | `{r['bad_hex'] or 'N/A'}` | "
                f"`{r['xor_mask'] or 'N/A'}` | {f_txt} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_peripheral_diff_svg(peripherals_summary: list[dict[str, Any]]) -> str:
    rows = [p for p in peripherals_summary if p["changed"] > 0 or p["missing"] > 0][:10]
    if not rows:
        return (
            '<svg viewBox="0 0 680 68" width="100%" height="68" xmlns="http://www.w3.org/2000/svg" '
            'role="img" aria-label="Peripheral Diff Summary">'
            '<rect width="680" height="68" rx="8" fill="#f0fdf4" stroke="#bbf7d0"/>'
            '<text x="18" y="40" fill="#166534" font-size="13" font-weight="600" '
            'font-family="system-ui,sans-serif">All compared SVD registers match cleanly (0 differences).</text></svg>'
        )

    w = 680
    row_h = 30
    pad_l, pad_r, pad_t = 120, 96, 26
    h = pad_t + len(rows) * row_h + 18
    bar_max = w - pad_l - pad_r
    max_val = max(max(r["changed_fields"], r["changed"]) for r in rows) or 1

    parts = [
        f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" xmlns="http://www.w3.org/2000/svg" '
        'role="img" aria-label="Changed Registers and Bitfields by Peripheral">',
        f'<rect width="{w}" height="{h}" rx="8" fill="#f8fafc" stroke="#e2e8f0"/>',
        '<text x="16" y="18" fill="#334155" font-size="11" font-weight="700" font-family="ui-monospace,monospace">'
        "PERIPHERAL BITFIELD DIVERGENCE HEATMAP</text>",
    ]
    for idx, r in enumerate(rows):
        y = pad_t + idx * row_h + 4
        metric = max(r["changed_fields"], r["changed"])
        bw = max(8.0, (metric / max_val) * bar_max)
        color = "#dc2626" if r["changed_fields"] >= 4 else ("#d97706" if r["changed"] >= 2 else "#2563eb")
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 15}" text-anchor="end" fill="#0f172a" font-size="11.5" '
            f'font-weight="600" font-family="ui-monospace,monospace">{_escape_no_url(r["peripheral"])}</text>'
        )
        parts.append(f'<rect x="{pad_l}" y="{y + 2}" width="{bar_max}" height="18" rx="4" fill="#e2e8f0"/>')
        parts.append(f'<rect x="{pad_l}" y="{y + 2}" width="{bw:.1f}" height="18" rx="4" fill="{color}" opacity="0.9"/>')
        parts.append(
            f'<text x="{pad_l + bar_max + 8}" y="{y + 15}" fill="#334155" font-size="10.5" '
            f'font-family="ui-monospace,monospace">{r["changed"]} reg / {r["changed_fields"]} fld</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def _render_bitstrip_svg(reg_diff: dict[str, Any]) -> str:
    """Render a compact 32-bit visual bit-level diff strip (bit 31 .. bit 0) for a single register."""
    g_raw = reg_diff.get("good_raw")
    b_raw = reg_diff.get("bad_raw")
    if g_raw is None or b_raw is None:
        return ""
    changed_set = set(reg_diff.get("changed_bits") or [])
    w, h = 640, 44
    cell_w = 18.5
    pad_x = 24
    parts = [
        f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg" '
        f'role="img" aria-label="32-bit diff strip for {_escape_no_url(reg_diff["peripheral"])}.{_escape_no_url(reg_diff["register"])}">'
    ]
    for i in range(32):
        bit = 31 - i
        x = pad_x + i * cell_w
        gb = (g_raw >> bit) & 1
        bb = (b_raw >> bit) & 1
        is_chg = bit in changed_set
        fill = "#fecaca" if is_chg else ("#e0f2fe" if gb == 1 else "#f1f5f9")
        stroke = "#dc2626" if is_chg else "#cbd5e1"
        txt_col = "#991b1b" if is_chg else "#334155"
        parts.append(
            f'<rect x="{x:.1f}" y="12" width="{cell_w - 2:.1f}" height="24" rx="2" fill="{fill}" stroke="{stroke}">'
            f"<title>Bit {bit}: good={gb}, bad={bb}</title></rect>"
        )
        if bit % 4 == 0 or bit == 31:
            parts.append(
                f'<text x="{x + (cell_w - 2) / 2:.1f}" y="9" text-anchor="middle" fill="#64748b" '
                f'font-size="8" font-family="ui-monospace,monospace">{bit}</text>'
            )
        label = f"{gb}>{bb}" if is_chg else str(gb)
        fsize = "7.2" if is_chg else "9"
        parts.append(
            f'<text x="{x + (cell_w - 2) / 2:.1f}" y="27" text-anchor="middle" fill="{txt_col}" '
            f'font-size="{fsize}" font-weight="{"700" if is_chg else "500"}" font-family="ui-monospace,monospace">{label}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def render_svd_diff_html(
    report: dict[str, Any],
    *,
    elf_diff: dict[str, Any] | None = None,
    title: str | None = None,
) -> str:
    """Render a zero-CDN single-file offline HTML+SVG CMSIS-SVD Bring-up diff report."""
    s = report["summary"]
    verdict = "IDENTICAL" if report.get("identical") else "DIVERGENCE DETECTED"
    badge_bg = "#dcfce7" if report.get("identical") else "#fee2e2"
    badge_fg = "#166534" if report.get("identical") else "#991b1b"
    page_title = title or f"CMSIS-SVD Register Snapshot Diff — {report['device']}"
    periph_svg = _render_peripheral_diff_svg(report.get("peripherals_summary") or [])

    diag_cards: list[str] = []
    for d in report.get("diagnostics") or []:
        sev = d["severity"]
        c_cls = "diag-crit" if sev == "critical" else ("diag-warn" if sev == "warning" else "diag-info")
        diag_cards.append(
            f'<div class="diag {c_cls}">'
            f'<div class="diag-hdr"><span class="pill">{_escape_no_url(sev.upper())}</span> '
            f'<span class="mono">{_escape_no_url(d["register"])} ({_escape_no_url(d["field"])})</span> '
            f'<span class="cat">{_escape_no_url(d["category"])}</span></div>'
            f'<div class="diag-sum">{_escape_no_url(d["summary"])}</div>'
            f'<div class="diag-hint">{_escape_no_url(d["hint"])}</div>'
            f"</div>"
        )
    diag_html = "".join(diag_cards) or '<p class="muted">No Bring-up diagnostic anomalies detected.</p>'

    reg_blocks: list[str] = []
    for r in report.get("register_diffs") or []:
        if r["status"] == "unchanged":
            continue
        bitstrip = _render_bitstrip_svg(r) if r["status"] == "changed" else ""
        frows = []
        for f in r.get("field_diffs") or []:
            g_disp = f"{f['good_hex']} ({f['good_enum']})" if f.get("good_enum") else f["good_hex"]
            b_disp = f"{f['bad_hex']} ({f['bad_enum']})" if f.get("bad_enum") else f["bad_hex"]
            frows.append(
                f"<tr><td class='mono'>{_escape_no_url(f['field'])}</td>"
                f"<td class='mono'>{_escape_no_url(f['bits'])}</td>"
                f"<td class='mono good'>{_escape_no_url(g_disp)}</td>"
                f"<td class='mono bad'>{_escape_no_url(b_disp)}</td>"
                f"<td>{_escape_no_url(f.get('description', ''))}</td></tr>"
            )
        if r.get("undocumented_changed_bits"):
            frows.append(
                f"<tr><td class='mono'><em>RESERVED/UNMAPPED</em></td>"
                f"<td class='mono'>{_escape_no_url(r['undocumented_changed_bits'])}</td>"
                f"<td colspan='3'>Bit(s) changed outside SVD-defined bitfields</td></tr>"
            )
        ftable = (
            f"<table><thead><tr><th>Bitfield</th><th>Bits</th><th>{_escape_no_url(report['good_label'])}</th>"
            f"<th>{_escape_no_url(report['bad_label'])}</th><th>Description</th></tr></thead>"
            f"<tbody>{''.join(frows)}</tbody></table>"
            if frows
            else f"<p class='muted'>Status: {_escape_no_url(r['status'])}</p>"
        )
        reg_blocks.append(
            f"<section class='reg-card'>"
            f"<div class='reg-hdr'><span class='mono reg-name'>{_escape_no_url(r['peripheral'])}.{_escape_no_url(r['register'])}</span>"
            f"<span class='mono addr'>{_escape_no_url(r['address'])}</span>"
            f"<span class='mono'>{_escape_no_url(r['good_hex'] or 'N/A')} &rarr; {_escape_no_url(r['bad_hex'] or 'N/A')} "
            f"(XOR {_escape_no_url(r['xor_mask'] or 'N/A')})</span></div>"
            f"<div class='bitstrip'>{bitstrip}</div>"
            f"{ftable}</section>"
        )
    regs_html = "".join(reg_blocks) or '<p class="muted">Zero differing registers.</p>'

    elf_section = ""
    if elf_diff and elf_diff.get("summary"):
        es = elf_diff["summary"]
        erows = "".join(
            f"<tr><td>{lbl}</td><td class='mono'>{es[k]['base_bytes']:,}</td>"
            f"<td class='mono'>{es[k]['head_bytes']:,}</td>"
            f"<td class='mono'>{es[k]['delta_bytes']:+,}</td></tr>"
            for k, lbl in (("flash", "Flash"), ("ram", "RAM"), ("text", ".text"), ("data", ".data"), ("bss", ".bss"))
        )
        elf_section = (
            "<section class='card'><h2>Firmware ELF Footprint Delta</h2>"
            "<table><thead><tr><th>Region</th><th>Base (B)</th><th>Head (B)</th><th>Delta (B)</th></tr></thead>"
            f"<tbody>{erows}</tbody></table></section>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{_escape_no_url(page_title)}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: "Segoe UI", system-ui, -apple-system, sans-serif; background: #f8fafc; color: #0f172a; line-height: 1.5; padding: 24px 16px 48px; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
    .hero {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
    h1 {{ font-size: 20px; font-weight: 700; }}
    h2 {{ font-size: 15px; font-weight: 700; margin-bottom: 12px; color: #1e293b; }}
    .sub {{ font-size: 13px; color: #475569; margin-top: 4px; }}
    .badge {{ padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; background: {badge_bg}; color: {badge_fg}; }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; }}
    .kpi {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; }}
    .kpi-lbl {{ font-size: 11.5px; color: #64748b; text-transform: uppercase; letter-spacing: 0.04em; }}
    .kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; font-family: ui-monospace, Consolas, monospace; }}
    .card, .reg-card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 18px; }}
    .mono {{ font-family: ui-monospace, Consolas, monospace; }}
    .muted {{ color: #64748b; font-size: 13px; }}
    .diag {{ border-left: 4px solid #3b82f6; background: #f8fafc; padding: 10px 14px; border-radius: 6px; margin-bottom: 10px; }}
    .diag-crit {{ border-left-color: #dc2626; background: #fef2f2; }}
    .diag-warn {{ border-left-color: #d97706; background: #fffbeb; }}
    .diag-hdr {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 12.5px; margin-bottom: 4px; }}
    .pill {{ background: #0f172a; color: #ffffff; font-size: 10px; font-weight: 700; padding: 2px 6px; border-radius: 4px; }}
    .cat {{ color: #475569; font-size: 11px; text-transform: uppercase; }}
    .diag-sum {{ font-weight: 600; font-size: 13.5px; }}
    .diag-hint {{ font-size: 12.5px; color: #475569; margin-top: 2px; }}
    .reg-hdr {{ display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; padding-bottom: 8px; border-bottom: 1px solid #e2e8f0; font-size: 13px; }}
    .reg-name {{ font-weight: 700; font-size: 14px; color: #0f172a; }}
    .addr {{ color: #475569; }}
    .bitstrip {{ overflow-x: auto; margin-bottom: 10px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 7px 10px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
    th {{ background: #f1f5f9; color: #334155; font-weight: 600; }}
    .good {{ color: #0f766e; font-weight: 600; }}
    .bad {{ color: #b91c1c; font-weight: 600; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="hero">
      <div>
        <h1>{_escape_no_url(page_title)}</h1>
        <div class="sub">Reference: <strong class="mono">{_escape_no_url(report['good_label'])}</strong> vs Target: <strong class="mono">{_escape_no_url(report['bad_label'])}</strong> &middot; Offline Zero-CDN Report</div>
      </div>
      <span class="badge">{verdict}</span>
    </header>
    <div class="kpis">
      <div class="kpi"><div class="kpi-lbl">Registers Compared</div><div class="kpi-val">{s['total_registers_compared']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Changed Registers</div><div class="kpi-val">{s['changed_registers']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Changed Bitfields</div><div class="kpi-val">{s['total_changed_fields']}</div></div>
      <div class="kpi"><div class="kpi-lbl">Critical Diagnostics</div><div class="kpi-val">{s['critical_diagnostics']}</div></div>
    </div>
    <section class="card">
      <h2>Peripheral Divergence Overview</h2>
      {periph_svg}
    </section>
    <section class="card">
      <h2>Bring-up Root-Cause Diagnostics</h2>
      {diag_html}
    </section>
    {elf_section}
    <section class="card">
      <h2>Bitfield-Level Register Differences</h2>
      <div style="display:flex;flex-direction:column;gap:12px;">{regs_html}</div>
    </section>
  </div>
</body>
</html>
"""
