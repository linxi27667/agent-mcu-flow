#pragma once
/* ==================== Pure Business Industrial Safety Controller FSM ==================== */
/* Zero hardware, RTOS, or vendor SDK includes; portable across bare-metal and host C11. */
#include <stdbool.h>
#include <stdint.h>

typedef enum {
    SAFETY_IDLE = 0,
    SAFETY_PRECHECK = 1,
    SAFETY_ACTIVE = 2,
    SAFETY_FAULT_LATCHED = 3
} safety_state_t;

typedef enum {
    SAFETY_FAULT_NONE = 0x00,
    SAFETY_FAULT_ESTOP = 0x01,
    SAFETY_FAULT_OVERCURRENT = 0x02,
    SAFETY_FAULT_SENSOR_TIMEOUT = 0x04
} safety_fault_flag_t;

typedef struct {
    bool start_request;
    bool estop_active;
    bool overcurrent;
    bool sensor_timeout;
    bool precheck_ok;
} safety_inputs_t;

typedef struct {
    safety_state_t state;
    uint32_t state_enter_ms;
    uint32_t precheck_duration_ms;
    uint32_t fault_flags;
    uint32_t transition_count;
    bool output_enabled;
    bool fault_latched;
    bool inputs_safe;
} safety_fsm_t;

const char *Safety_State_Name(safety_state_t state);
void Safety_Init(safety_fsm_t *ctx, uint32_t precheck_duration_ms);
safety_state_t Safety_Step(safety_fsm_t *ctx, const safety_inputs_t *inputs, uint32_t now_ms);
bool Safety_Request_Reset(safety_fsm_t *ctx, bool authorized, uint32_t now_ms);
