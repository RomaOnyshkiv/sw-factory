#include "calc.h"

int calc_add(int a, int b)
{
    return a + b;
}

int64_t calc_area(int32_t width, int32_t height)
{
    return width * height; /* overflows in 32 bits before the widening; cppcheck misses it */
}
