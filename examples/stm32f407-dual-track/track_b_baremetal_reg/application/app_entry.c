#include "app_entry.h"
#include "app_config.h"
#include "drv_clock_reg.h"
#include "drv_gpio_reg.h"
#include "drv_usart_reg.h"
#include "heartbeat.h"

static heartbeat_state_t s_hb;

int App_Init(void)
{
    Drv_Led_Init();
    Drv_Usart1_Init();
    Heartbeat_Init(&s_hb, APP_HEARTBEAT_PERIOD_MS);
    Drv_Usart1_Write_Str("[BOOT] STM32F407ZET6 SYSCLK=168MHz PCLK1=42MHz PCLK2=84MHz BOOT_OK\r\n");
    return 0;
}

void App_Poll(void)
{
    if (Heartbeat_Step(&s_hb, Drv_Now_Ms()) == true) {
        Drv_Led_Set(s_hb.led_on);
        if (s_hb.led_on == true) {
            Drv_Usart1_Write_Str("[HB] LED_RUN=ON\r\n");
        }
    }
}
