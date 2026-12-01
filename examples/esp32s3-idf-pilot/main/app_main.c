#include "app_entry.h"
#include "app_config.h"
#include "safety_fsm.h"

#include "esp_chip_info.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "BOOT";

static void log_boot_banner(void)
{
    esp_chip_info_t info;
    esp_chip_info(&info);
    ESP_LOGI(TAG, "[BOOT] ESP32-S3 cores=%d rev=%d reset_reason=%d BOOT_OK",
             info.cores, info.revision, (int)esp_reset_reason());
    ESP_LOGI(TAG, "[BOOT] HEAP internal=%u largest=%u psram=%u",
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL),
             (unsigned)heap_caps_get_free_size(MALLOC_CAP_SPIRAM));
}

void app_main(void)
{
    safety_state_t prev_state = SAFETY_IDLE;

    log_boot_banner();
    if (App_Init() != 0) {
        ESP_LOGE(TAG, "App_Init failed");
        return;
    }
    prev_state = App_Get_Safety_State();

    while (1) {
        safety_state_t cur_state;
        App_Poll();
        cur_state = App_Get_Safety_State();
        if (cur_state != prev_state) {
            ESP_LOGI("FSM", "[FSM] SAFETY %s -> %s reason=step t=%lu",
                     Safety_State_Name(prev_state),
                     Safety_State_Name(cur_state),
                     (unsigned long)App_Get_Uptime_Ms());
            prev_state = cur_state;
        }
        vTaskDelay(pdMS_TO_TICKS(APP_POLL_PERIOD_MS));
    }
}
