#pragma once
/* ==================== PG2 LED_RUN 纯寄存器 GPIO 驱动 ==================== */
#include <stdbool.h>

void Drv_Led_Init(void);
void Drv_Led_Set(bool on);
