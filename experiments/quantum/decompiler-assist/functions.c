typedef unsigned int u32;
__attribute__((noinline)) u32 qa_arithmetic(u32 a,u32 b) {return (a+7)*(b+3) ^ (a-b);}
__attribute__((noinline)) u32 qa_mask(u32 a,u32 b) {return ((a&255)+(b|17)) ^ (a+b);}
__attribute__((noinline)) u32 qa_shift(u32 a,u32 b) {return ((a<<3)+(b>>2)) ^ (a*9);}
