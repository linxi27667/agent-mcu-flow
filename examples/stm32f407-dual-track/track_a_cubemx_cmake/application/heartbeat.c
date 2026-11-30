#include "heartbeat.h"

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
