#include "app_entry.h"
#include "app_config.h"

static safety_fsm_t s_safety;
static uint32_t s_uptime_ms = 0UL;

int App_Init(void)
{
    s_uptime_ms = 0UL;
    Safety_Init(&s_safety, APP_SAFETY_PRECHECK_MS);
    return 0;
}

void App_Poll(void)
{
    safety_inputs_t inputs;

    s_uptime_ms += APP_POLL_PERIOD_MS;
    inputs.start_request = true;
    inputs.estop_active = false;
    inputs.overcurrent = false;
    inputs.sensor_timeout = false;
    inputs.precheck_ok = true;
    (void)Safety_Step(&s_safety, &inputs, s_uptime_ms);
}

safety_state_t App_Get_Safety_State(void)
{
    return s_safety.state;
}

bool App_Is_Output_Enabled(void)
{
    return s_safety.output_enabled;
}

uint32_t App_Get_Uptime_Ms(void)
{
    return s_uptime_ms;
}
