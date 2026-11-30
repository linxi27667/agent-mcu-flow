#include "drv_gpio_reg.h"
#include "stm32f407_reg.h"

#define LED_PIN_NUM (2UL)

void Drv_Led_Init(void)
{
    RCC_AHB1ENR |= RCC_AHB1ENR_GPIOGEN;
    (void)RCC_AHB1ENR;

    /* PG2 设为通用推挽输出，默认拉高熄灭（低有效） */
    GPIOG_MODER = (GPIOG_MODER & ~(3UL << (LED_PIN_NUM * 2UL))) | (1UL << (LED_PIN_NUM * 2UL));
    GPIOG_OTYPER &= ~(1UL << LED_PIN_NUM);
    GPIOG_PUPDR = (GPIOG_PUPDR & ~(3UL << (LED_PIN_NUM * 2UL))) | (1UL << (LED_PIN_NUM * 2UL));
    Drv_Led_Set(false);
}

void Drv_Led_Set(bool on)
{
    if (on == true) {
        GPIOG_BSRR = (1UL << (LED_PIN_NUM + 16UL));
    } else {
        GPIOG_BSRR = (1UL << LED_PIN_NUM);
    }
}
