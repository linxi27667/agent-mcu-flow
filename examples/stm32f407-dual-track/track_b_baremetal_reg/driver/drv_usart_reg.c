#include "drv_usart_reg.h"
#include "board_config.h"
#include "stm32f407_reg.h"

#define UART_TX_TIMEOUT (200000UL)

void Drv_Usart1_Init(void)
{
    RCC_AHB1ENR |= RCC_AHB1ENR_GPIOAEN;
    RCC_APB2ENR |= RCC_APB2ENR_USART1EN;
    (void)RCC_APB2ENR;

    /* PA9 (TX), PA10 (RX) 设为复用功能 AF7 */
    GPIOA_MODER = (GPIOA_MODER & ~((3UL << 18) | (3UL << 20))) | ((2UL << 18) | (2UL << 20));
    GPIOA_OSPEEDR |= (3UL << 18) | (3UL << 20);
    GPIOA_PUPDR = (GPIOA_PUPDR & ~((3UL << 18) | (3UL << 20))) | ((1UL << 18) | (1UL << 20));
    GPIOA_AFRH = (GPIOA_AFRH & ~((0xFUL << 4) | (0xFUL << 8))) | ((7UL << 4) | (7UL << 8));

    /* APB2=84MHz, OVER8=0 -> BRR = round(84000000 / 115200) = 729 (0x02D9) */
    USART1_CR1 = 0UL;
    USART1_BRR = (BOARD_APB2_HZ + (BOARD_DBG_UART_BAUD / 2UL)) / BOARD_DBG_UART_BAUD;
    USART1_CR1 = USART_CR1_UE | USART_CR1_TE | USART_CR1_RE;
}

static void write_byte(uint8_t byte)
{
    uint32_t limit = UART_TX_TIMEOUT;
    while ((USART1_SR & USART_SR_TXE) == 0UL) {
        if (limit == 0UL) {
            return;
        }
        limit -= 1UL;
    }
    USART1_DR = (uint32_t)byte;
}

void Drv_Usart1_Write_Str(const char *text)
{
    if (text == (const char *)0) {
        return;
    }
    while (*text != '\0') {
        write_byte((uint8_t)(*text));
        text += 1;
    }
}
