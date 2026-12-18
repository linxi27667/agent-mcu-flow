"""Four-track MCU project scaffolder: STM32 CubeMX+CMake, STM32 Bare-Metal, ESP-IDF, and MSPM0 Bare-Metal."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from agent_mcu_flow.pin_contract import generate_board_pins_header

SUPPORTED_TRACKS = (
    "stm32-cubemx-cmake",
    "stm32-cubemx-dual",
    "stm32-baremetal-reg",
    "esp32-idf",
    "mspm0-baremetal",
)

_FSM_BASE_H = """#pragma once
/* ==================== Zero-Heap Explicit C11 FSM Trace Infrastructure ==================== */
#include <stdint.h>

#ifdef FSM_ENABLE_HOST_PRINTF
#include <stdio.h>
#ifndef FSM_TRACE_HOOK
#define FSM_TRACE_HOOK(mod, old_name, new_name, reason, now_ms) \\
    do { \\
        (void)printf("[FSM] %s %s -> %s reason=%s t=%lu\\n", \\
                     (mod), (old_name), (new_name), (reason), (unsigned long)(now_ms)); \\
    } while (0)
#endif
#else
#ifndef FSM_TRACE_HOOK
#define FSM_TRACE_HOOK(mod, old_name, new_name, reason, now_ms) \\
    do { \\
        (void)(mod); \\
        (void)(old_name); \\
        (void)(new_name); \\
        (void)(reason); \\
        (void)(now_ms); \\
    } while (0)
#endif
#endif

#ifndef FSM_STATE_NAME
#define FSM_STATE_NAME(state_val) ((void)(state_val), "STATE")
#endif

#define FSM_TRANSIT(mod, state_var, next_state, reason_str, now_ms) \\
    do { \\
        if ((state_var) != (next_state)) { \\
            const char *fsm_old_name__ = FSM_STATE_NAME(state_var); \\
            const char *fsm_new_name__ = FSM_STATE_NAME(next_state); \\
            (state_var) = (next_state); \\
            FSM_TRACE_HOOK((mod), fsm_old_name__, fsm_new_name__, (reason_str), (uint32_t)(now_ms)); \\
        } \\
    } while (0)
"""

_TEST_HEARTBEAT_C = """#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

#include "heartbeat.h"

static int s_failures = 0;

static void check(bool cond, const char *msg)
{
    if (!cond) {
        (void)fprintf(stderr, "[FAIL] %s\\n", msg);
        s_failures += 1;
    }
}

static void test_heartbeat_period_and_wrap(void)
{
    heartbeat_state_t hb;

    Heartbeat_Init(&hb, 500UL);
    check(!hb.led_on && hb.toggle_count == 0UL, "initial LED must be OFF");
    check(!Heartbeat_Step(&hb, 499UL), "must not toggle before period");
    check(Heartbeat_Step(&hb, 500UL), "must toggle at period");
    check(hb.led_on && hb.toggle_count == 1UL, "LED ON after first toggle");

    hb.last_toggle_ms = 0xFFFFFF00UL;
    check(!Heartbeat_Step(&hb, 0x000000F0UL), "must not toggle at 496ms across wrap");
    check(Heartbeat_Step(&hb, 0x000000F4UL), "must toggle at 500ms across wrap");
    check(!hb.led_on && hb.toggle_count == 2UL, "LED toggled across uint32 wrap");
}

static void test_heartbeat_null_and_default(void)
{
    heartbeat_state_t hb;

    Heartbeat_Init((heartbeat_state_t *)0, 100UL);
    check(!Heartbeat_Step((heartbeat_state_t *)0, 1000UL), "NULL state must be safe");
    Heartbeat_Init(&hb, 0UL);
    check(hb.period_ms == 500UL, "zero period falls back to 500ms");
}

int main(void)
{
    test_heartbeat_period_and_wrap();
    test_heartbeat_null_and_default();

    if (s_failures != 0) {
        (void)fprintf(stderr, "[SUMMARY] FAILED count=%d\\n", s_failures);
        return 1;
    }
    (void)printf("[SUMMARY] HEARTBEAT HOST TESTS PASSED\\n");
    return 0;
}
"""


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _build_memory_budget(track: str) -> dict[str, Any]:
    if track == "esp32-idf":
        return {
            "flash_kb": 4096,
            "ram_kb": 512,
            "max_flash_pct": 85.0,
            "max_ram_pct": 85.0,
            "max_func_stack_bytes": 512,
        }
    if track == "mspm0-baremetal":
        return {
            "flash_kb": 128,
            "ram_kb": 32,
            "max_flash_pct": 85.0,
            "max_ram_pct": 85.0,
            "max_func_stack_bytes": 512,
        }
    return {
        "flash_kb": 512,
        "ram_kb": 128,
        "max_flash_pct": 85.0,
        "max_ram_pct": 85.0,
        "max_func_stack_bytes": 512,
    }


def _build_esp_pinmap(mcu: str) -> dict[str, Any]:
    norm = re.sub(r"[^a-z0-9]", "", mcu.strip().lower())
    variant = norm if norm in {"esp32", "esp32s2", "esp32s3", "esp32c3", "esp32c6", "esp32p4"} else "esp32s3"
    if variant == "esp32":
        pins = [
            {"gpio": 16, "name": "UART2_RX", "bus": "uart", "direction": "input", "pull": "up"},
            {"gpio": 17, "name": "UART2_TX", "bus": "uart", "direction": "output"},
            {"gpio": 18, "name": "LED_RUN", "bus": "gpio", "direction": "output", "init_state": "low"},
            {"gpio": 19, "name": "ESTOP_IN", "bus": "gpio", "direction": "input", "pull": "up"},
        ]
    elif variant in {"esp32c3", "esp32c6"}:
        pins = [
            {"gpio": 1, "name": "ADC_SENSE", "bus": "adc", "direction": "input"},
            {"gpio": 3, "name": "ESTOP_IN", "bus": "gpio", "direction": "input", "pull": "up"},
            {"gpio": 6, "name": "LED_RUN", "bus": "gpio", "direction": "output", "init_state": "low"},
            {"gpio": 7, "name": "RELAY_OUT", "bus": "gpio", "direction": "output", "init_state": "low"},
        ]
    else:
        pins = [
            {"gpio": 4, "name": "ADC_SENSE", "bus": "adc", "direction": "input"},
            {"gpio": 5, "name": "ESTOP_IN", "bus": "gpio", "direction": "input", "pull": "up"},
            {"gpio": 6, "name": "RELAY_OUT", "bus": "gpio", "direction": "output", "init_state": "low"},
            {"gpio": 7, "name": "LED_RUN", "bus": "gpio", "direction": "output", "init_state": "low"},
        ]
    return {
        "variant": variant,
        "wifi_enabled": True,
        "pins": pins,
    }


def _build_hardware_spec(
    *,
    track: str,
    name: str,
    mcu: str,
    hse_mhz: float,
    sysclk_mhz: float,
    memory_budget: dict[str, Any],
) -> dict[str, Any]:
    if "stm32" in track:
        return {
            "project": name,
            "track": track,
            "mcu": mcu,
            "clock": {"hse_mhz": hse_mhz, "target_sysclk_mhz": sysclk_mhz},
            "memory_budget": memory_budget,
            "debug": {
                "interface": "SWD",
                "probe": "J-Link",
                "log_channel": "SEGGER_RTT_CH0",
            },
            "peripherals": [
                {"ip": "USART1", "mode": "Asynchronous", "params": {"BaudRate": 115200}},
            ],
            "pins": [
                {"pin": "PA13", "signal": "SYS_JTMS-SWDIO", "label": "SWDIO"},
                {"pin": "PA14", "signal": "SYS_JTCK-SWCLK", "label": "SWCLK"},
                {"pin": "PA9", "signal": "USART1_TX", "label": "DBG_TX"},
                {"pin": "PA10", "signal": "USART1_RX", "label": "DBG_RX"},
                {
                    "pin": "PG2",
                    "signal": "GPIO_Output",
                    "label": "LED_RUN",
                    "pull": "GPIO_PULLUP",
                    "init_state": "GPIO_PIN_SET",
                },
            ],
        }
    if track == "mspm0-baremetal":
        return {
            "project": name,
            "track": track,
            "mcu": mcu,
            "arch": "cortex-m0plus",
            "clock": {"sysosc_mhz": 32, "target_sysclk_mhz": sysclk_mhz},
            "memory_budget": memory_budget,
            "debug": {
                "interface": "SWD",
                "probe": "J-Link / XDS110",
                "log_channel": "UART0_115200 + SEGGER_RTT_CH0",
            },
            "peripherals": [
                {"ip": "UART0", "mode": "Asynchronous", "params": {"BaudRate": 115200}},
            ],
            "pins": [
                {"pin": "PA19", "signal": "SYSCTL_SWDIO", "label": "SWDIO"},
                {"pin": "PA20", "signal": "SYSCTL_SWCLK", "label": "SWCLK"},
                {"pin": "PA10", "signal": "UART0_TX", "label": "DBG_TX"},
                {"pin": "PA11", "signal": "UART0_RX", "label": "DBG_RX"},
                {"pin": "PA0", "signal": "GPIO_Output", "label": "LED_RUN", "init_state": "LOW"},
            ],
        }
    return {
        "project": name,
        "track": track,
        "mcu": mcu,
        "wifi_enabled": True,
        "clock": {"xtal_mhz": 40, "target_sysclk_mhz": sysclk_mhz},
        "memory_budget": memory_budget,
        "debug": {
            "interface": "USB_SERIAL_JTAG",
            "probe": "UART/USB-JTAG",
            "log_channel": "UART0_115200",
        },
        "pinmap_file": "docs/pinmap.json",
    }


def _build_mcu_flow_config(
    *,
    track: str,
    name: str,
    mcu: str,
    hse_mhz: float,
    sysclk_mhz: float,
    memory_budget: dict[str, Any],
) -> dict[str, Any]:
    max_flash_bytes = int(round(memory_budget["flash_kb"] * 1024 * (memory_budget["max_flash_pct"] / 100.0)))
    max_ram_bytes = int(round(memory_budget["ram_kb"] * 1024 * (memory_budget["max_ram_pct"] / 100.0)))

    if track == "esp32-idf":
        return {
            "project": name,
            "target": "esp32",
            "device": mcu,
            "build": {
                "system": "esp-idf",
                "dir": "build",
                "elf": f"build/{name}.elf",
            },
            "gates": {
                "arch_check": True,
                "arch_strict": True,
                "pinmap_path": "docs/pinmap.json",
                "host_test": "optional",
                "host_test_dir": "tests/host",
            },
            "hardware": {
                "flash": True,
                "port": "COM6",
                "baud": 115200,
                "capture_seconds": 15,
                "required_log_patterns": ["BOOT_OK"],
                "forbidden_log_patterns": [
                    "Guru Meditation Error",
                    "Task watchdog got triggered",
                    "Stack canary watchpoint",
                    "Brownout detector was triggered",
                ],
            },
        }

    target_name = "mspm0" if track == "mspm0-baremetal" else "stm32"
    hardware: dict[str, Any] = {
        "flash": True,
        "flasher": "jlink",
        "interface": "SWD",
        "speed": 4000,
        "rtt_channel": 0,
        "capture_seconds": 10,
        "required_log_patterns": ["BOOT_OK"],
        "forbidden_log_patterns": ["HardFault", "FAULT:", "assert failed"],
    }
    if target_name == "stm32":
        hardware["hse_mhz"] = hse_mhz
        hardware["expect_sysclk_mhz"] = sysclk_mhz

    return {
        "project": name,
        "target": target_name,
        "device": mcu,
        "build": {
            "system": "cmake",
            "preset": "Debug",
            "dir": "build/Debug",
            "elf": f"build/Debug/{name}.elf",
        },
        "gates": {
            "arch_check": True,
            "arch_strict": True,
            "host_test": "optional",
            "host_test_dir": "tests/host",
            "size_gate": {
                "elf": f"build/Debug/{name}.elf",
                "flash_kb": memory_budget["flash_kb"],
                "ram_kb": memory_budget["ram_kb"],
                "max_flash_pct": memory_budget["max_flash_pct"],
                "max_ram_pct": memory_budget["max_ram_pct"],
                "max_flash_bytes": max_flash_bytes,
                "max_ram_bytes": max_ram_bytes,
                "max_func_stack_bytes": memory_budget["max_func_stack_bytes"],
            },
        },
        "hardware": hardware,
    }


def _write_baremetal_cmake_files(root: Path, *, name: str, cpu_flags: str) -> None:
    _write(
        root / "cmake/arm-none-eabi-gcc.cmake",
        """set(CMAKE_SYSTEM_NAME Generic)
set(CMAKE_SYSTEM_PROCESSOR arm)
set(CMAKE_C_COMPILER arm-none-eabi-gcc)
set(CMAKE_ASM_COMPILER arm-none-eabi-gcc)
set(CMAKE_OBJCOPY arm-none-eabi-objcopy)
set(CMAKE_SIZE arm-none-eabi-size)
set(CMAKE_TRY_COMPILE_TARGET_TYPE STATIC_LIBRARY)
""",
    )
    _write(
        root / "CMakePresets.json",
        json.dumps(
            {
                "version": 4,
                "configurePresets": [
                    {
                        "name": "Debug",
                        "generator": "Ninja",
                        "binaryDir": "${sourceDir}/build/Debug",
                        "toolchainFile": "${sourceDir}/cmake/arm-none-eabi-gcc.cmake",
                        "cacheVariables": {
                            "CMAKE_BUILD_TYPE": "Debug",
                            "CMAKE_EXPORT_COMPILE_COMMANDS": "ON",
                        },
                    }
                ],
                "buildPresets": [{"name": "Debug", "configurePreset": "Debug"}],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        root / "CMakeLists.txt",
        f"""cmake_minimum_required(VERSION 3.22)
project({name} C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

set(MCU_FLAGS {cpu_flags})

add_executable(${{PROJECT_NAME}}.elf
    main.c
    application/heartbeat.c
    application/app_entry.c
)

target_include_directories(${{PROJECT_NAME}}.elf PRIVATE
    config
    driver
    application
    task
)

target_compile_options(${{PROJECT_NAME}}.elf PRIVATE
    ${{MCU_FLAGS}}
    -ffreestanding
    -ffunction-sections
    -fdata-sections
    -fstack-usage
    -Wall
    -Wextra
    -Werror
    -Wshadow
    -Wdouble-promotion
    $<$<CONFIG:Debug>:-Og -g3>
    $<$<CONFIG:Release>:-O2 -g2>
)

target_link_options(${{PROJECT_NAME}}.elf PRIVATE
    ${{MCU_FLAGS}}
    -Wl,--gc-sections
    -Wl,-Map=${{CMAKE_BINARY_DIR}}/${{PROJECT_NAME}}.map
)
""",
    )
    _write(
        root / "main.c",
        """#include "app_entry.h"

int main(void)
{
    if (App_Init() != 0) {
        while (1) {
        }
    }
    while (1) {
        App_Poll();
    }
}
""",
    )
    _write(root / "driver/.gitkeep", "")
    _write(root / "task/.gitkeep", "")


def scaffold_project(
    *,
    track: str,
    out_dir: str | Path,
    name: str = "mcu_firmware",
    mcu: str = "STM32F407ZET6",
    hse_mhz: float = 8.0,
    sysclk_mhz: float = 168.0,
    force: bool = False,
) -> dict[str, Any]:
    if track not in SUPPORTED_TRACKS:
        raise ValueError(f"Unsupported track: {track}")
    root = Path(out_dir).resolve()
    if root.exists() and any(root.iterdir()) and not force:
        raise FileExistsError(f"Output directory is not empty: {root}")

    memory_budget = _build_memory_budget(track)
    spec = _build_hardware_spec(
        track=track,
        name=name,
        mcu=mcu,
        hse_mhz=hse_mhz,
        sysclk_mhz=sysclk_mhz,
        memory_budget=memory_budget,
    )
    if track == "stm32-cubemx-dual":
        return _scaffold_cubemx_dual_project(
            root=root,
            name=name,
            mcu=mcu,
            hse_mhz=hse_mhz,
            sysclk_mhz=sysclk_mhz,
            spec=spec,
        )

    hil_cfg = _build_mcu_flow_config(
        track=track,
        name=name,
        mcu=mcu,
        hse_mhz=hse_mhz,
        sysclk_mhz=sysclk_mhz,
        memory_budget=memory_budget,
    )

    _write(root / "docs/hardware_spec.json", json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
    _write(root / "mcu_flow.json", json.dumps(hil_cfg, ensure_ascii=False, indent=2) + "\n")
    _write(
        root / "AGENTS.md",
        f"""# {name} AI Engineering Contract

- Target MCU / Track: `{mcu}` / `{track}`
- Hardware Single Source of Truth: `docs/hardware_spec.json`
- Declarative HIL Pipeline: `mcu_flow.json` (`agent-mcu hil-run mcu_flow.json --dry-run`)
- Layering: `config/` -> `driver/` -> `application/` -> `task/` (run `agent-mcu arch-check . --strict`)
- Naming Boundary:
  - `application/app_entry.h` exposes only the top-level `App_Init()` / `App_Poll()` bridge for `main.c`
  - Domain modules inside `application/` use domain names (e.g. `Heartbeat_Step()`, `Safety_Step()`) without forced `App_` prefixes
  - Drivers use `Drv_*`, tasks use `Xxx_Task`
- Verification Gate: `arch-check --strict` + `host-test` + `size-gate` + Hardware Bring-Up evidence required.
""",
    )
    _write(
        root / "config/board_config.h",
        f"""#pragma once
/* ==================== Board Compile-Time Facts ({mcu}) ==================== */
#include <stdint.h>

#define BOARD_HSE_HZ          ({int(round(hse_mhz * 1_000_000))}UL)
#define BOARD_SYSCLK_HZ       ({int(round(sysclk_mhz * 1_000_000))}UL)
#define BOARD_SYSTICK_HZ      (1000UL)
""",
    )
    _write(
        root / "config/app_config.h",
        """#pragma once
/* ==================== Application Thresholds ==================== */
#define APP_HEARTBEAT_PERIOD_MS   (500UL)
""",
    )
    _write(
        root / "config/task_config.h",
        """#pragma once
/* ==================== Task Budget Configuration ==================== */
#define TASK_MAIN_PERIOD_MS       (10UL)
#define TASK_MAIN_STACK_BYTES     (2048UL)
""",
    )
    _write(root / "application/fsm_base.h", _FSM_BASE_H)
    _write(
        root / "application/heartbeat.h",
        """#pragma once
/* ==================== Pure Domain Module (No App_ Prefix, No HW Includes) ==================== */
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    uint32_t last_toggle_ms;
    uint32_t period_ms;
    bool led_on;
    uint32_t toggle_count;
} heartbeat_state_t;

void Heartbeat_Init(heartbeat_state_t *state, uint32_t period_ms);
/* Returns true when LED state toggled at now_ms. */
bool Heartbeat_Step(heartbeat_state_t *state, uint32_t now_ms);
""",
    )
    _write(
        root / "application/heartbeat.c",
        """#include "heartbeat.h"

void Heartbeat_Init(heartbeat_state_t *state, uint32_t period_ms)
{
    if (state == (heartbeat_state_t *)0) {
        return;
    }
    state->last_toggle_ms = 0UL;
    state->period_ms = (period_ms > 0UL) ? period_ms : 500UL;
    state->led_on = false;
    state->toggle_count = 0UL;
}

bool Heartbeat_Step(heartbeat_state_t *state, uint32_t now_ms)
{
    if (state == (heartbeat_state_t *)0) {
        return false;
    }
    if ((uint32_t)(now_ms - state->last_toggle_ms) >= state->period_ms) {
        state->last_toggle_ms = now_ms;
        state->led_on = !state->led_on;
        state->toggle_count += 1UL;
        return true;
    }
    return false;
}
""",
    )
    _write(
        root / "application/app_entry.h",
        """#pragma once
/* ==================== Single Top-Level Facade for main.c ==================== */
int App_Init(void);
void App_Poll(void);
""",
    )
    _write(
        root / "application/app_entry.c",
        """#include "app_entry.h"
#include "app_config.h"
#include "heartbeat.h"

static heartbeat_state_t s_hb;
static uint32_t s_tick_ms = 0UL;

int App_Init(void)
{
    Heartbeat_Init(&s_hb, APP_HEARTBEAT_PERIOD_MS);
    return 0;
}

void App_Poll(void)
{
    s_tick_ms += 1UL;
    (void)Heartbeat_Step(&s_hb, s_tick_ms);
}
""",
    )
    _write(
        root / "tests/host/manifest.json",
        json.dumps(
            {
                "sources": ["application/heartbeat.c"],
                "defines": ["FSM_ENABLE_HOST_PRINTF"],
            },
            indent=2,
        )
        + "\n",
    )
    _write(root / "tests/host/test_heartbeat.c", _TEST_HEARTBEAT_C)

    if track == "stm32-cubemx-cmake":
        _write(
            root / "cmake/user_app.cmake",
            """# Include this file at the bottom of CubeMX's root CMakeLists.txt:
#   include(cmake/user_app.cmake)
file(GLOB_RECURSE USER_APP_SOURCES CONFIGURE_DEPENDS
    "${CMAKE_CURRENT_LIST_DIR}/../driver/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../application/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../task/*.c"
    "${CMAKE_CURRENT_LIST_DIR}/../third_party/SEGGER_RTT/*.c"
)
target_sources(${CMAKE_PROJECT_NAME} PRIVATE ${USER_APP_SOURCES})
target_include_directories(${CMAKE_PROJECT_NAME} PRIVATE
    "${CMAKE_CURRENT_LIST_DIR}/../config"
    "${CMAKE_CURRENT_LIST_DIR}/../driver"
    "${CMAKE_CURRENT_LIST_DIR}/../application"
    "${CMAKE_CURRENT_LIST_DIR}/../task"
    "${CMAKE_CURRENT_LIST_DIR}/../third_party/SEGGER_RTT"
)
target_compile_options(${CMAKE_PROJECT_NAME} PRIVATE
    -fstack-usage
    -Wall
    -Wextra
    -Wshadow
    -Wdouble-promotion
)
""",
        )
        _write(root / "driver/.gitkeep", "")
        _write(root / "task/.gitkeep", "")
    elif track == "stm32-baremetal-reg":
        _write_baremetal_cmake_files(
            root,
            name=name,
            cpu_flags="-mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard",
        )
    elif track == "mspm0-baremetal":
        _write_baremetal_cmake_files(
            root,
            name=name,
            cpu_flags="-mcpu=cortex-m0plus -mthumb",
        )
    else:
        _write(
            root / "docs/pinmap.json",
            json.dumps(_build_esp_pinmap(mcu), ensure_ascii=False, indent=2) + "\n",
        )
        _write(
            root / "CMakeLists.txt",
            f"""cmake_minimum_required(VERSION 3.16)
include($ENV{{IDF_PATH}}/tools/cmake/project.cmake)
project({name})
""",
        )
        _write(
            root / "sdkconfig.defaults",
            """CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ_240=y
CONFIG_ESP_MAIN_TASK_STACK_SIZE=6144
CONFIG_ESP_TASK_WDT_EN=y
CONFIG_ESP_TASK_WDT_TIMEOUT_S=5
CONFIG_FREERTOS_HZ=1000
""",
        )
        _write(
            root / "main/CMakeLists.txt",
            """idf_component_register(
    SRCS "app_main.c" "../application/app_entry.c" "../application/heartbeat.c"
    INCLUDE_DIRS "." "../config" "../driver" "../application" "../task"
)

target_compile_options(${COMPONENT_LIB} PRIVATE
    -fstack-usage
    -Wall
    -Wextra
    -Wshadow
    -Wdouble-promotion
)
""",
        )
        _write(
            root / "main/app_main.c",
            """#include "app_entry.h"
#include "esp_chip_info.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "BOOT";

void app_main(void)
{
    esp_chip_info_t info;
    esp_chip_info(&info);
    ESP_LOGI(TAG, "BOOT_OK cores=%d rev=%d reset_reason=%d",
             info.cores, info.revision, (int)esp_reset_reason());
    ESP_LOGI(TAG, "HEAP internal=%u largest=%u psram=%u",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
    if (App_Init() != 0) {
        return;
    }
    while (1) {
        App_Poll();
        vTaskDelay(pdMS_TO_TICKS(10));
    }
}
""",
        )
        _write(root / "driver/.gitkeep", "")
        _write(root / "task/.gitkeep", "")

    return {"track": track, "mcu": mcu, "name": name, "out_dir": str(root)}


def _scaffold_cubemx_dual_project(
    *,
    root: Path,
    name: str,
    mcu: str,
    hse_mhz: float,
    sysclk_mhz: float,
    spec: dict[str, Any],
) -> dict[str, Any]:
    """Scaffold a decoupled industrial dual-build (Keil5 AC6 + CMake ARM-GCC) STM32 project."""
    spec["memory_budget"] = {
        "flash_kb": 512,
        "ram_kb": 128,
        "max_flash_pct": 85.0,
        "max_ram_pct": 85.0,
        "max_func_stack_bytes": 1024,
        "dma_allowed_ranges": [["0x20000000", "0x20030000"]],
        "dma_forbidden_ranges": [["0x10000000", "0x10010000"]],
    }
    _write(root / "docs/hardware_spec.json", json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
    generate_board_pins_header(spec, out_path=root / "app/user/config/board_pins.h")

    hil_cfg = {
        "project": name,
        "target": "stm32",
        "device": mcu,
        "build": {
            "system": "cmake",
            "preset": "arm-debug",
            "dir": "app/build/arm-debug",
            "elf": f"app/build/arm-debug/{name}.elf",
        },
        "gates": {
            "repo_hygiene": {
                "expected_ioc": None,
                "check_duplicates": True,
            },
            "arch_check": True,
            "arch_strict": True,
            "arch_explicit_style": True,
            "arch_root": "app/user",
            "pin_audit": {
                "truth": "docs/hardware_spec.json",
                "firmware": "app/user/config/board_pins.h",
                "strict_missing": False,
            },
            "host_test": "optional",
            "host_test_dir": "tests/host",
            "size_gate": {
                "elf": f"app/build/arm-debug/{name}.elf",
                "build_dir": "app/build/arm-debug",
                "map": f"app/build/arm-debug/{name}.map",
                "mcu": mcu,
                "flash_kb": 512,
                "ram_kb": 128,
                "max_flash_pct": 85.0,
                "max_ram_pct": 85.0,
                "max_func_stack_bytes": 1024,
            },
        },
        "hardware": {
            "flash": True,
            "flasher": "jlink",
            "interface": "SWD",
            "speed": 4000,
            "hse_mhz": hse_mhz,
            "expect_sysclk_mhz": sysclk_mhz,
            "rtt_channel": 0,
            "capture_seconds": 10,
            "required_log_patterns": ["BOOT_OK"],
            "forbidden_log_patterns": ["HardFault", "FAULT:", "assert failed"],
        },
    }
    _write(root / "mcu_flow.json", json.dumps(hil_cfg, ensure_ascii=False, indent=2) + "\n")

    _write(
        root / "AGENTS.md",
        f"""# {name} Industrial Firmware Contract (`stm32-cubemx-dual`)

- Target MCU: `{mcu}` (`HSE={hse_mhz} MHz`, `SYSCLK={sysclk_mhz} MHz`)
- Hardware Truth: `docs/hardware_spec.json` -> `app/user/config/board_pins.h` (`agent-mcu pin-audit`)
- Layout Isolation:
  - CubeMX-owned code lives under `app/Core`, `app/Drivers`, `app/Middlewares`, `app/MDK-ARM`
  - Self-authored code lives exclusively under `app/user/{{config,driver,application,task}}`
  - Standalone host C11 unit tests live under top-level `tests/host/`
- Dual-Build Sync: edit `app/build_sources.json` and run `agent-mcu build-sync app`
- Quality Gates: `repo-hygiene` -> `arch-check app/user --strict --explicit-style` -> `pin-audit` -> `host-test` -> `size-gate`
""",
    )

    build_sources = {
        "schema_version": 1,
        "project_name": name,
        "include_dirs": [
            "user/config",
            "user/driver",
            "user/application",
            "user/task",
        ],
        "groups": [
            {"keil_group": "User/config", "files": []},
            {"keil_group": "User/driver", "files": ["user/driver/drv_ringbuf.c"]},
            {
                "keil_group": "User/application",
                "files": ["user/application/heartbeat.c", "user/application/app_entry.c"],
            },
            {"keil_group": "User/task", "files": ["user/task/tasks_create.c"]},
        ],
        "variants": [],
    }
    _write(root / "app/build_sources.json", json.dumps(build_sources, ensure_ascii=False, indent=2) + "\n")

    _write(
        root / "app/CMakeLists.txt",
        f"""cmake_minimum_required(VERSION 3.22)

project({name} C ASM)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

add_executable(${{PROJECT_NAME}})

if(EXISTS "${{CMAKE_CURRENT_SOURCE_DIR}}/cmake/cubemx_auto.cmake")
    include(cmake/cubemx_auto.cmake)
endif()

include(cmake/user_app.cmake)

set(LINKER_SCRIPT "${{CMAKE_CURRENT_SOURCE_DIR}}/cmake/STM32F407ZETx_FLASH.ld")
if(EXISTS "${{LINKER_SCRIPT}}")
    target_link_options(${{PROJECT_NAME}} PRIVATE
        -T${{LINKER_SCRIPT}}
        -Wl,-Map=${{CMAKE_CURRENT_BINARY_DIR}}/${{PROJECT_NAME}}.map,--cref
    )
    set_target_properties(${{PROJECT_NAME}} PROPERTIES SUFFIX ".elf" LINK_DEPENDS "${{LINKER_SCRIPT}}")
endif()
""",
    )
    _write(
        root / "app/CMakePresets.json",
        json.dumps(
            {
                "version": 4,
                "configurePresets": [
                    {
                        "name": "arm-debug",
                        "generator": "Ninja",
                        "binaryDir": "${sourceDir}/build/arm-debug",
                        "toolchainFile": "${sourceDir}/cmake/toolchain_arm_gcc.cmake",
                        "cacheVariables": {
                            "CMAKE_BUILD_TYPE": "Debug",
                            "CMAKE_EXPORT_COMPILE_COMMANDS": "ON",
                        },
                    }
                ],
                "buildPresets": [{"name": "arm-debug", "configurePreset": "arm-debug"}],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        root / "app/cmake/toolchain_arm_gcc.cmake",
        """set(CMAKE_SYSTEM_NAME Generic)
set(CMAKE_SYSTEM_PROCESSOR arm)
set(CMAKE_TRY_COMPILE_TARGET_TYPE STATIC_LIBRARY)

if(DEFINED ENV{ARM_GCC_BIN} AND EXISTS "$ENV{ARM_GCC_BIN}")
    set(TOOLCHAIN_PREFIX "$ENV{ARM_GCC_BIN}/arm-none-eabi-")
else()
    set(TOOLCHAIN_PREFIX "arm-none-eabi-")
endif()

set(CMAKE_C_COMPILER   "${TOOLCHAIN_PREFIX}gcc")
set(CMAKE_ASM_COMPILER "${TOOLCHAIN_PREFIX}gcc")
set(CMAKE_OBJCOPY      "${TOOLCHAIN_PREFIX}objcopy")
set(CMAKE_SIZE         "${TOOLCHAIN_PREFIX}size")

set(CPU_FLAGS "-mcpu=cortex-m4 -mthumb -mfpu=fpv4-sp-d16 -mfloat-abi=hard")
set(CMAKE_C_FLAGS_INIT "${CPU_FLAGS} -ffunction-sections -fdata-sections -fstack-usage")
set(CMAKE_EXE_LINKER_FLAGS_INIT "${CPU_FLAGS} -specs=nano.specs -specs=nosys.specs -Wl,--gc-sections")
""",
    )
    _write(
        root / "app/cmake/STM32F407ZETx_FLASH.ld",
        """ENTRY(Reset_Handler)

_estack = ORIGIN(RAM) + LENGTH(RAM);

MEMORY
{
    CCMRAM (xrw) : ORIGIN = 0x10000000, LENGTH = 64K
    RAM    (xrw) : ORIGIN = 0x20000000, LENGTH = 128K
    FLASH  (rx)  : ORIGIN = 0x08000000, LENGTH = 512K
}

SECTIONS
{
    .isr_vector : { . = ALIGN(4); KEEP(*(.isr_vector)) . = ALIGN(4); } >FLASH
    .text       : { . = ALIGN(4); *(.text*) *(.rodata*) . = ALIGN(4); } >FLASH
    _sidata = LOADADDR(.data);
    .data       : { . = ALIGN(4); _sdata = .; *(.data*) . = ALIGN(4); _edata = .; } >RAM AT> FLASH
    .bss        : { _sbss = .; *(.bss*) *(COMMON) _ebss = .; } >RAM
    .dma_buffer (NOLOAD) : {
        . = ALIGN(32);
        _sdma_buffer = .;
        *(.dma_buffer)
        *(.dma_buffer*)
        *(.RxDecripSection)
        *(.TxDecripSection)
        . = ALIGN(32);
        _edma_buffer = .;
    } >RAM
    .ccmram (NOLOAD) : {
        . = ALIGN(8);
        _sccmram = .;
        *(.ccmram)
        *(.ccmram*)
        . = ALIGN(8);
        _eccmram = .;
    } >CCMRAM
}
""",
    )
    _write(
        root / "app/cmake/user_app.cmake",
        """add_library(user_includes INTERFACE)
target_include_directories(user_includes INTERFACE
    "${CMAKE_CURRENT_SOURCE_DIR}/user/config"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/driver"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/application"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/task"
)

add_library(user_app_objs OBJECT
    "${CMAKE_CURRENT_SOURCE_DIR}/user/driver/drv_ringbuf.c"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/application/heartbeat.c"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/application/app_entry.c"
    "${CMAKE_CURRENT_SOURCE_DIR}/user/task/tasks_create.c"
)
target_link_libraries(user_app_objs PUBLIC user_includes)
target_compile_options(user_app_objs PRIVATE -fstack-usage -Wall -Wextra -Werror)
target_link_libraries(${PROJECT_NAME} PRIVATE user_app_objs)
""",
    )

    _write(
        root / "app/user/config/board_config.h",
        f"""#pragma once
#include <stdint.h>

#define BOARD_HSE_HZ          ({int(round(hse_mhz * 1_000_000))}UL)
#define BOARD_SYSCLK_HZ       ({int(round(sysclk_mhz * 1_000_000))}UL)
#define BOARD_SYSTICK_HZ      (1000UL)
""",
    )
    _write(
        root / "app/user/config/app_config.h",
        """#pragma once
#define APP_HEARTBEAT_PERIOD_MS   (500UL)
""",
    )
    _write(
        root / "app/user/config/task_config.h",
        """#pragma once
#define TASK_MAIN_PERIOD_MS       (10UL)
#define TASK_MAIN_STACK_WORDS     (512UL)
""",
    )
    _write(
        root / "app/user/config/compiler_compat.h",
        """#pragma once

#if defined(__GNUC__) || defined(__clang__)
    #define COMPILER_ALIGNED(bytes)       __attribute__((aligned(bytes)))
    #define COMPILER_UNUSED(x)            ((void)(x))
#else
    #define COMPILER_ALIGNED(bytes)
    #define COMPILER_UNUSED(x)            ((void)(x))
#endif

#if defined(HOST_UNIT_TEST) || defined(HOST_TEST)
    #define COMPILER_SECTION_DMA_SRAM
    #define COMPILER_SECTION_CCMRAM
#elif defined(__ARMCC_VERSION) && (__ARMCC_VERSION >= 6010050)
    #define COMPILER_SECTION_DMA_SRAM     __attribute__((section(".bss.dma_buffer")))
    #define COMPILER_SECTION_CCMRAM       __attribute__((section(".bss.ccmram")))
#elif defined(__GNUC__)
    #define COMPILER_SECTION_DMA_SRAM     __attribute__((section(".dma_buffer")))
    #define COMPILER_SECTION_CCMRAM       __attribute__((section(".ccmram")))
#else
    #define COMPILER_SECTION_DMA_SRAM
    #define COMPILER_SECTION_CCMRAM
#endif
""",
    )

    _write(
        root / "app/user/driver/drv_ringbuf.h",
        """#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

typedef struct {
    uint8_t *storage;
    size_t capacity;
    volatile size_t head;
    volatile size_t tail;
    volatile uint32_t dropped;
} drv_ringbuf_t;

bool DrvRingbuf_Init(drv_ringbuf_t *rb, uint8_t *storage, size_t capacity);
size_t DrvRingbuf_Write(drv_ringbuf_t *rb, const uint8_t *data, size_t len);
size_t DrvRingbuf_Read(drv_ringbuf_t *rb, uint8_t *out, size_t max_len);
size_t DrvRingbuf_Available(const drv_ringbuf_t *rb);
""",
    )
    _write(
        root / "app/user/driver/drv_ringbuf.c",
        """#include "drv_ringbuf.h"
#include <string.h>

bool DrvRingbuf_Init(drv_ringbuf_t *rb, uint8_t *storage, size_t capacity)
{
    if ((rb == NULL) || (storage == NULL) || (capacity < 2U)) {
        return false;
    }
    rb->storage = storage;
    rb->capacity = capacity;
    rb->head = 0U;
    rb->tail = 0U;
    rb->dropped = 0UL;
    return true;
}

size_t DrvRingbuf_Available(const drv_ringbuf_t *rb)
{
    size_t head;
    size_t tail;
    if ((rb == NULL) || (rb->capacity == 0U)) {
        return 0U;
    }
    head = rb->head;
    tail = rb->tail;
    if (head >= tail) {
        return head - tail;
    }
    return (rb->capacity - tail) + head;
}

size_t DrvRingbuf_Write(drv_ringbuf_t *rb, const uint8_t *data, size_t len)
{
    size_t written = 0U;
    size_t next_head;
    if ((rb == NULL) || (data == NULL) || (rb->capacity < 2U)) {
        return 0U;
    }
    while (written < len) {
        next_head = (rb->head + 1U) % rb->capacity;
        if (next_head == rb->tail) {
            rb->dropped += (uint32_t)(len - written);
            break;
        }
        rb->storage[rb->head] = data[written];
        rb->head = next_head;
        written += 1U;
    }
    return written;
}

size_t DrvRingbuf_Read(drv_ringbuf_t *rb, uint8_t *out, size_t max_len)
{
    size_t read_cnt = 0U;
    if ((rb == NULL) || (out == NULL) || (rb->capacity < 2U)) {
        return 0U;
    }
    while ((read_cnt < max_len) && (rb->tail != rb->head)) {
        out[read_cnt] = rb->storage[rb->tail];
        rb->tail = (rb->tail + 1U) % rb->capacity;
        read_cnt += 1U;
    }
    return read_cnt;
}
""",
    )

    _write(root / "app/user/application/fsm_base.h", _FSM_BASE_H)
    _write(
        root / "app/user/application/heartbeat.h",
        """#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    uint32_t last_toggle_ms;
    uint32_t period_ms;
    bool led_on;
    uint32_t toggle_count;
} heartbeat_state_t;

void Heartbeat_Init(heartbeat_state_t *state, uint32_t period_ms);
bool Heartbeat_Step(heartbeat_state_t *state, uint32_t now_ms);
""",
    )
    _write(
        root / "app/user/application/heartbeat.c",
        """#include "heartbeat.h"

void Heartbeat_Init(heartbeat_state_t *state, uint32_t period_ms)
{
    if (state == (heartbeat_state_t *)0) {
        return;
    }
    state->last_toggle_ms = 0UL;
    state->period_ms = (period_ms > 0UL) ? period_ms : 500UL;
    state->led_on = false;
    state->toggle_count = 0UL;
}

bool Heartbeat_Step(heartbeat_state_t *state, uint32_t now_ms)
{
    if (state == (heartbeat_state_t *)0) {
        return false;
    }
    if ((uint32_t)(now_ms - state->last_toggle_ms) >= state->period_ms) {
        state->last_toggle_ms = now_ms;
        state->led_on = (state->led_on == false);
        state->toggle_count += 1UL;
        return true;
    }
    return false;
}
""",
    )
    _write(
        root / "app/user/application/app_entry.h",
        """#pragma once
int App_Init(void);
void App_Poll(void);
void App_EmergencyShutdown(void);
""",
    )
    _write(
        root / "app/user/application/app_entry.c",
        """#include "app_entry.h"
#include "app_config.h"
#include "heartbeat.h"

static heartbeat_state_t s_hb;
static uint32_t s_tick_ms = 0UL;

int App_Init(void)
{
    Heartbeat_Init(&s_hb, APP_HEARTBEAT_PERIOD_MS);
    return 0;
}

void App_Poll(void)
{
    s_tick_ms += 1UL;
    (void)Heartbeat_Step(&s_hb, s_tick_ms);
}

void App_EmergencyShutdown(void)
{
    s_hb.led_on = false;
}
""",
    )
    _write(
        root / "app/user/task/tasks_create.h",
        """#pragma once
#include <stdint.h>

uint32_t Tasks_CreateAll(void);
""",
    )
    _write(
        root / "app/user/task/tasks_create.c",
        """#include "tasks_create.h"
#include "app_entry.h"

uint32_t Tasks_CreateAll(void)
{
    App_Poll();
    return 1UL;
}
""",
    )

    _write(
        root / "tests/host/manifest.json",
        json.dumps(
            {
                "include_dirs": [
                    "app/user/config",
                    "app/user/driver",
                    "app/user/application",
                ],
                "defines": ["FSM_ENABLE_HOST_PRINTF"],
                "tests": {
                    "test_heartbeat.c": ["app/user/application/heartbeat.c"],
                    "test_ringbuf.c": ["app/user/driver/drv_ringbuf.c"],
                },
            },
            indent=2,
        )
        + "\n",
    )
    _write(root / "tests/host/test_heartbeat.c", _TEST_HEARTBEAT_C)
    _write(
        root / "tests/host/test_ringbuf.c",
        """#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "drv_ringbuf.h"

static int s_failures = 0;

static void check(bool cond, const char *msg)
{
    if (cond == false) {
        (void)fprintf(stderr, "[FAIL] %s\\n", msg);
        s_failures += 1;
    }
}

int main(void)
{
    uint8_t storage[8];
    uint8_t out[8];
    drv_ringbuf_t rb;
    const uint8_t msg1[5] = {'H', 'E', 'L', 'L', 'O'};
    const uint8_t msg2[5] = {'W', 'O', 'R', 'L', 'D'};

    check(DrvRingbuf_Init(&rb, storage, sizeof(storage)), "init ringbuf");
    check(DrvRingbuf_Write(&rb, msg1, sizeof(msg1)) == 5U, "write 5 bytes");
    check(DrvRingbuf_Available(&rb) == 5U, "5 bytes available");
    check(DrvRingbuf_Read(&rb, out, 3U) == 3U, "read 3 bytes");
    check(memcmp(out, "HEL", 3U) == 0, "first 3 bytes match");

    check(DrvRingbuf_Write(&rb, msg2, sizeof(msg2)) == 5U, "wrap write 5 bytes");
    check(DrvRingbuf_Available(&rb) == 7U, "capacity-1 (7) bytes available");
    check(DrvRingbuf_Read(&rb, out, 7U) == 7U, "read wrapped 7 bytes");
    check(memcmp(out, "LOWORLD", 7U) == 0, "wrapped payload matches");

    if (s_failures != 0) {
        return 1;
    }
    (void)printf("[SUMMARY] RINGBUF HOST TESTS PASSED\\n");
    return 0;
}
""",
    )

    return {"track": "stm32-cubemx-dual", "mcu": mcu, "name": name, "out_dir": str(root)}
