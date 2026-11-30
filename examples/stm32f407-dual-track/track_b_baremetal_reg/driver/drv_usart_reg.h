#pragma once
/* ==================== USART1 (PA9/PA10, 115200 8N1) 纯寄存器日志驱动 ==================== */
#include <stdint.h>

void Drv_Usart1_Init(void);
void Drv_Usart1_Write_Str(const char *text);
