"""Declarative STM32CubeMX CLI planner, executor, and .ioc hardware-spec auditor.

Core philosophy ("Human-readable GUI drawings + AI-driven deterministic CLI"):
1. Complex STM32 PLL clock trees are stored in verified golden base .ioc templates
   (templates/base-ioc/), keeping CubeMX's own solver authoritative.
2. AI reads hardware_spec.json and compiles a deterministic ST UM1718 CubeMX CLI
   script (config load -> set mode -> set pin -> GPIO labels/params -> CMake toolchain
   -> config saveas -> project generate -> exit).
3. After generation, parse_ioc + audit_ioc reads back the .ioc to verify zero pin/clock/SWD
   drift and refreshes docs/cubemx_snapshot.md for zero-hallucination coding.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from agent_mcu_flow.env_detect import detect_environment


def load_ioc_properties(ioc_path: Path) -> dict[str, str]:
    props: dict[str, str] = {}
    for raw in ioc_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.replace(r"\:", ":").replace(r"\ ", " ").strip()
        props[key.strip()] = val
    return props


def _float_or_none(val: str | None) -> float | None:
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


_SYSTEM_EXCEPTIONS = {
    "HARDFAULT_IRQN",
    "BUSFAULT_IRQN",
    "MEMORYMANAGEMENT_IRQN",
    "USAGEFAULT_IRQN",
    "NONMASKABLEINT_IRQN",
    "SVCALL_IRQN",
    "DEBUGMONITOR_IRQN",
    "PENDSV_IRQN",
    "SYSTICK_IRQN",
}


def _normalize_pin_signal(sig: str) -> str:
    up = sig.strip().upper()
    up = re.sub(r"^ADC[123X]_IN(\d+)$", r"ADC_IN\1", up)
    up = re.sub(r"^DAC\d*_OUT(\d+)$", r"DAC_OUT\1", up)
    up = up.replace("DEBUG_JTMS-SWDIO", "SYS_JTMS-SWDIO")
    up = up.replace("DEBUG_JTCK-SWCLK", "SYS_JTCK-SWCLK")
    return up


def _signals_match(spec_sig: str, ioc_sig: str) -> bool:
    exp = spec_sig.strip().upper()
    act = ioc_sig.strip().upper()
    if not exp or not act:
        return True
    if exp in act or act in exp:
        return True
    exp_n = _normalize_pin_signal(exp)
    act_n = _normalize_pin_signal(act)
    return exp_n == act_n or exp_n in act_n or act_n in exp_n


def _parse_int_or_none(val: str | None) -> int | None:
    if val is None or not str(val).strip():
        return None
    try:
        return int(str(val).strip())
    except ValueError:
        return None


def _parse_dma_requests(props: dict[str, str]) -> list[dict[str, str | int]]:
    req_indices: list[tuple[int, str]] = []
    for k, v in props.items():
        m = re.match(r"^Dma\.Request(\d+)$", k)
        if m and v:
            req_indices.append((int(m.group(1)), v.strip()))
    req_indices.sort(key=lambda item: item[0])

    requests: list[dict[str, str | int]] = []
    for idx, req_name in req_indices:
        prefix = f"Dma.{req_name}.{idx}."
        requests.append({
            "index": idx,
            "request": req_name,
            "instance": props.get(f"{prefix}Instance", ""),
            "direction": props.get(f"{prefix}Direction", ""),
            "mode": props.get(f"{prefix}Mode", ""),
            "priority": props.get(f"{prefix}Priority", ""),
            "mem_inc": props.get(f"{prefix}MemInc", ""),
            "periph_inc": props.get(f"{prefix}PeriphInc", ""),
            "fifo_mode": props.get(f"{prefix}FIFOMode", ""),
        })
    return requests


def _parse_nvic_irqs(props: dict[str, str]) -> list[dict[str, Any]]:
    irqs: list[dict[str, Any]] = []
    for k, v in sorted(props.items()):
        m = re.match(r"^NVIC\.([A-Za-z0-9_]+_IRQn)$", k)
        if not m:
            continue
        irq_name = m.group(1)
        parts = [p.strip() for p in v.split(":")]
        enabled = len(parts) >= 1 and parts[0].lower() == "true"
        preempt = _parse_int_or_none(parts[1]) if len(parts) >= 2 else None
        sub = _parse_int_or_none(parts[2]) if len(parts) >= 3 else None
        uses_rtos = (parts[9].lower() == "true") if len(parts) >= 10 else None
        irqs.append({
            "irq": irq_name,
            "enabled": enabled,
            "preempt_priority": preempt,
            "sub_priority": sub,
            "uses_freertos_api": uses_rtos,
        })
    return irqs


def _parse_freertos_info(props: dict[str, str], ips: list[str]) -> dict[str, Any]:
    enabled = ("FREERTOS" in ips) or any(k.startswith("FREERTOS.") for k in props)
    mem_alloc = props.get("FREERTOS.MEMORY_ALLOCATION", "")
    static_cfg = props.get("FREERTOS.configSUPPORT_STATIC_ALLOCATION", "")
    static_alloc = (static_cfg == "1") or (mem_alloc in {"1", "2"})
    max_sys = _parse_int_or_none(props.get("FREERTOS.configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY"))
    hal_tb = (
        props.get("NVIC.TimeBaseIP")
        or props.get("NVIC.TimeBase")
        or props.get("SYS.TimebaseSource")
        or props.get("SYS.Mode")
        or ""
    )
    return {
        "enabled": enabled,
        "memory_allocation": mem_alloc,
        "static_allocation": static_alloc,
        "total_heap_size": _parse_int_or_none(props.get("FREERTOS.configTOTAL_HEAP_SIZE")),
        "check_stack_overflow": props.get("FREERTOS.configCHECK_FOR_STACK_OVERFLOW", ""),
        "use_malloc_failed_hook": props.get("FREERTOS.configUSE_MALLOC_FAILED_HOOK", ""),
        "max_syscall_interrupt_priority": max_sys if max_sys is not None else 5,
        "hal_timebase": hal_tb,
        "timebase_irq": props.get("NVIC.TimeBase", ""),
    }


def parse_ioc(ioc_path: str | Path) -> dict[str, Any]:
    path = Path(ioc_path).resolve()
    props = load_ioc_properties(path)

    mcu_name = props.get("Mcu.CPN") or props.get("Mcu.UserName") or props.get("Mcu.Name", "")
    mcu_user = props.get("Mcu.UserName", mcu_name)
    mcu_family = props.get("Mcu.Family", "")
    mcu_package = props.get("Mcu.Package", "")
    cubemx_ver = props.get("MxCube.Version", "")
    fw_pack = props.get("ProjectManager.FirmwarePackage", "")
    toolchain = props.get("ProjectManager.TargetToolchain", "")
    project_name = props.get("ProjectManager.ProjectName", path.stem)

    ips: list[str] = []
    ip_count = int(props.get("Mcu.IPNb", "0") or 0)
    for i in range(ip_count):
        ip = props.get(f"Mcu.IP{i}")
        if ip:
            ips.append(ip)
    if not ips:
        for k, v in sorted(props.items()):
            if re.match(r"^Mcu\.IP\d+$", k) and v:
                ips.append(v)

    def _hz_to_mhz(key: str) -> float | None:
        v = _float_or_none(props.get(key))
        if v is None:
            return None
        return round(v / 1_000_000.0, 4) if v > 1000.0 else round(v, 4)

    clock = {
        "hse_mhz": _hz_to_mhz("RCC.HSE_VALUE"),
        "hsi_mhz": _hz_to_mhz("RCC.HSI_VALUE"),
        "sysclk_source": props.get("RCC.SYSCLKSource", ""),
        "pll_source": props.get("RCC.PLLSourceVirtual", props.get("RCC.PLLSource", "")),
        "sysclk_mhz": _hz_to_mhz("RCC.SYSCLKFreq_VALUE"),
        "hclk_mhz": _hz_to_mhz("RCC.HCLKFreq_Value") or _hz_to_mhz("RCC.AHBFreq_Value"),
        "apb1_mhz": _hz_to_mhz("RCC.APB1Freq_Value"),
        "apb2_mhz": _hz_to_mhz("RCC.APB2Freq_Value"),
        "pllm": props.get("RCC.PLLM", ""),
        "plln": props.get("RCC.PLLN", ""),
        "pllp": props.get("RCC.PLLP", ""),
        "pllq": props.get("RCC.PLLQ", ""),
        "flash_latency": props.get("RCC.FLatency", ""),
    }

    pins_raw: dict[str, dict[str, str]] = {}
    pin_re = re.compile(r"^(P[A-K]\d+(?:-[A-Za-z0-9_]+)?)\.(.+)$")
    for k, v in props.items():
        m = pin_re.match(k)
        if not m:
            continue
        pin_id = m.group(1).split("-", 1)[0]
        attr = m.group(2)
        entry = pins_raw.setdefault(pin_id, {"pin": pin_id})
        mapping = {
            "Signal": "signal",
            "GPIO_Label": "label",
            "Mode": "mode",
            "GPIO_PuPd": "pull",
            "GPIO_Speed": "speed",
            "PinState": "init_state",
        }
        if attr in mapping:
            entry[mapping[attr]] = v

    def _pin_sort(item: dict[str, str]) -> tuple[str, int]:
        m2 = re.match(r"^P([A-K])(\d+)$", item["pin"])
        return (m2.group(1), int(m2.group(2))) if m2 else (item["pin"], 0)

    pins = sorted([p for p in pins_raw.values() if p.get("signal") or p.get("label")], key=_pin_sort)

    swd_signals = {p.get("signal", "") for p in pins}
    has_swd = (
        ("SYS_JTMS-SWDIO" in swd_signals and "SYS_JTCK-SWCLK" in swd_signals)
        or ("DEBUG_JTMS-SWDIO" in swd_signals and "DEBUG_JTCK-SWCLK" in swd_signals)
    )
    raw_under_root = props.get("ProjectManager.UnderRoot", "").strip().lower()
    under_root: bool | None = True if raw_under_root == "true" else (False if raw_under_root == "false" else None)

    return {
        "ioc_file": str(path),
        "project_name": project_name,
        "project_under_root": under_root,
        "mcu": {
            "name": mcu_name,
            "user_name": mcu_user,
            "family": mcu_family,
            "package": mcu_package,
            "cubemx_version": cubemx_ver,
            "firmware_package": fw_pack,
            "toolchain": toolchain,
        },
        "clock": clock,
        "swd_enabled": has_swd,
        "enabled_ips": ips,
        "pins": pins,
        "dma_requests": _parse_dma_requests(props),
        "nvic_irqs": _parse_nvic_irqs(props),
        "freertos": _parse_freertos_info(props, ips),
    }


def _mcu_matches(spec_mcu: str, ioc_mcu: str) -> bool:
    s = spec_mcu.upper()
    i = ioc_mcu.upper()
    if not s or not i:
        return True
    i_pat = "^" + re.escape(i).replace("X", ".")
    s_pat = "^" + re.escape(s).replace("X", ".")
    return i.startswith(s) or s.startswith(i) or bool(re.match(i_pat, s)) or bool(re.match(s_pat, i))


def _is_timebase_irq(irq_name: str, freertos_info: dict[str, Any]) -> bool:
    up = irq_name.upper()
    tb_irq = str(freertos_info.get("timebase_irq") or "").strip().upper()
    if tb_irq and up == tb_irq:
        return True
    hal_tb = str(freertos_info.get("hal_timebase") or "").strip().upper()
    m_tim = re.search(r"\b(TIM\d+)\b", hal_tb)
    if m_tim:
        tim_prefix = m_tim.group(1)
        if up.startswith(f"{tim_prefix}_") or up == f"{tim_prefix}_IRQN":
            return True
    return False


def audit_ioc(
    parsed: dict[str, Any],
    spec: dict[str, Any] | None = None,
    *,
    require_cmake: bool = False,
    require_under_root: bool = False,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if not parsed["swd_enabled"]:
        issues.append({"level": "E", "code": "SWD001", "message": "SWD (PA13/PA14) not enabled in .ioc; flashing may lock out debugger"})
    if require_cmake and "cmake" not in parsed["mcu"]["toolchain"].lower():
        issues.append({"level": "E", "code": "TOOL001", "message": f"Toolchain is '{parsed['mcu']['toolchain']}', expected CMake"})
    if require_under_root and parsed.get("project_under_root") is not True:
        issues.append({
            "level": "E",
            "code": "IOC001",
            "message": f"ProjectManager.UnderRoot is {parsed.get('project_under_root')}; expected true to prevent nested CubeMX directories",
        })

    # DMA stream/channel collision check
    seen_dma: dict[str, str] = {}
    for dma in parsed.get("dma_requests", []):
        inst = str(dma.get("instance") or "").strip()
        req = str(dma.get("request") or "").strip()
        if not inst:
            continue
        if inst in seen_dma and seen_dma[inst] != req:
            issues.append({
                "level": "E",
                "code": "DMA001",
                "message": f"DMA stream/channel conflict on {inst}: shared by {seen_dma[inst]} and {req}",
            })
        else:
            seen_dma[inst] = req

    # FreeRTOS NVIC priority & safety hook audit
    rtos = parsed.get("freertos") or {}
    if rtos.get("enabled"):
        max_sys = int(rtos.get("max_syscall_interrupt_priority", 5))
        for irq_info in parsed.get("nvic_irqs", []):
            if not irq_info.get("enabled"):
                continue
            irq_name = str(irq_info.get("irq") or "")
            if irq_name.upper() in _SYSTEM_EXCEPTIONS or _is_timebase_irq(irq_name, rtos):
                continue
            preempt = irq_info.get("preempt_priority")
            if preempt is not None and int(preempt) < max_sys:
                issues.append({
                    "level": "E",
                    "code": "NVIC001",
                    "message": (
                        f"IRQ {irq_name} preempt priority {preempt} < FreeRTOS "
                        f"configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY ({max_sys}); ISR FreeRTOS API calls may corrupt kernel"
                    ),
                })

        stk_chk = str(rtos.get("check_stack_overflow") or "").strip()
        if stk_chk in {"", "0", "Disabled", "NONE"}:
            issues.append({
                "level": "W",
                "code": "RTOS001",
                "message": "FreeRTOS configCHECK_FOR_STACK_OVERFLOW is disabled; enable Option2 (2) for safety hook protection",
            })
        mem_alloc = str(rtos.get("memory_allocation") or "").strip()
        malloc_hook = str(rtos.get("use_malloc_failed_hook") or "").strip()
        if mem_alloc != "1" and malloc_hook in {"", "0", "Disabled", "NONE"}:
            issues.append({
                "level": "W",
                "code": "RTOS001",
                "message": "FreeRTOS dynamic heap enabled without configUSE_MALLOC_FAILED_HOOK=1",
            })
        hal_tb = str(rtos.get("hal_timebase") or "")
        if "SYSTICK" in hal_tb.upper():
            issues.append({
                "level": "W",
                "code": "RTOS002",
                "message": "HAL timebase uses SysTick alongside FreeRTOS; dedicate a hardware timer (e.g. TIM6) to avoid tick contention",
            })

    if not spec:
        return issues

    spec_mcu = str(spec.get("mcu", ""))
    if spec_mcu and not (_mcu_matches(spec_mcu, parsed["mcu"]["name"]) or _mcu_matches(spec_mcu, parsed["mcu"]["user_name"])):
        issues.append({"level": "E", "code": "MCU001", "message": f"MCU mismatch: spec={spec_mcu} vs .ioc={parsed['mcu']['name']}"})

    spec_clk = spec.get("clock", {})
    if "hse_mhz" in spec_clk and parsed["clock"]["hse_mhz"] is not None:
        if abs(float(spec_clk["hse_mhz"]) - float(parsed["clock"]["hse_mhz"])) > 0.01:
            issues.append({"level": "E", "code": "CLK001", "message": f"HSE mismatch: spec={spec_clk['hse_mhz']} MHz vs .ioc={parsed['clock']['hse_mhz']} MHz"})
    if "target_sysclk_mhz" in spec_clk and parsed["clock"]["sysclk_mhz"] is not None:
        if abs(float(spec_clk["target_sysclk_mhz"]) - float(parsed["clock"]["sysclk_mhz"])) > 0.5:
            issues.append({"level": "W", "code": "CLK002", "message": f"SYSCLK mismatch: spec={spec_clk['target_sysclk_mhz']} MHz vs .ioc={parsed['clock']['sysclk_mhz']} MHz"})

    ioc_pins = {p["pin"].upper(): p for p in parsed["pins"]}
    for sp in spec.get("pins", []):
        pin = str(sp.get("pin", "")).upper()
        if not pin:
            continue
        actual = ioc_pins.get(pin)
        if actual is None:
            issues.append({"level": "E", "code": "PIN001", "message": f"Required pin {pin} ({sp.get('label') or sp.get('signal', '')}) missing in .ioc"})
            continue
        exp_sig = str(sp.get("signal", "")).upper()
        act_sig = str(actual.get("signal", "")).upper()
        if exp_sig and act_sig and not _signals_match(exp_sig, act_sig):
            issues.append({"level": "E", "code": "PIN002", "message": f"Pin {pin} signal conflict: spec={exp_sig} vs .ioc={act_sig}"})
        exp_lbl = str(sp.get("label", ""))
        act_lbl = str(actual.get("label", ""))
        if exp_lbl and act_lbl and exp_lbl != act_lbl:
            issues.append({"level": "W", "code": "PIN003", "message": f"Pin {pin} label mismatch: spec={exp_lbl} vs .ioc={act_lbl}"})
    return issues


def render_ioc_markdown(parsed: dict[str, Any], issues: list[dict[str, str]]) -> str:
    mcu = parsed["mcu"]
    clk = parsed["clock"]
    lines = [
        f"# CubeMX Read-Only Hardware Snapshot: {parsed['project_name']}",
        "",
        "> Auto-generated by `agent-mcu ioc-audit`. Edit hardware topology in CubeMX GUI or `hardware_spec.json` + `cubemx-apply`; never hand-edit this snapshot.",
        "",
        "## 1. MCU & Toolchain",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| MCU | `{mcu['name']}` ({mcu['family']} / {mcu['package']}) |",
        f"| Toolchain | `{mcu['toolchain']}` |",
        f"| CubeMX / Pack | `{mcu['cubemx_version']}` / `{mcu['firmware_package']}` |",
        f"| SWD Debug | {'Enabled (Safe)' if parsed['swd_enabled'] else 'MISSING (Danger)'} |",
        "",
        "## 2. Clock Tree Summary",
        "",
        "| Clock | Value |",
        "|---|---|",
        f"| HSE / HSI | `{clk['hse_mhz']} MHz` / `{clk['hsi_mhz']} MHz` |",
        f"| SYSCLK Source | `{clk['sysclk_source']}` (PLL src: `{clk['pll_source']}`) |",
        f"| SYSCLK / HCLK | `{clk['sysclk_mhz']} MHz` / `{clk['hclk_mhz']} MHz` |",
        f"| APB1 / APB2 | `{clk['apb1_mhz']} MHz` / `{clk['apb2_mhz']} MHz` |",
        f"| PLL (M/N/P/Q) | `{clk['pllm']} / {clk['plln']} / {clk['pllp']} / {clk['pllq']}` |",
        "",
        "## 3. Pin Assignment",
        "",
        "| Pin | Signal | Label | Mode / Pull |",
        "|---|---|---|---|",
    ]
    for p in parsed["pins"]:
        extra = " / ".join(x for x in (p.get("mode", ""), p.get("pull", ""), p.get("init_state", "")) if x)
        lines.append(f"| `{p['pin']}` | `{p.get('signal', '')}` | `{p.get('label', '')}` | {extra} |")

    dma_reqs = parsed.get("dma_requests") or []
    if dma_reqs:
        lines += [
            "",
            "## 3b. DMA Requests",
            "",
            "| Request | Instance | Direction | Mode | Priority |",
            "|---|---|---|---|---|",
        ]
        for d in dma_reqs:
            lines.append(
                f"| `{d.get('request', '')}` | `{d.get('instance', '')}` | `{d.get('direction', '')}` | `{d.get('mode', '')}` | `{d.get('priority', '')}` |"
            )

    rtos = parsed.get("freertos") or {}
    if rtos.get("enabled"):
        lines += [
            "",
            "## 3c. FreeRTOS & NVIC",
            "",
            f"- Static Allocation: `{rtos.get('static_allocation')}` | Stack Overflow Check: `{rtos.get('check_stack_overflow')}` | Malloc Hook: `{rtos.get('use_malloc_failed_hook')}`",
            f"- Max Syscall Interrupt Priority: `{rtos.get('max_syscall_interrupt_priority')}` | HAL Timebase: `{rtos.get('hal_timebase')}`",
        ]

    lines += ["", "## 4. Audit Status", ""]
    if issues:
        for it in issues:
            lines.append(f"- **[{it['level']}][{it['code']}]** {it['message']}")
    else:
        lines.append("- 0 Error / 0 Warning (SWD, clocks, and pinmap match `hardware_spec.json`).")
    return "\n".join(lines) + "\n"


_CUBEMX_ERROR_RE = re.compile(r"(?:\bKO\b|Exception|Cannot load|Error:|ERROR:|FAIL)")


def check_cubemx_output_errors(stdout: str, stderr: str) -> list[str]:
    """Inspect STM32CubeMX CLI stdout/stderr for failure tokens even when returncode is 0."""
    combined = f"{stdout or ''}\n{stderr or ''}"
    return [line.strip() for line in combined.splitlines() if line.strip() and _CUBEMX_ERROR_RE.search(line)]


def diff_ioc(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two parse_ioc() snapshots across toolchain, clock, enabled_ips, and pins."""
    before_tc = str(before.get("mcu", {}).get("toolchain", ""))
    after_tc = str(after.get("mcu", {}).get("toolchain", ""))
    toolchain_diff = {"before": before_tc, "after": after_tc} if before_tc != after_tc else None

    before_clk = before.get("clock", {})
    after_clk = after.get("clock", {})
    clock_changes: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before_clk) | set(after_clk)):
        bv = before_clk.get(key)
        av = after_clk.get(key)
        if bv != av:
            clock_changes[key] = {"before": bv, "after": av}

    before_ips = set(before.get("enabled_ips", []))
    after_ips = set(after.get("enabled_ips", []))
    ips_diff = {
        "added": sorted(after_ips - before_ips),
        "removed": sorted(before_ips - after_ips),
    }

    before_pins = {p["pin"].upper(): p for p in before.get("pins", []) if p.get("pin")}
    after_pins = {p["pin"].upper(): p for p in after.get("pins", []) if p.get("pin")}
    added_pins = [after_pins[k] for k in sorted(set(after_pins) - set(before_pins))]
    removed_pins = [before_pins[k] for k in sorted(set(before_pins) - set(after_pins))]
    changed_pins: list[dict[str, Any]] = []
    for k in sorted(set(before_pins) & set(after_pins)):
        bp = before_pins[k]
        ap = after_pins[k]
        changes: dict[str, dict[str, Any]] = {}
        for attr in ("signal", "label", "mode", "pull", "speed", "init_state"):
            bv = bp.get(attr, "")
            av = ap.get(attr, "")
            if bv != av:
                changes[attr] = {"before": bv, "after": av}
        if changes:
            changed_pins.append({"pin": k, "changes": changes})

    has_changes = bool(
        toolchain_diff is not None
        or clock_changes
        or ips_diff["added"]
        or ips_diff["removed"]
        or added_pins
        or removed_pins
        or changed_pins
    )
    return {
        "has_changes": has_changes,
        "toolchain": toolchain_diff,
        "clock": clock_changes,
        "enabled_ips": ips_diff,
        "pins": {
            "added": added_pins,
            "removed": removed_pins,
            "changed": changed_pins,
        },
    }


def _repo_base_ioc_dirs() -> list[Path]:
    repo_root = Path(__file__).resolve().parents[2]
    return [
        repo_root / "targets" / "stm32" / "base-ioc",
        repo_root / "templates" / "base-ioc",
    ]


def _repo_base_ioc_dir() -> Path:
    dirs = _repo_base_ioc_dirs()
    for folder in dirs:
        if folder.is_dir():
            return folder
    return dirs[0]


def find_golden_base_ioc(mcu: str, hse_mhz: float, sysclk_mhz: float, search_dir: Path | None = None) -> Path | None:
    folders = [search_dir] if search_dir is not None else _repo_base_ioc_dirs()
    candidates: list[tuple[Path, str]] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        for ioc in sorted(folder.glob("*.ioc")):
            candidates.append((ioc.resolve(), ioc.stem.upper()))
    if not candidates:
        return None

    mcu_key = re.sub(r"[^A-Za-z0-9]", "", mcu).upper()
    if not mcu_key:
        return None
    chip_prefix = mcu_key[:9]
    family_prefix = mcu_key[:7] if len(mcu_key) >= 7 else ""
    hse_re = re.compile(rf"(?:^|[^A-Z0-9])HSE{int(round(hse_mhz))}(?:$|[^0-9])")
    sys_re = re.compile(rf"(?:^|[^0-9]){int(round(sysclk_mhz))}MHZ(?:$|[^A-Z0-9])")

    checks = [
        lambda up: len(mcu_key) > 9 and mcu_key in up and bool(hse_re.search(up)) and bool(sys_re.search(up)),
        lambda up: chip_prefix in up and bool(hse_re.search(up)) and bool(sys_re.search(up)),
        lambda up: chip_prefix in up and bool(hse_re.search(up)),
        lambda up: chip_prefix in up,
    ]
    if family_prefix:
        checks.extend([
            lambda up: family_prefix in up and bool(hse_re.search(up)) and bool(sys_re.search(up)),
            lambda up: family_prefix in up,
        ])

    for predicate in checks:
        for ioc_path, stem_up in candidates:
            if predicate(stem_up):
                return ioc_path
    return None


def compile_cubemx_script(
    spec: dict[str, Any],
    *,
    base_ioc: Path | None,
    out_dir: Path,
    project_name: str | None = None,
    toolchain: str = "CMake",
) -> dict[str, Any]:
    """Compile a declarative hardware_spec.json into a deterministic UM1718 CubeMX CLI script."""
    mcu = str(spec.get("mcu", "")).strip()
    if not mcu:
        raise ValueError("hardware_spec.json missing 'mcu'")
    proj = project_name or str(spec.get("project", "mcu_firmware"))
    out_resolved = out_dir.resolve()
    out_ioc = out_resolved / f"{proj}.ioc"

    # 前置防冲突检查：不允许同一个引脚重复声明，且必须保留 SWD
    seen_pins: dict[str, str] = {}
    swd_present = False
    for p in spec.get("pins", []):
        pin = str(p.get("pin", "")).upper().strip()
        sig = str(p.get("signal", "")).strip()
        if not pin or not sig:
            raise ValueError(f"Invalid pin entry in hardware_spec.json: {p}")
        if pin in seen_pins:
            raise ValueError(f"Duplicate pin conflict in hardware_spec.json: {pin} ({seen_pins[pin]} vs {sig})")
        seen_pins[pin] = sig
        if "SWDIO" in sig.upper() or "SWCLK" in sig.upper():
            swd_present = True
    if not swd_present:
        raise ValueError("Refusing to generate CubeMX script without SWD pins (PA13/PA14)")

    lines: list[str] = ["# Auto-generated by agent-mcu-flow (ST UM1718 Headless CLI Script)"]
    if base_ioc is not None:
        lines.append(f'config load "{base_ioc.resolve().as_posix()}"')
    else:
        lines.append(f"load {mcu}")
        lines.append("set mode SYS Serial_Wire")

    # 1. 外设模式（支持 peripherals 列表，如 [{"ip": "USART1", "mode": "Asynchronous", "params": {"BaudRate": 115200}}]）
    for periph in spec.get("peripherals", []):
        ip = str(periph.get("ip", "")).strip()
        mode = str(periph.get("mode", "")).strip()
        if ip and mode:
            lines.append(f"set mode {ip} {mode}")
        for k, v in periph.get("params", {}).items():
            lines.append(f"set ip parameters {ip} {k} {v}")

    # 2. 引脚映射、模式与用户标签
    for p in spec.get("pins", []):
        pin = str(p["pin"]).upper().strip()
        sig = str(p["signal"]).strip()
        # 跳过基础调试口与晶振脚重复覆写（若已由黄金底座设置）
        if base_ioc is not None and pin in {"PA13", "PA14", "PH0", "PH1"}:
            continue
        lines.append(f"set pin {pin} {sig}")
        if p.get("label"):
            lines.append(f'set gpio parameters {pin} GPIO_Label "{p["label"]}"')
        if p.get("pull"):
            lines.append(f"set gpio parameters {pin} GPIO_PuPd {p['pull']}")
        if p.get("init_state"):
            lines.append(f"set gpio parameters {pin} PinState {p['init_state']}")

    # 3. 工程工具链、保存与生成
    lines += [
        f'project name "{proj}"',
        f'project toolchain "{toolchain}"',
        f'project path "{out_resolved.as_posix()}"',
        f'config saveas "{out_ioc.as_posix()}"',
        "project generate",
        "exit",
    ]

    return {
        "project_name": proj,
        "mcu": mcu,
        "base_ioc": str(base_ioc.resolve()) if base_ioc else None,
        "output_ioc": str(out_ioc),
        "toolchain": toolchain,
        "pin_count": len(seen_pins),
        "peripheral_count": len(spec.get("peripherals", [])),
        "script": "\n".join(lines) + "\n",
    }


def apply_cubemx_spec(
    spec_path: str | Path,
    out_dir: str | Path,
    *,
    base_ioc: str | Path | None = None,
    toolchain: str = "CMake",
    execute: bool = False,
    cubemx_exe: str | None = None,
    diff: bool = False,
) -> dict[str, Any]:
    spec_p = Path(spec_path).resolve()
    spec = json.loads(spec_p.read_text(encoding="utf-8-sig"))
    out_p = Path(out_dir).resolve()
    out_p.mkdir(parents=True, exist_ok=True)

    clk = spec.get("clock", {})
    chosen_base = Path(base_ioc).resolve() if base_ioc else find_golden_base_ioc(
        str(spec.get("mcu", "")),
        float(clk.get("hse_mhz", 8.0)),
        float(clk.get("target_sysclk_mhz", 168.0)),
    )
    plan = compile_cubemx_script(spec, base_ioc=chosen_base, out_dir=out_p, toolchain=toolchain)
    script_out = out_p / "docs" / "cubemx_apply.script"
    script_out.parent.mkdir(parents=True, exist_ok=True)
    script_out.write_text(plan["script"], encoding="utf-8", newline="\n")
    plan["script_file"] = str(script_out)
    plan["executed"] = False

    out_ioc = Path(plan["output_ioc"])
    if not execute:
        if diff and out_ioc.is_file() and chosen_base is not None and chosen_base.is_file():
            plan["ioc_diff"] = diff_ioc(parse_ioc(chosen_base), parse_ioc(out_ioc))
        return plan

    exe = cubemx_exe or detect_environment(out_p)["tools"].get("stm32cubemx")
    if not exe:
        raise FileNotFoundError("STM32CubeMX executable not found; pass --cubemx-exe or run with plan-only mode")

    before_parsed: dict[str, Any] | None = None
    bak_ioc: Path | None = None
    if out_ioc.is_file():
        before_parsed = parse_ioc(out_ioc)
        bak_ioc = out_ioc.with_name(f"{out_ioc.name}.bak")
        shutil.copy2(out_ioc, bak_ioc)

    def _restore_backup() -> None:
        if bak_ioc is not None and bak_ioc.is_file():
            shutil.copy2(bak_ioc, out_ioc)
            bak_ioc.unlink(missing_ok=True)

    cube_dir = Path(exe).resolve().parent
    jre_java = cube_dir / "jre" / "bin" / "java.exe"
    try:
        with tempfile.TemporaryDirectory(prefix="amf-cubemx-") as tmp:
            tmp_script = Path(tmp) / "apply.txt"
            tmp_script.write_text(plan["script"], encoding="ascii", errors="ignore")
            cmd = [str(jre_java), "-jar", str(exe), "-q", str(tmp_script)] if jre_java.is_file() else [str(exe), "-q", str(tmp_script)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except Exception as exc:
        _restore_backup()
        raise RuntimeError(f"STM32CubeMX CLI execution error: {exc}") from exc

    output_errors = check_cubemx_output_errors(proc.stdout, proc.stderr)
    if proc.returncode != 0 or output_errors:
        _restore_backup()
        header = f"STM32CubeMX CLI failed (rc={proc.returncode}"
        if output_errors:
            header += f"; errors={'; '.join(output_errors[:5])}"
        header += ")"
        tail = (f"{proc.stdout or ''}\n{proc.stderr or ''}").strip()[-800:]
        raise RuntimeError(f"{header}:\n{tail}" if tail else header)

    if bak_ioc is not None and bak_ioc.is_file():
        bak_ioc.unlink(missing_ok=True)

    mx_tmp = out_p / "MXTmpFiles"
    if mx_tmp.is_dir():
        shutil.rmtree(mx_tmp, ignore_errors=True)

    plan["executed"] = True
    if out_ioc.is_file():
        parsed = parse_ioc(out_ioc)
        issues = audit_ioc(parsed, spec, require_cmake=("cmake" in toolchain.lower()))
        snap_md = out_p / "docs" / "cubemx_snapshot.md"
        snap_md.write_text(render_ioc_markdown(parsed, issues), encoding="utf-8", newline="\n")
        plan["post_audit"] = {"errors": sum(1 for i in issues if i["level"] == "E"), "issues": issues, "snapshot_md": str(snap_md)}
        if before_parsed is not None:
            plan["ioc_diff"] = diff_ioc(before_parsed, parsed)
        elif diff and chosen_base is not None and chosen_base.is_file():
            plan["ioc_diff"] = diff_ioc(parse_ioc(chosen_base), parsed)
    return plan
