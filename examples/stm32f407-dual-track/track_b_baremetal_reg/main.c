/* ==================== STM32F407ZET6 纯寄存器试点主入口 ==================== */
#include "app_entry.h"
#include "drv_clock_reg.h"

int main(void)
{
    if (Drv_Clock_Init_168MHz() != 0) {
        while (1) {
            /* 时钟起振异常停机，供 J-Link clock-check / SVD 诊断 */
        }
    }
    Drv_Timebase_Init();

    if (App_Init() != 0) {
        while (1) {
        }
    }

    while (1) {
        App_Poll();
    }
}
