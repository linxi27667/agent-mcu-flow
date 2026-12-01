#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>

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
    safety_inputs_t in = make_safe_inputs(true, true);

    Safety_Init(&ctx, 100UL);
    check(ctx.state == SAFETY_IDLE && !ctx.output_enabled, "boot idle output OFF");

    check(Safety_Step(&ctx, &in, 1000UL) == SAFETY_PRECHECK, "idle -> precheck");
    check(!ctx.output_enabled, "precheck output OFF");
    check(Safety_Step(&ctx, &in, 1100UL) == SAFETY_ACTIVE, "precheck -> active");
    check(ctx.output_enabled, "active output ON");

    in.estop_active = true;
    check(Safety_Step(&ctx, &in, 1200UL) == SAFETY_FAULT_LATCHED, "estop -> fault latched");
    check(!ctx.output_enabled && ctx.fault_latched, "estop forces output OFF");

    in = make_safe_inputs(true, true);
    check(Safety_Step(&ctx, &in, 1300UL) == SAFETY_FAULT_LATCHED, "refuse auto recovery");
    check(!Safety_Request_Reset(&ctx, false, 1350UL), "reject unauthorized reset");
    check(Safety_Request_Reset(&ctx, true, 1400UL), "accept authorized reset");
    check(ctx.state == SAFETY_IDLE && !ctx.output_enabled && !ctx.fault_latched, "back to idle");
}

static void test_precheck_wraparound_and_faults(void)
{
    safety_fsm_t ctx;
    safety_inputs_t in = make_safe_inputs(true, true);

    Safety_Init(&ctx, 100UL);
    check(Safety_Step(&ctx, &in, 0xFFFFFFC0UL) == SAFETY_PRECHECK, "precheck near wrap");
    check(Safety_Step(&ctx, &in, 0x00000010UL) == SAFETY_PRECHECK, "80ms < 100ms stays precheck");
    check(Safety_Step(&ctx, &in, 0x00000024UL) == SAFETY_ACTIVE, "100ms across wrap enters active");

    in.overcurrent = true;
    check(Safety_Step(&ctx, &in, 0x00000050UL) == SAFETY_FAULT_LATCHED, "overcurrent latches");
    check(!Safety_Request_Reset(&ctx, true, 0x00000060UL), "reject reset while fault active");
}

int main(void)
{
    test_safety_full_lifecycle();
    test_precheck_wraparound_and_faults();

    if (s_failures != 0) {
        (void)fprintf(stderr, "[SUMMARY] FAILED count=%d\n", s_failures);
        return 1;
    }
    (void)printf("[SUMMARY] ALL ESP32-S3 HOST TESTS PASSED\n");
    return 0;
}
