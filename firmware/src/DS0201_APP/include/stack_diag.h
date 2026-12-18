/*
 * ScopeLab: stack guard and high-water mark of the stack shared by LIB and APP
 * Copyright (C) 2026 ScopeLab
 * Distributed under the terms in COPYING.
 */
#ifndef STACK_DIAG_H
#define STACK_DIAG_H

#define STACK_GUARD_WORD   0x51AC6A2DUL  /* must match the LIB startup code */
#define STACK_PAINT_WORD   0xA5A5A5A5UL
#define STACK_GUARD_WORDS  4
#define STACK_RAM_START    0x20000000UL
#define STACK_TOP          0x20001000UL
#define STACK_LOW_BYTES    512           /* warn below this many unused bytes */

#define STACK_OK           0
#define STACK_LOW          1
#define STACK_GUARD_BAD    2
#define STACK_UNAVAILABLE  3             /* LIB does not publish its guard */

/* Results, also readable with a debugger */
extern volatile unsigned short Stack_Min_Free;  /* never used bytes above the guard */
extern volatile unsigned char  Stack_State;     /* STACK_xxx */

unsigned char Stack_Check(void);
#endif
