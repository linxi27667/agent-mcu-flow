#include "app_entry.h"
#include "app_config.h"
#include "drv_clock_reg.h"
#include "drv_gpio_reg.h"
#include "drv_usart_reg.h"
#include "heartbeat.h"
#include "safety_fsm.h"

static heartbeat_state_t s_hb;
static safety_fsm_t s_safety;
static safety_state_t s_last_safety_state = SAFETY_IDLE;

int App_Init(void)
{
    Drv_Led_Init();
    Drv_Usart1_Init();
    Heartbeat_Init(&s_hb, APP_HEARTBEAT_PERIOD_MS);
    Safety_Init(&s_safety, APP_SAFETY_PRECHECK_MS);
    s_last_safety_state = s_safety.state;
    Drv_Usart1_Write_Str("[BOOT] STM32F407ZET6 SYSCLK=168MHz PCLK1=42MHz PCLK2=84MHz BOOT_OK\r\n");
    return 0;
}

void App_Poll(void)
{
    uint32_t now_ms = Drv_Now_Ms();
    safety_inputs_t inputs;
    safety_state_t st;

    inputs.start_request = true;
    inputs.estop_active = false;
    inputs.overcurrent = false;
    inputs.sensor_timeout = false;
    inputs.precheck_ok = true;

    st = Safety_Step(&s_safety, &inputs, now_ms);
    if (st != s_last_safety_state) {
        Drv_Usart1_Write_Str("[FSM] SAFETY ");
        Drv_Usart1_Write_Str(Safety_State_Name(s_last_safety_state));
        Drv_Usart1_Write_Str(" -> ");
        Drv_Usart1_Write_Str(Safety_State_Name(st));
        Drv_Usart1_Write_Str(" reason=step\r\n");
        s_last_safety_state = st;
    }

    if (Heartbeat_Step(&s_hb, now_ms) == true) {
        Drv_Led_Set(s_hb.led_on && s_safety.output_enabled);
        if (s_hb.led_on == true) {
            Drv_Usart1_Write_Str("[HB] LED_RUN=ON\r\n");
        }
    }
}
