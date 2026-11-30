/* ==================== STM32F407 纯 C 启动链与中断向量表 ==================== */
#include "stm32f407_reg.h"
#include <stdint.h>

extern uint32_t _estack;
extern uint32_t _sidata;
extern uint32_t _sdata;
extern uint32_t _edata;
extern uint32_t _sbss;
extern uint32_t _ebss;

extern int main(void);

void Reset_Handler(void);
void Default_Handler(void);

void NMI_Handler(void)        __attribute__((weak, alias("Default_Handler")));
void HardFault_Handler(void)  __attribute__((weak, alias("Default_Handler")));
void MemManage_Handler(void)  __attribute__((weak, alias("Default_Handler")));
void BusFault_Handler(void)   __attribute__((weak, alias("Default_Handler")));
void UsageFault_Handler(void) __attribute__((weak, alias("Default_Handler")));
void SVC_Handler(void)        __attribute__((weak, alias("Default_Handler")));
void DebugMon_Handler(void)   __attribute__((weak, alias("Default_Handler")));
void PendSV_Handler(void)     __attribute__((weak, alias("Default_Handler")));
void SysTick_Handler(void)    __attribute__((weak, alias("Default_Handler")));

typedef void (*vector_fn_t)(void);

__attribute__((section(".isr_vector"), used))
const vector_fn_t g_isr_vector[16] = {
    (vector_fn_t)&_estack,
    Reset_Handler,
    NMI_Handler,
    HardFault_Handler,
    MemManage_Handler,
    BusFault_Handler,
    UsageFault_Handler,
    0,
    0,
    0,
    0,
    SVC_Handler,
    DebugMon_Handler,
    0,
    PendSV_Handler,
    SysTick_Handler,
};

void Reset_Handler(void)
{
    /* 1. 从 Flash 拷贝已初始化全局变量 (.data) 到 SRAM */
    uint32_t *src = &_sidata;
    uint32_t *dst = &_sdata;
    while (dst < &_edata) {
        *dst++ = *src++;
    }
    /* 2. 清零未初始化全局变量 (.bss) */
    dst = &_sbss;
    while (dst < &_ebss) {
        *dst++ = 0UL;
    }
    /* 3. 在进入任何 C 代码前先使能 Cortex-M4 FPU (CP10/CP11)，避免 UsageFault: NOCP */
    SCB_CPACR |= (0xFUL << 20);
    __asm volatile("dsb" ::: "memory");
    __asm volatile("isb" ::: "memory");

    (void)main();
    while (1) {
    }
}

void Default_Handler(void)
{
    /* 停机保现场，供 J-Link fault-decode 自动解码 CFSR/HFSR/BFAR 与异常栈帧 */
    while (1) {
    }
}
