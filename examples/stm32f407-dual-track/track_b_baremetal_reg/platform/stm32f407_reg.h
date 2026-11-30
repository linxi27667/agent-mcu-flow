#pragma once
/* ==================== STM32F407ZET6 RM0090 最小寄存器定义（零外部包依赖） ==================== */
#include <stdint.h>

#define REG32(addr) (*(volatile uint32_t *)(uintptr_t)(addr))

/* ARM Cortex-M4 Core Peripherals */
#define SCB_CPACR               REG32(0xE000ED88UL)
#define COREDEBUG_DEMCR         REG32(0xE000EDFCUL)
#define COREDEBUG_DEMCR_TRCENA  (1UL << 24)

#define DWT_CTRL                REG32(0xE0001000UL)
#define DWT_CYCCNT              REG32(0xE0001004UL)
#define DWT_CTRL_CYCCNTENA      (1UL << 0)

#define SYSTICK_CTRL            REG32(0xE000E010UL)
#define SYSTICK_LOAD            REG32(0xE000E014UL)
#define SYSTICK_VAL             REG32(0xE000E018UL)
#define SYSTICK_CTRL_ENABLE     (1UL << 0)
#define SYSTICK_CTRL_TICKINT    (1UL << 1)
#define SYSTICK_CTRL_CLKSOURCE  (1UL << 2)

/* PWR (0x40007000) */
#define PWR_CR                  REG32(0x40007000UL)
#define PWR_CR_VOS              (1UL << 14)

/* RCC (0x40023800) */
#define RCC_CR                  REG32(0x40023800UL)
#define RCC_PLLCFGR             REG32(0x40023804UL)
#define RCC_CFGR                REG32(0x40023808UL)
#define RCC_AHB1ENR             REG32(0x40023830UL)
#define RCC_APB1ENR             REG32(0x40023840UL)
#define RCC_APB2ENR             REG32(0x40023844UL)

#define RCC_CR_HSEON            (1UL << 16)
#define RCC_CR_HSERDY           (1UL << 17)
#define RCC_CR_PLLON            (1UL << 24)
#define RCC_CR_PLLRDY           (1UL << 25)

#define RCC_PLLCFGR_PLLM_Pos    (0UL)
#define RCC_PLLCFGR_PLLN_Pos    (6UL)
#define RCC_PLLCFGR_PLLP_Pos    (16UL)
#define RCC_PLLCFGR_PLLSRC_HSE  (1UL << 22)
#define RCC_PLLCFGR_PLLQ_Pos    (24UL)

#define RCC_CFGR_SW_Mask        (3UL << 0)
#define RCC_CFGR_SW_PLL         (2UL << 0)
#define RCC_CFGR_SWS_Mask       (3UL << 2)
#define RCC_CFGR_SWS_PLL        (2UL << 2)
#define RCC_CFGR_HPRE_DIV1      (0UL << 4)
#define RCC_CFGR_PPRE1_DIV4     (5UL << 10)
#define RCC_CFGR_PPRE2_DIV2     (4UL << 13)

#define RCC_AHB1ENR_GPIOAEN     (1UL << 0)
#define RCC_AHB1ENR_GPIOGEN     (1UL << 6)
#define RCC_APB1ENR_PWREN       (1UL << 28)
#define RCC_APB2ENR_USART1EN    (1UL << 4)

/* FLASH (0x40023C00) */
#define FLASH_ACR               REG32(0x40023C00UL)
#define FLASH_ACR_LATENCY_Mask  (0xFUL)
#define FLASH_ACR_LATENCY_5WS   (5UL)
#define FLASH_ACR_PRFTEN        (1UL << 8)
#define FLASH_ACR_ICEN          (1UL << 9)
#define FLASH_ACR_DCEN          (1UL << 10)

/* GPIOA (0x40020000) & GPIOG (0x40021800) */
#define GPIOA_MODER             REG32(0x40020000UL)
#define GPIOA_OSPEEDR           REG32(0x40020008UL)
#define GPIOA_PUPDR             REG32(0x4002000CUL)
#define GPIOA_AFRH              REG32(0x40020024UL)

#define GPIOG_MODER             REG32(0x40021800UL)
#define GPIOG_OTYPER            REG32(0x40021804UL)
#define GPIOG_PUPDR             REG32(0x4002180CUL)
#define GPIOG_BSRR              REG32(0x40021818UL)

/* USART1 (0x40011000) on APB2 (84 MHz) */
#define USART1_SR               REG32(0x40011000UL)
#define USART1_DR               REG32(0x40011004UL)
#define USART1_BRR              REG32(0x40011008UL)
#define USART1_CR1              REG32(0x4001100CUL)
#define USART_SR_TXE            (1UL << 7)
#define USART_SR_TC             (1UL << 6)
#define USART_CR1_RE            (1UL << 2)
#define USART_CR1_TE            (1UL << 3)
#define USART_CR1_UE            (1UL << 13)
