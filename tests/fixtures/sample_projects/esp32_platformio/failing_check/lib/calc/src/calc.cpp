#include "calc.h"

int calc_add(int a, int b)
{
    return a + b;
}

int calc_scratch(int n)
{
    int *buffer = new int[4];
    buffer[0] = n;
    if (n > 0) {
        return 1; /* leaks buffer */
    }
    delete[] buffer;
    return 0;
}
