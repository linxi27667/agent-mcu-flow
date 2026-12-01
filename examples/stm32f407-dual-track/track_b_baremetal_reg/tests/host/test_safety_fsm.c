#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

#include "heartbeat.h"
#include "safety_fsm.h"

static int s_failures = 0;

static void check(bool cond, const char *msg)
{
    if (!cond) {
        (void)fprintf(stderr, "[FAIL] %s\n", msg);
        s_failures += 1;
    }
}

static safety_inputs_t make_safe_inputs(bool start_req, bool precheck_ok)
{
    safety_inputs_t in;
    in.start_request = start_req;
    in.estop_active = false;
    in.overcurrent = false;
    in.sensor_timeout = false;
    in.precheck_ok = precheck_ok;
    return in;
}

static void test_safety_full_lifecycle(void)
{
    safety_fsm_t ctx;
    safety_inputs_t in = make_safe_inputs(false, true);

    Safety_Init(&ctx, 100UL);
    check(ctx.state == SAFETY_IDLE, "boot state must be SAFETY_IDLE");
    check(!ctx.output_enabled && !ctx.fault_latched, "boot output must be OFF");

    in = make_safe_inputs(true, true);
    check(Safety_Step(&ctx, &in, 1000UL) == SAFETY_PRECHECK, "idle -> precheck");
    check(!ctx.output_enabled, "output must stay OFF in precheck");
    check(Safety_Step(&ctx, &in, 1050UL) == SAFETY_PRECHECK, "precheck waits duration");
    check(Safety_Step(&ctx, &in, 1100UL) == SAFETY_ACTIVE, "precheck -> active");
    check(ctx.output_enabled, "output must be ON in active");

    in.estop_active = true;
    check(Safety_Step(&ctx, &in, 1200UL) == SAFETY_FAULT_LATCHED, "estop -> fault latched");
    check(!ctx.output_enabled && ctx.fault_latched, "estop forces output OFF");
    check((ctx.fault_flags & (uint32_t)SAFETY_FAULT_ESTOP) != 0UL, "estop flag set");

    in = make_safe_inputs(true, true);
    check(Safety_Step(&ctx, &in, 1300UL) == SAFETY_FAULT_LATCHED, "reject auto-recovery");
    check(!ctx.output_enabled, "output stays OFF after fault clears");
    check(!Safety_Request_Reset(&ctx, false, 1350UL), "reject unauthorized reset");
    check(ctx.state == SAFETY_FAULT_LATCHED, "still latched after unauthorized reset");

    check(Safety_Request_Reset(&ctx, true, 1400UL), "accept authorized reset when safe");
    check(ctx.state == SAFETY_IDLE, "reset returns to SAFETY_IDLE");
    check(!ctx.output_enabled && !ctx.fault_latched && ctx.fault_flags == 0UL, "fault cleared");
}

static void test_safety_fault_triggers_and_guards(void)
{
    safety_fsm_t ctx;
    safety_inputs_t in = make_safe_inputs(true, true);

    Safety_Init(&ctx, 50UL);
    (void)Safety_Step(&ctx, &in, 10UL);
    (void)Safety_Step(&ctx, &in, 60UL);
    check(ctx.state == SAFETY_ACTIVE, "reached active before overcurrent");

    in.overcurrent = true;
    check(Safety_Step(&ctx, &in, 100UL) == SAFETY_FAULT_LATCHED, "overcurrent latches fault");
    check((ctx.fault_flags & (uint32_t)SAFETY_FAULT_OVERCURRENT) != 0UL, "overcurrent flag");
    check(!Safety_Request_Reset(&ctx, true, 110UL), "reject reset while fault still active");

    in = make_safe_inputs(false, true);
    (void)Safety_Step(&ctx, &in, 120UL);
    check(Safety_Request_Reset(&ctx, true, 130UL), "reset succeeds once overcurrent cleared");

    in.sensor_timeout = true;
    check(Safety_Step(&ctx, &in, 200UL) == SAFETY_FAULT_LATCHED, "sensor_timeout latches fault");
    check((ctx.fault_flags & (uint32_t)SAFETY_FAULT_SENSOR_TIMEOUT) != 0UL, "timeout flag");
    check(Safety_Step(&ctx, (const safety_inputs_t *)0, 210UL) == SAFETY_FAULT_LATCHED, "null inputs fail-safe");
}

static void test_heartbeat_wraparound(void)
{
    heartbeat_state_t hb;

    Heartbeat_Init(&hb, 500UL);
    check(!hb.led_on && hb.toggle_count == 0UL, "heartbeat init state");
    check(!Heartbeat_Step(&hb, 499UL), "no toggle before period");
    check(Heartbeat_Step(&hb, 500UL), "toggle at 500ms");
    check(hb.led_on && hb.toggle_count == 1UL, "led on after first toggle");

    hb.last_toggle_ms = 0xFFFFFF00UL;
    check(!Heartbeat_Step(&hb, 0x000000F0UL), "wraparound 496ms must not toggle");
    check(Heartbeat_Step(&hb, 0x000000F4UL), "wraparound 500ms must toggle");
    check(!hb.led_on && hb.toggle_count == 2UL, "led toggled across uint32 wrap");
}

int main(void)
{
    test_safety_full_lifecycle();
    test_safety_fault_triggers_and_guards();
    test_heartbeat_wraparound();

    if (s_failures != 0) {
        (void)fprintf(stderr, "[SUMMARY] FAILED count=%d\n", s_failures);
        return 1;
    }
    (void)printf("[SUMMARY] ALL HOST TESTS PASSED\n");
    return 0;
}
