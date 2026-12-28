#include <Arduino.h>

#include "calc.h"

void setup()
{
    Serial.begin(115200);
}

void loop()
{
    Serial.println(calc_add(2, 3));
    delay(1000);
}
