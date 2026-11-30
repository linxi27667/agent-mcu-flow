"""Three-track MCU project scaffolder: STM32 CubeMX+CMake, STM32 Bare-Metal Registers, and ESP-IDF."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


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
    if track not in {"stm32-cubemx-cmake", "stm32-baremetal-reg", "esp32-idf"}:
        raise ValueError(f"Unsupported track: {track}")
    root = Path(out_dir).resolve()
    if root.exists() and any(root.iterdir()) and not force:
        raise FileExistsError(f"Output directory is not empty: {root}")

    is_stm32 = "stm32" in track
    spec = {
        "project": name,
        "track": track,
        "mcu": mcu,
        "clock": {"hse_mhz": hse_mhz, "target_sysclk_mhz": sysclk_mhz},
        "debug": {
            "interface": "SWD" if is_stm32 else "USB_SERIAL_JTAG",
            "probe": "J-Link" if is_stm32 else "UART/USB-JTAG",
            "log_channel": "SEGGER_RTT_CH0" if is_stm32 else "UART0_115200",
        },
        "peripherals": (
            [{"ip": "USART1", "mode": "Asynchronous", "params": {"BaudRate": 115200}}]
            if is_stm32
            else []
        ),
        "pins": (
            [
                {"pin": "PA13", "signal": "SYS_JTMS-SWDIO", "label": "SWDIO"},
                {"pin": "PA14", "signal": "SYS_JTCK-SWCLK", "label": "SWCLK"},
                {"pin": "PA9", "signal": "USART1_TX", "label": "DBG_TX"},
                {"pin": "PA10", "signal": "USART1_RX", "label": "DBG_RX"},
                {"pin": "PG2", "signal": "GPIO_Output", "label": "LED_RUN", "pull": "GPIO_PULLUP", "init_state": "GPIO_PIN_SET"},
            ]
            if is_stm32
            else []
        ),
    }

    _write(root / "docs/hardware_spec.json", json.dumps(spec, ensure_ascii=False, indent=2) + "\n")
    _write(
        root / "AGENTS.md",
        f"""# {name} AI Engineering Contract

- Target MCU / Track: `{mcu}` / `{track}`
- Hardware Single Source of Truth: `docs/hardware_spec.json`
- Layering: `config/` -> `driver/` -> `application/` -> `task/` (run `agent-mcu arch-check .`)
- Naming Boundary:
  - `application/app_entry.h` exposes only the top-level `App_Init()` / `App_Poll()` bridge for `main.c`
  - Domain modules inside `application/` use domain names (e.g. `Heartbeat_Step()`, `Motor_Update()`) without forced `App_` prefixes
  - Drivers use `Drv_*`, tasks use `Xxx_Task`
- Verification Gate: Build + Flash + SVD Clock/Register Readback + RTT/Serial Log evidence required.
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
target_compile_options(${CMAKE_PROJECT_NAME} PRIVATE -Wall -Wextra -Wshadow)
""",
        )
        _write(root / "driver/.gitkeep", "")
        _write(root / "task/.gitkeep", "")
    elif track == "stm32-baremetal-reg":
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
                            "cacheVariables": {"CMAKE_BUILD_TYPE": "Debug", "CMAKE_EXPORT_COMPILE_COMMANDS": "ON"},
                        }
                    ],
                    "buildPresets": [{"name": "Debug", "configurePreset": "Debug"}],
                },
                indent=2,
            )
            + "\n",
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
    else:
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

    return {"track": track, "mcu": mcu, "name": name, "out_dir": str(root)}
