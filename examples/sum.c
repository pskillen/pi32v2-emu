_Static_assert(sizeof(unsigned) == 4, "requires 32-bit unsigned");

__attribute__((noinline))
unsigned sum(unsigned a, unsigned b, unsigned *out)
{
    *out = a + b;
    return *out;
}

unsigned increment_sum(unsigned a, unsigned b, unsigned *out)
{
    return sum(a, b, out) + 1;
}
