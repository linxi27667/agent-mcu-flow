#pragma once
/* ==================== Zero-Heap Explicit C11 FSM Trace Infrastructure ==================== */
#include <stdint.h>

#ifdef FSM_ENABLE_HOST_PRINTF
#include <stdio.h>
#ifndef FSM_TRACE_HOOK
#define FSM_TRACE_HOOK(mod, old_name, new_name, reason, now_ms) \
    do { \
        (void)printf("[FSM] %s %s -> %s reason=%s t=%lu\n", \
                     (mod), (old_name), (new_name), (reason), (unsigned long)(now_ms)); \
    } while (0)
#endif
#else
#ifndef FSM_TRACE_HOOK
#define FSM_TRACE_HOOK(mod, old_name, new_name, reason, now_ms) \
    do { \
        (void)(mod); \
        (void)(old_name); \
        (void)(new_name); \
        (void)(reason); \
        (void)(now_ms); \
    } while (0)
#endif
#endif

#ifndef FSM_STATE_NAME
#define FSM_STATE_NAME(state_val) ((void)(state_val), "STATE")
#endif

#define FSM_TRANSIT(mod, state_var, next_state, reason_str, now_ms) \
    do { \
        if ((state_var) != (next_state)) { \
            const char *fsm_old_name__ = FSM_STATE_NAME(state_var); \
            const char *fsm_new_name__ = FSM_STATE_NAME(next_state); \
            (state_var) = (next_state); \
            FSM_TRACE_HOOK((mod), fsm_old_name__, fsm_new_name__, (reason_str), (uint32_t)(now_ms)); \
        } \
    } while (0)
