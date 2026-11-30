#include "app_entry.h"
#include "app_config.h"
#include "heartbeat.h"

static heartbeat_state_t s_hb;
static uint32_t s_sim_ms = 0UL;

int App_Init(void)
{
    Heartbeat_Init(&s_hb, APP_HEARTBEAT_PERIOD_MS);
    return 0;
}

void App_Poll(void)
{
    s_sim_ms += 1UL;
    (void)Heartbeat_Step(&s_hb, s_sim_ms);
}
