#pragma once
/* ==================== Single Top-Level Facade for main/app_main.c ==================== */
#include <stdbool.h>
#include <stdint.h>

#include "safety_fsm.h"

int App_Init(void);
void App_Poll(void);
safety_state_t App_Get_Safety_State(void);
bool App_Is_Output_Enabled(void);
uint32_t App_Get_Uptime_Ms(void);
