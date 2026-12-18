/*
 * ScopeLab: stack guard and high-water mark of the stack shared by LIB and APP
 * Copyright (C) 2026 ScopeLab
 * Distributed under the terms in COPYING.
 */
#include "Interface.h"
#include "stack_diag.h"

volatile unsigned short Stack_Min_Free;  /* never used bytes above the guard */
volatile unsigned char  Stack_State;     /* STACK_xxx */

unsigned char Stack_Check(void)
{
   const unsigned long guard = *(const volatile unsigned long *)(LIB_VECTORS + 8 * 4);
   const volatile unsigned long *p;
   unsigned long words, count;
   unsigned char i;

   if ((guard & 3UL) != 0 || guard < STACK_RAM_START ||
       guard > STACK_TOP - 4UL * (STACK_GUARD_WORDS + 1)) {
      Stack_State = STACK_UNAVAILABLE;   /* LIB does not publish its guard */
      return STACK_UNAVAILABLE;
   }

   p = (const unsigned long *)guard;
   for (i = 0; i < STACK_GUARD_WORDS; i++) {
      if (p[i] != STACK_GUARD_WORD) {
         Stack_State = STACK_GUARD_BAD;
         Stack_Min_Free = 0;
         return STACK_GUARD_BAD;
      }
   }

   /* Count consecutive paint words from the first word above the guard
      up to the stack top. Read only, never write to the stack area. */
   words = (STACK_TOP - guard) / 4;      /* guard is word aligned and bounded */
   count = 0;
   while (count + STACK_GUARD_WORDS < words &&
          p[count + STACK_GUARD_WORDS] == STACK_PAINT_WORD)
      count++;

   Stack_Min_Free = (unsigned short)(count * 4);
   Stack_State = (Stack_Min_Free < STACK_LOW_BYTES) ? STACK_LOW : STACK_OK;
   return Stack_State;
}
