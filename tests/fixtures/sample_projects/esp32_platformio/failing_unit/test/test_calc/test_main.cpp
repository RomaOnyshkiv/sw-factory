#include <unity.h>

#include "calc.h"

void setUp() {}

void tearDown() {}

static void test_add()
{
    TEST_ASSERT_EQUAL_INT(6, calc_add(2, 3));
}

int main()
{
    UNITY_BEGIN();
    RUN_TEST(test_add);
    return UNITY_END();
}
