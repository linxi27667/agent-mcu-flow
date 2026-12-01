#include "safety_fsm.h"
#include "fsm_base.h"

#undef FSM_STATE_NAME
#define FSM_STATE_NAME(st) Safety_State_Name(st)

const char *Safety_State_Name(safety_state_t state)
{
    switch (state) {
        case SAFETY_IDLE:
            return "SAFETY_IDLE";
        case SAFETY_PRECHECK:
            return "SAFETY_PRECHECK";
        case SAFETY_ACTIVE:
            return "SAFETY_ACTIVE";
        case SAFETY_FAULT_LATCHED:
            return "SAFETY_FAULT_LATCHED";
        default:
            return "SAFETY_UNKNOWN";
    }
}

static uint32_t collect_fault_flags(const safety_inputs_t *inputs)
{
    uint32_t flags = (uint32_t)SAFETY_FAULT_NONE;
    if (inputs == (const safety_inputs_t *)0) {
        return (uint32_t)SAFETY_FAULT_SENSOR_TIMEOUT;
    }
    if (inputs->estop_active) {
        flags |= (uint32_t)SAFETY_FAULT_ESTOP;
    }
    if (inputs->overcurrent) {
        flags |= (uint32_t)SAFETY_FAULT_OVERCURRENT;
    }
    if (inputs->sensor_timeout) {
        flags |= (uint32_t)SAFETY_FAULT_SENSOR_TIMEOUT;
    }
    return flags;
}

static const char *fault_reason_str(uint32_t flags)
{
    if ((flags & (uint32_t)SAFETY_FAULT_ESTOP) != 0UL) {
        return "estop";
    }
    if ((flags & (uint32_t)SAFETY_FAULT_OVERCURRENT) != 0UL) {
        return "overcurrent";
    }
    if ((flags & (uint32_t)SAFETY_FAULT_SENSOR_TIMEOUT) != 0UL) {
        return "sensor_timeout";
    }
    return "fault";
}

static void transition_to(safety_fsm_t *ctx, safety_state_t next_state, const char *reason, uint32_t now_ms)
{
    if (ctx->state != next_state) {
        FSM_TRANSIT("SAFETY", ctx->state, next_state, reason, now_ms);
        ctx->state_enter_ms = now_ms;
        ctx->transition_count += 1UL;
    }
}

void Safety_Init(safety_fsm_t *ctx, uint32_t precheck_duration_ms)
{
    if (ctx == (safety_fsm_t *)0) {
        return;
    }
    ctx->state = SAFETY_IDLE;
    ctx->state_enter_ms = 0UL;
    ctx->precheck_duration_ms = precheck_duration_ms;
    ctx->fault_flags = (uint32_t)SAFETY_FAULT_NONE;
    ctx->transition_count = 0UL;
    ctx->output_enabled = false;
    ctx->fault_latched = false;
    ctx->inputs_safe = false;
}

safety_state_t Safety_Step(safety_fsm_t *ctx, const safety_inputs_t *inputs, uint32_t now_ms)
{
    uint32_t active_faults;
    if (ctx == (safety_fsm_t *)0) {
        return SAFETY_FAULT_LATCHED;
    }

    active_faults = collect_fault_flags(inputs);
    ctx->inputs_safe = (active_faults == 0UL);
    if (active_faults != 0UL) {
        ctx->fault_flags |= active_faults;
        ctx->fault_latched = true;
        ctx->output_enabled = false;
        transition_to(ctx, SAFETY_FAULT_LATCHED, fault_reason_str(active_faults), now_ms);
        return ctx->state;
    }

    if (ctx->state == SAFETY_FAULT_LATCHED) {
        ctx->output_enabled = false;
        return ctx->state;
    }

    if (ctx->state == SAFETY_IDLE) {
        ctx->output_enabled = false;
        if (inputs->start_request) {
            transition_to(ctx, SAFETY_PRECHECK, "start_req", now_ms);
        }
        return ctx->state;
    }

    if (ctx->state == SAFETY_PRECHECK) {
        ctx->output_enabled = false;
        if (!inputs->start_request) {
            transition_to(ctx, SAFETY_IDLE, "start_released", now_ms);
        } else if (inputs->precheck_ok &&
                   ((uint32_t)(now_ms - ctx->state_enter_ms) >= ctx->precheck_duration_ms)) {
            transition_to(ctx, SAFETY_ACTIVE, "precheck_passed", now_ms);
            ctx->output_enabled = true;
        }
        return ctx->state;
    }

    if (!inputs->start_request) {
        ctx->output_enabled = false;
        transition_to(ctx, SAFETY_IDLE, "stop_req", now_ms);
    } else {
        ctx->output_enabled = true;
    }
    return ctx->state;
}

bool Safety_Request_Reset(safety_fsm_t *ctx, bool authorized, uint32_t now_ms)
{
    if (ctx == (safety_fsm_t *)0) {
        return false;
    }
    if (ctx->state != SAFETY_FAULT_LATCHED) {
        return false;
    }
    if (!authorized || !ctx->inputs_safe) {
        ctx->output_enabled = false;
        return false;
    }
    ctx->fault_flags = (uint32_t)SAFETY_FAULT_NONE;
    ctx->fault_latched = false;
    ctx->output_enabled = false;
    transition_to(ctx, SAFETY_IDLE, "authorized_reset", now_ms);
    return true;
}
