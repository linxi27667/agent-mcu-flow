#pragma once
/* ==================== 纯寄存器时钟树、SysTick 与 DWT 驱动 ==================== */
#include <stdint.h>

/* 严格按 PWR Scale 1 -> HSE 8MHz -> Flash 5WS -> PLL 168MHz -> SYSCLK 顺序配置时钟 */
int Drv_Clock_Init_168MHz(void);

/* 启动 1ms SysTick 与 DWT 周期计数 */
void Drv_Timebase_Init(void);
uint32_t Drv_Now_Ms(void);
uint32_t Drv_Dwt_Cycles(void);
