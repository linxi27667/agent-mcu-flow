#pragma once
/* ==================== 纯业务心跳状态机（与轨 B 共享无硬件依赖核心） ==================== */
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
