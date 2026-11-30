#pragma once
/* ==================== 纯业务模块：心跳状态机（零硬件依赖，无 App_ 前缀） ==================== */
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
