#include "drv_clock_reg.h"
#include "board_config.h"
#include "stm32f407_reg.h"

#define CLOCK_WAIT_LIMIT (1000000UL)

static volatile uint32_t s_tick_ms = 0UL;

static int wait_flag_set(volatile uint32_t *reg, uint32_t mask)
{
    uint32_t limit = CLOCK_WAIT_LIMIT;
    while ((*reg & mask) == 0UL) {
        if (limit == 0UL) {
            return -1;
        }
        limit -= 1UL;
    }
    return 0;
}

int Drv_Clock_Init_168MHz(void)
{
    /* 1. 电源域时钟与 Scale 1（168MHz 必需） */
    RCC_APB1ENR |= RCC_APB1ENR_PWREN;
    (void)RCC_APB1ENR;
    PWR_CR |= PWR_CR_VOS;

    /* 2. 起振 8MHz HSE 并等稳定 */
    RCC_CR |= RCC_CR_HSEON;
    if (wait_flag_set(&RCC_CR, RCC_CR_HSERDY) != 0) {
        return -1;
    }

    /* 3. 升频前先置 Flash 5WS 与缓存，防止取指 HardFault */
    FLASH_ACR = FLASH_ACR_ICEN | FLASH_ACR_DCEN | FLASH_ACR_PRFTEN | FLASH_ACR_LATENCY_5WS;
    if ((FLASH_ACR & FLASH_ACR_LATENCY_Mask) != FLASH_ACR_LATENCY_5WS) {
        return -2;
    }

    /* 4. 总线分频 (AHB/1, APB1/4=42MHz, APB2/2=84MHz) 与 PLL (8M/8*336/2=168MHz, Q=7->48MHz) */
    RCC_CFGR = RCC_CFGR_HPRE_DIV1 | RCC_CFGR_PPRE1_DIV4 | RCC_CFGR_PPRE2_DIV2;
    RCC_PLLCFGR = (8UL << RCC_PLLCFGR_PLLM_Pos)
                | (336UL << RCC_PLLCFGR_PLLN_Pos)
                | (0UL << RCC_PLLCFGR_PLLP_Pos)
                | RCC_PLLCFGR_PLLSRC_HSE
                | (7UL << RCC_PLLCFGR_PLLQ_Pos);

    RCC_CR |= RCC_CR_PLLON;
    if (wait_flag_set(&RCC_CR, RCC_CR_PLLRDY) != 0) {
        return -3;
    }

    /* 5. 切系统主时钟为 PLL 并回读 SWS 硬件确认 */
    RCC_CFGR = (RCC_CFGR & ~RCC_CFGR_SW_Mask) | RCC_CFGR_SW_PLL;
    uint32_t limit = CLOCK_WAIT_LIMIT;
    while ((RCC_CFGR & RCC_CFGR_SWS_Mask) != RCC_CFGR_SWS_PLL) {
        if (limit == 0UL) {
            return -4;
        }
        limit -= 1UL;
    }
    return 0;
}

void Drv_Timebase_Init(void)
{
    SYSTICK_LOAD = (BOARD_SYSCLK_HZ / BOARD_SYSTICK_HZ) - 1UL;
    SYSTICK_VAL = 0UL;
    SYSTICK_CTRL = SYSTICK_CTRL_CLKSOURCE | SYSTICK_CTRL_TICKINT | SYSTICK_CTRL_ENABLE;

    COREDEBUG_DEMCR |= COREDEBUG_DEMCR_TRCENA;
    DWT_CYCCNT = 0UL;
    DWT_CTRL |= DWT_CTRL_CYCCNTENA;
}

uint32_t Drv_Now_Ms(void)
{
    return s_tick_ms;
}

uint32_t Drv_Dwt_Cycles(void)
{
    return DWT_CYCCNT;
}

void SysTick_Handler(void)
{
    s_tick_ms += 1UL;
}
