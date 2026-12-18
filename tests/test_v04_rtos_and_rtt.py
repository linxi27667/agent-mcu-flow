"""Tests for agent-mcu-flow v0.4.0: RTOS audit, RTT raw/JSONL bridge, BSP-APP-TASK check, 23 CLI commands, and 22 MCP tools."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from agent_mcu_flow import __version__
from agent_mcu_flow.arch_check import scan_architecture
from agent_mcu_flow.cli import build_parser
from agent_mcu_flow.cli import main as cli_main
from agent_mcu_flow.mcp_server import handle_jsonrpc_message
from agent_mcu_flow.rtos_audit import audit_rtos, parse_freertos_config
from agent_mcu_flow.rtt_bridge import audit_rtt_file, audit_rtt_log


def _write_rtos_config(
    path: Path,
    *,
    heap_expr: str = "((size_t)(16 * 1024))",
    min_stack: str = "((uint16_t)128)",
    max_prio: str = "56",
    max_syscall: str = "5",
    kernel_prio: str = "(configLIBRARY_LOWEST_INTERRUPT_PRIORITY << (8 - configPRIO_BITS))",
    stack_chk: str = "2",
    malloc_hook: str = "1",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join([
            "#ifndef FREERTOS_CONFIG_H",
            "#define FREERTOS_CONFIG_H",
            "#ifdef __NVIC_PRIO_BITS",
            "  #define configPRIO_BITS __NVIC_PRIO_BITS",
            "#else",
            "  #define configPRIO_BITS 4",
            "#endif",
            "#define configLIBRARY_LOWEST_INTERRUPT_PRIORITY 15",
            f"#define configTOTAL_HEAP_SIZE {heap_expr}",
            f"#define configMINIMAL_STACK_SIZE {min_stack}",
            f"#define configMAX_PRIORITIES ({max_prio})",
            f"#define configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY {max_syscall}",
            f"#define configKERNEL_INTERRUPT_PRIORITY {kernel_prio}",
            f"#define configCHECK_FOR_STACK_OVERFLOW {stack_chk}",
            f"#define configUSE_MALLOC_FAILED_HOOK {malloc_hook}",
            "#endif",
            "",
        ]),
        encoding="utf-8",
    )
    return path


def test_rtos_config_parsing_macros_and_expressions(tmp_path: Path) -> None:
    cfg_p = _write_rtos_config(tmp_path / "Core" / "Inc" / "FreeRTOSConfig.h")
    parsed = parse_freertos_config(cfg_p)
    vals = parsed["values"]
    assert vals["configTOTAL_HEAP_SIZE"] == 16384
    assert vals["configMINIMAL_STACK_SIZE"] == 128
    assert vals["configMAX_PRIORITIES"] == 56
    assert vals["configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY"] == 5
    assert vals["configKERNEL_INTERRUPT_PRIORITY"] == 240
    assert vals["configCHECK_FOR_STACK_OVERFLOW"] == 2
    assert vals["configUSE_MALLOC_FAILED_HOOK"] == 1


def test_rtos_nvic_priority_violation_vs_safe_priority(tmp_path: Path) -> None:
    # 1. Unsafe project: priority < configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY (5) calling FromISR
    bad_proj = tmp_path / "bad_nvic"
    _write_rtos_config(bad_proj / "config" / "FreeRTOSConfig.h", max_syscall="5")
    (bad_proj / "driver").mkdir(parents=True)
    (bad_proj / "driver" / "drv_irq.c").write_text(
        "\n".join([
            "static void Drv_Dma_Helper(void) {",
            "    BaseType_t woken = 0;",
            "    xSemaphoreGiveFromISR(dma_sem, &woken);",
            "}",
            "void NVIC_Setup(void) {",
            "    HAL_NVIC_SetPriority(USART1_IRQn, 2, 0);",
            "    NVIC_SetPriority(DMA2_Stream2_IRQn, 4);",
            "    NVIC_SetPriority(CAN1_RX0_IRQn, NVIC_EncodePriority(3, 1, 0));",
            "    HAL_NVIC_SetPriority(TIM6_DAC_IRQn, 0, 0);",
            "}",
            "void USART1_IRQHandler(void) {",
            "    BaseType_t woken = 0;",
            "    xQueueSendFromISR(rx_q, &b, &woken);",
            "}",
            "void DMA2_Stream2_IRQHandler(void) {",
            "    Drv_Dma_Helper();",
            "}",
            "void CAN1_RX0_IRQHandler(void) {",
            "    vTaskNotifyGiveFromISR(can_task, 0);",
            "}",
            "void TIM6_DAC_IRQHandler(void) {",
            "    HAL_TIM_IRQHandler(&htim6);",
            "}",
        ]),
        encoding="utf-8",
    )

    rep_bad = audit_rtos(bad_proj)
    assert rep_bad["passed"] is False
    nvic_issues = [i for i in rep_bad["issues"] if i["code"] == "RTOS_NVIC_PRIORITY_VIOLATION"]
    assert len(nvic_issues) == 3
    assert all(i["level"] == "E" for i in nvic_issues)
    joined_msgs = "\n".join(i["message"] for i in nvic_issues)
    assert "USART1_IRQn" in joined_msgs
    assert "DMA2_Stream2_IRQn" in joined_msgs
    assert "CAN1_RX0_IRQn" in joined_msgs
    assert "TIM6_DAC_IRQn" not in joined_msgs

    # 2. Safe project: priorities >= 5 (equal or numerically greater than ceiling)
    good_proj = tmp_path / "good_nvic"
    _write_rtos_config(good_proj / "config" / "FreeRTOSConfig.h", max_syscall="5")
    (good_proj / "driver").mkdir(parents=True)
    (good_proj / "driver" / "drv_irq.c").write_text(
        "\n".join([
            "void NVIC_Setup(void) {",
            "    HAL_NVIC_SetPriority(USART1_IRQn, 5, 0);",
            "    NVIC_SetPriority(DMA2_Stream2_IRQn, 6);",
            "    HAL_NVIC_SetPriority(EXTI0_IRQn, configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY, 0);",
            "    HAL_NVIC_SetPriority(TIM6_DAC_IRQn, 0, 0);",
            "}",
            "void USART1_IRQHandler(void) { xQueueReceiveFromISR(q, &b, 0); }",
            "void DMA2_Stream2_IRQHandler(void) { xEventGroupSetBitsFromISR(eg, 1, 0); }",
            "void EXTI0_IRQHandler(void) { vTaskNotifyGiveFromISR(t, 0); }",
            "void TIM6_DAC_IRQHandler(void) { HAL_IncTick(); }",
        ]),
        encoding="utf-8",
    )

    rep_good = audit_rtos(good_proj)
    assert rep_good["passed"] is True, rep_good
    assert rep_good["errors"] == 0
    assert rep_good["warnings"] == 0


def test_rtos_heap_overcommit_high_and_static_exclusion(tmp_path: Path) -> None:
    proj = tmp_path / "heap_proj"
    _write_rtos_config(proj / "FreeRTOSConfig.h", heap_expr="4096", min_stack="128")
    (proj / "task").mkdir()
    tasks_c = proj / "task" / "tasks_create.c"

    # 512 words (2048 B) + configMINIMAL_STACK_SIZE*2 = 256 words (1024 B) = 3072 B (75%)
    # plus static 2048 words (8192 B) which must NOT count against dynamic heap!
    tasks_c.write_text(
        "\n".join([
            "void Tasks_Init(void) {",
            '    xTaskCreate(MotorTask, "motor", 512, NULL, 3, NULL);',
            '    xTaskCreate(LedTask, "led", configMINIMAL_STACK_SIZE * 2, NULL, 1, NULL);',
            '    xTaskCreateStatic(CanTask, "can", 2048, NULL, 4, can_stk, &can_tcb);',
            "}",
        ]),
        encoding="utf-8",
    )
    ok_rep = audit_rtos(proj)
    assert ok_rep["passed"] is True
    assert ok_rep["warnings"] == 0
    assert ok_rep["heap"]["dynamic_stack_bytes"] == 3072
    assert ok_rep["heap"]["static_stack_bytes"] == 8192
    assert ok_rep["heap"]["heap_used_pct"] == 75.0

    # Add +128 words (+512 B => 3584 B = 87.5% > 85%) -> RTOS_HEAP_HIGH warning
    tasks_c.write_text(
        "\n".join([
            "void Tasks_Init(void) {",
            '    xTaskCreate(MotorTask, "motor", 512, NULL, 3, NULL);',
            '    xTaskCreate(LedTask, "led", configMINIMAL_STACK_SIZE * 2, NULL, 1, NULL);',
            '    xTaskCreate(LogTask, "log", 128, NULL, 1, NULL);',
            "}",
        ]),
        encoding="utf-8",
    )
    high_rep = audit_rtos(proj)
    assert high_rep["passed"] is True
    assert [i["code"] for i in high_rep["issues"]] == ["RTOS_HEAP_HIGH"]
    assert high_rep["issues"][0]["level"] == "W"

    # Add +256 words (+1024 B => 4608 B > 4096 B) -> RTOS_HEAP_OVERCOMMIT error
    tasks_c.write_text(
        "\n".join([
            "void Tasks_Init(void) {",
            '    xTaskCreate(MotorTask, "motor", 512, NULL, 3, NULL);',
            '    xTaskCreate(LedTask, "led", configMINIMAL_STACK_SIZE * 2, NULL, 1, NULL);',
            '    xTaskCreate(LogTask, "log", 128, NULL, 1, NULL);',
            '    xTaskCreate(NetTask, "net", 256, NULL, 2, NULL);',
            "}",
        ]),
        encoding="utf-8",
    )
    over_rep = audit_rtos(proj)
    assert over_rep["passed"] is False
    assert [i["code"] for i in over_rep["issues"]] == ["RTOS_HEAP_OVERCOMMIT"]
    assert over_rep["issues"][0]["level"] == "E"


def test_rtos_stack_overflow_and_malloc_hook_gates(tmp_path: Path) -> None:
    proj = tmp_path / "hooks_proj"
    _write_rtos_config(proj / "FreeRTOSConfig.h", stack_chk="0", malloc_hook="0")

    non_strict = audit_rtos(proj, strict=False)
    assert non_strict["passed"] is True
    assert non_strict["errors"] == 0
    assert non_strict["warnings"] == 2
    assert {i["code"] for i in non_strict["issues"]} == {"RTOS_STACK_OVERFLOW_HOOK", "RTOS_MALLOC_FAILED_HOOK"}

    strict_rep = audit_rtos(proj, strict=True)
    assert strict_rep["passed"] is False
    assert strict_rep["errors"] == 2
    assert strict_rep["warnings"] == 0
    assert all(i["level"] == "E" for i in strict_rep["issues"])


def test_rtt_bridge_raw_text_panics_and_boot_loops() -> None:
    clean_raw = "\n".join([
        "[CH0] [BOOT] STM32F407ZET6 SYSCLK=168MHz",
        "[CH0] [I/app] System ready",
        "[CH0] [W] Supply voltage 3.12V near low threshold",
        "[CH1] [D] adc_raw=2048",
    ])
    clean_rep = audit_rtt_log(clean_raw)
    assert clean_rep["passed"] is True
    assert clean_rep["format"] == "raw"
    assert clean_rep["boot_count"] == 1
    assert clean_rep["error_count"] == 0
    assert clean_rep["warning_count"] == 1
    assert clean_rep["level_histogram"] == {"E": 0, "W": 1, "I": 1, "D": 1}
    assert clean_rep["channel_stats"]["0"]["lines"] == 3
    assert clean_rep["channel_stats"]["1"]["lines"] == 1
    assert clean_rep["panics"] == []

    panic_raw = "\n".join([
        "[CH0] [E] HardFault at 0x08001234",
        "[CH0] BusFault CFSR=0x00008200",
        "[CH0] MemManage violation",
        "[CH0] UsageFault DIVBYZERO",
        "[CH0] assert_failed: file drv_can.c line 42",
        "Guru Meditation Error: Core 1 panic'ed (LoadProhibited).",
        "Backtrace: 0x42001231:0x3fc91200 0x420010fd:0x3fc91220",
    ])
    panic_rep = audit_rtt_log(panic_raw)
    assert panic_rep["passed"] is False
    kinds = {p["kind"] for p in panic_rep["panics"]}
    assert {
        "HardFault",
        "BusFault",
        "MemManage",
        "UsageFault",
        "assert_failed",
        "Guru Meditation",
        "Backtrace",
    } <= kinds
    assert panic_rep["error_count"] == 7
    assert len(panic_rep["recommended_actions"]) >= 3

    wdt_loop_raw = "\n".join([
        "[BOOT] STM32F407 Reset cause: IWDG",
        "[I] Running motor loop",
        "[BOOT] STM32F407 Reset cause: WWDG",
    ])
    wdt_rep = audit_rtt_log(wdt_loop_raw)
    assert wdt_rep["passed"] is False
    assert wdt_rep["boot_count"] == 2
    assert wdt_rep["boot_loop"] is True
    assert len(wdt_rep["watchdog_resets"]) == 2
    assert any("Watchdog" in a for a in wdt_rep["recommended_actions"])


def test_rtt_bridge_pyqt_rtt_viewer_jsonl(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "rtt_decoded.jsonl"
    jsonl_records = [
        {"ts_ms": 10, "channel": 0, "level": "I", "message": "[BOOT] Node booted"},
        {"ts_ms": 25, "channel": 1, "level": "D", "message": "telemetry frame #1"},
        {"ts_ms": 40, "channel": 0, "level": "W", "message": "CAN bus warning passive"},
        {"ts_ms": 55, "channel": 0, "level": "E", "message": "IWDG timeout imminent"},
        {"ts_ms": 60, "channel": 0, "level": "E", "message": "HardFault_Handler triggered"},
        {"ts_ms": 100, "channel": 0, "level": "I", "message": "[BOOT] Node booted"},
    ]
    jsonl_path.write_text("\n".join(json.dumps(r) for r in jsonl_records) + "\n", encoding="utf-8")

    rep = audit_rtt_file(jsonl_path)
    assert rep["format"] == "jsonl"
    assert rep["passed"] is False
    assert rep["boot_count"] == 2
    assert rep["boot_loop"] is True
    assert rep["error_count"] == 2
    assert rep["warning_count"] == 1
    assert rep["level_histogram"] == {"E": 2, "W": 1, "I": 2, "D": 1}
    assert rep["channel_stats"]["0"]["lines"] == 5
    assert rep["channel_stats"]["1"]["lines"] == 1
    assert rep["panics"][0]["kind"] == "HardFault"
    assert len(rep["recommended_actions"]) >= 2

    clean_jsonl = tmp_path / "rtt_clean.jsonl"
    clean_jsonl.write_text(
        "\n".join([
            json.dumps({"ts_ms": 1, "channel": 0, "level": "I", "message": "[BOOT] OK"}),
            json.dumps({"ts_ms": 5, "channel": 0, "level": "D", "message": "loop=1"}),
        ]) + "\n",
        encoding="utf-8",
    )
    clean_rep = audit_rtt_file(clean_jsonl)
    assert clean_rep["passed"] is True
    assert clean_rep["format"] == "jsonl"


def test_arch_check_bsp_layer_check(tmp_path: Path) -> None:
    clean_proj = tmp_path / "bsp_clean"
    (clean_proj / "bsp").mkdir(parents=True)
    (clean_proj / "application").mkdir()
    (clean_proj / "task").mkdir()
    (clean_proj / "bsp" / "bsp_led.h").write_text("#pragma once\nvoid Bsp_Led_Set(int on);\n", encoding="utf-8")
    (clean_proj / "bsp" / "bsp_led.c").write_text(
        '#include "bsp_led.h"\n#include "board_hal_if.h"\nvoid Bsp_Led_Set(int on) { (void)on; }\n',
        encoding="utf-8",
    )
    (clean_proj / "application" / "app_main.c").write_text('#include "bsp_led.h"\nvoid App_Step(void) { Bsp_Led_Set(1); }\n', encoding="utf-8")
    (clean_proj / "task" / "task_main.c").write_text("void Task_Step(void) {}\n", encoding="utf-8")

    clean_rep = scan_architecture(clean_proj, bsp_layer_check=True)
    assert clean_rep["errors"] == 0, clean_rep
    assert clean_rep["warnings"] == 0, clean_rep

    bad_proj = tmp_path / "bsp_bad"
    (bad_proj / "bsp").mkdir(parents=True)
    (bad_proj / "application").mkdir()
    (bad_proj / "application" / "app_logic.h").write_text("#pragma once\n", encoding="utf-8")
    (bad_proj / "bsp" / "bsp_stm32.c").write_text('#include "stm32f4xx_hal.h"\n', encoding="utf-8")
    (bad_proj / "bsp" / "bsp_ti.h").write_text('#include "ti_msp_dl_config.h"\n', encoding="utf-8")
    (bad_proj / "bsp" / "bsp_esp.c").write_text('#include "driver/gpio.h"\n', encoding="utf-8")
    (bad_proj / "bsp" / "bsp_ch32.c").write_text('#include "ch32v30x.h"\n#include "app_logic.h"\n', encoding="utf-8")

    default_rep = scan_architecture(bad_proj, bsp_layer_check=False)
    assert not any(i["code"] == "BSP001" for i in default_rep["issues"])

    strict_bsp = scan_architecture(bad_proj, bsp_layer_check=True)
    bsp_errs = [i for i in strict_bsp["issues"] if i["code"] == "BSP001"]
    dep_errs = [i for i in strict_bsp["issues"] if i["code"] == "DEP001"]
    assert len(bsp_errs) == 4
    assert all(i["level"] == "E" for i in bsp_errs)
    assert len(dep_errs) == 1


def test_v04_cli_23_subcommands_and_22_mcp_tools(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert __version__ == "0.4.0"

    parser = build_parser()
    sub_actions = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    assert len(sub_actions) == 1
    subcommands = set(sub_actions[0].choices.keys())
    assert len(subcommands) == 23
    assert {"rtos-audit", "rtt-audit"} <= subcommands

    with pytest.raises(SystemExit) as exc_ver:
        cli_main(["--version"])
    assert exc_ver.value.code == 0
    assert "0.4.0" in capsys.readouterr().out

    # Prepare RTOS project for CLI + MCP
    rtos_dir = tmp_path / "rtos_cli"
    _write_rtos_config(rtos_dir / "FreeRTOSConfig.h", stack_chk="0", malloc_hook="1", max_syscall="5")
    (rtos_dir / "main.c").write_text(
        "\n".join([
            "void Sys_Init(void) {",
            "    HAL_NVIC_SetPriority(USART1_IRQn, 6, 0);",
            '    xTaskCreate(Worker, "w", 256, NULL, 2, NULL);',
            "}",
            "void USART1_IRQHandler(void) { xQueueSendFromISR(q, &c, 0); }",
        ]),
        encoding="utf-8",
    )

    assert cli_main(["rtos-audit", str(rtos_dir), "--json"]) == 0
    rtos_out = json.loads(capsys.readouterr().out)
    assert rtos_out["passed"] is True
    assert rtos_out["warnings"] == 1

    assert cli_main(["rtos-audit", str(rtos_dir), "--strict", "--json"]) == 2
    rtos_strict = json.loads(capsys.readouterr().out)
    assert rtos_strict["passed"] is False
    assert rtos_strict["errors"] == 1

    # Prepare RTT JSONL for CLI
    rtt_file = tmp_path / "rtt.jsonl"
    rtt_file.write_text(
        json.dumps({"channel": 0, "level": "E", "message": "BusFault in SPI ISR"}) + "\n",
        encoding="utf-8",
    )
    assert cli_main(["rtt-audit", str(rtt_file), "--json"]) == 2
    rtt_out = json.loads(capsys.readouterr().out)
    assert rtt_out["passed"] is False
    assert rtt_out["panics"][0]["kind"] == "BusFault"

    # Prepare BSP violation for CLI arch-check --bsp-layer-check
    bsp_dir = tmp_path / "bsp_cli"
    (bsp_dir / "bsp").mkdir(parents=True)
    (bsp_dir / "bsp" / "bsp_spi.c").write_text('#include "stm32f4xx_hal.h"\n', encoding="utf-8")
    assert cli_main(["arch-check", str(bsp_dir), "--bsp-layer-check", "--json"]) == 1
    arch_out = json.loads(capsys.readouterr().out)
    assert any(i["code"] == "BSP001" for i in arch_out["issues"])

    # MCP: 22 tools & live calls
    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 100, "method": "tools/list"})
    assert listed is not None
    tool_names = {t["name"] for t in listed["result"]["tools"]}
    assert len(tool_names) == 22
    assert {"mcu_rtos_audit", "mcu_rtt_audit"} <= tool_names

    mcp_rtos = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 101,
        "method": "tools/call",
        "params": {"name": "mcu_rtos_audit", "arguments": {"root": str(rtos_dir), "strict": True}},
    })
    assert mcp_rtos is not None and mcp_rtos["result"]["isError"] is False
    assert json.loads(mcp_rtos["result"]["content"][0]["text"])["passed"] is False

    mcp_rtt = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 102,
        "method": "tools/call",
        "params": {"name": "mcu_rtt_audit", "arguments": {"log_path": str(rtt_file)}},
    })
    assert mcp_rtt is not None and mcp_rtt["result"]["isError"] is False
    assert json.loads(mcp_rtt["result"]["content"][0]["text"])["panics"][0]["kind"] == "BusFault"

    mcp_arch = handle_jsonrpc_message({
        "jsonrpc": "2.0",
        "id": 103,
        "method": "tools/call",
        "params": {"name": "mcu_arch_check", "arguments": {"root": str(bsp_dir), "bsp_layer_check": True}},
    })
    assert mcp_arch is not None and mcp_arch["result"]["isError"] is False
    assert any(i["code"] == "BSP001" for i in json.loads(mcp_arch["result"]["content"][0]["text"])["issues"])
