#include <stdlib.h>

#include "calc.h"
#include "unity.h"

static void test_add(void)
{
    TEST_ASSERT_EQUAL_INT(5, calc_add(2, 3));
}

void app_main(void)
{
    UNITY_BEGIN();
    RUN_TEST(test_add);
    exit(UNITY_END());
}
