#include <stdio.h>

#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "calc.h"

static const char *TAG = "calc";

void app_main(void)
{
    ESP_LOGI(TAG, "2 + 3 = %d", calc_add(2, 3));
    vTaskDelay(pdMS_TO_TICKS(10));
}
