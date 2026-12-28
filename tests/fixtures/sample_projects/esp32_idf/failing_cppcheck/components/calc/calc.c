#include "calc.h"

int calc_add(int a, int b)
{
    return a + b;
}

#include <stdlib.h>

int calc_scratch(int n)
{
    int *buffer = malloc(sizeof(int) * 4);
    if (buffer == NULL) {
        return -1;
    }
    buffer[0] = n;
    if (n > 0) {
        return 1; /* leaks buffer */
    }
    free(buffer);
    return 0;
}
