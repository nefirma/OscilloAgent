/*******************************************************************************
 File name  : control.c
 Description: ScopeLab 0.4.0 remote control: staging, validation, apply
 *******************************************************************************/
#include "Function.h"
#include "Menu.h"
#include "Lcd.h"
#include "capture.h"
#include "control.h"
#include "stm32f10x_lib.h"
#include "HW_V1_Config.h"

#define CTL_STATE_NONE      0
#define CTL_STATE_PENDING   1
#define CTL_STATE_APPLIED   2
#define CTL_STATE_REJECTED  3

#define CTL_SRC_STARTUP     0
#define CTL_SRC_KEYS        1
#define CTL_SRC_REMOTE      2
#define CTL_SRC_DEVICE      3

#define CTL_ERR_TOKEN       1
#define CTL_ERR_PENDING     2
#define CTL_ERR_ID          3
#define CTL_ERR_RANGE       4
#define CTL_ERR_MASK        5
#define CTL_ERR_REVISION    6
#define CTL_ERR_VALUE       7
#define CTL_ERR_FIT         8

#define CTL_SETTLE_MS       200
#define CTL_LIFE_MS         3000

/* Item_Index slot of parameter ids 1..12 */
static const unsigned char ctl_item_map[12] = {
   SYNC_MODE, Y_SENSITIVITY, X_SENSITIVITY, V0, VT, VS, TRIG_SLOPE,
   INPUT_ATTENUATOR, RUNNING_STATUS, TP, OUTPUT_FREQUENCY, MEASURE_KIND
};

/* Shared with the USB interrupt: change under CAP_LOCK. */
static volatile unsigned short ctl_rev;
static volatile unsigned char  ctl_source;
static volatile unsigned char  ctl_state;
static volatile unsigned short ctl_seq;
static volatile unsigned char  ctl_err, ctl_err_id;
static volatile unsigned short ctl_mask_named, ctl_mask_coupled;
static volatile unsigned long  ctl_first_id;
static volatile unsigned long  ctl_last_ms;
static volatile unsigned short ctl_settle_ms;
static volatile unsigned short ctl_life_ms;

/* Staging and pending transactions, USB interrupt and main loop */
static unsigned short ctl_expected_rev;
static unsigned char  ctl_token, ctl_next_token;
static unsigned short ctl_staged_vals[14];
static unsigned short ctl_staged_mask;
static unsigned short ctl_pend_vals[14];
static unsigned short ctl_pend_mask;
static unsigned short ctl_pend_expected_rev;

/* Copy for revision tracking, main loop only */
static unsigned short ctl_snap[13];

/* Static answer buffers, one per request */
static unsigned char ctl_set_buf[64];
static unsigned char ctl_caps_buf[64];
static unsigned char ctl_caps_ready;
static unsigned char ctl_ack57_buf[16];
static unsigned char ctl_ack58_buf[16];

static void ctl_put16(unsigned char *p, unsigned short v)
{
   p[0] = (unsigned char)v;
   p[1] = (unsigned char)(v >> 8);
}

static void ctl_put32(unsigned char *p, unsigned long v)
{
   p[0] = (unsigned char)v;
   p[1] = (unsigned char)(v >> 8);
   p[2] = (unsigned char)(v >> 16);
   p[3] = (unsigned char)(v >> 24);
}

static unsigned short ctl_current_value(unsigned char id)
{
   if (id == 13)
      return 0;
   if ((id < 1) || (id > 12))
      return 0;
   return Item_Index[ctl_item_map[id - 1]];
}

static unsigned short ctl_next_seq(void)
{
   unsigned short s = (unsigned short)(ctl_seq + 1);
   if (s == 0)
      s = 1;
   return s;
}

static unsigned char ctl_value_abs_ok(unsigned char id, unsigned short v)
{
   switch (id) {
   case 1:  return (v <= 3) ? 1 : 0;
   case 2:  return (v <= 18) ? 1 : 0;
   case 3:  return (v <= 21) ? 1 : 0;
   case 4:  return ((v >= 21) && (v <= 218)) ? 1 : 0;
   case 5:  return ((v >= 21) && (v <= 218)) ? 1 : 0;
   case 6:  return (v <= 98) ? 1 : 0;
   case 7:  return (v <= 1) ? 1 : 0;
   case 8:  return (v <= 1) ? 1 : 0;
   case 9:  return (v <= 1) ? 1 : 0;
   case 10: return ((v >= 22) && (v <= 6122)) ? 1 : 0;
   case 11: return (v <= 15) ? 1 : 0;
   case 12: return (v <= 7) ? 1 : 0;
   case 13: return ((v == 1) || (v == 2)) ? 1 : 0;
   default: return 0;
   }
}

static void ctl_set_update(unsigned char id)
{
   switch (id) {
   case 1:  Update[SYNC_MODE] = 1; break;
   case 2:  Update[Y_SENSITIVITY] = 1; break;
   case 3:  Update[X_SENSITIVITY] = 1; break;
   case 4:  Update[GND_POSITION] = 1; break;
   case 5:  Update[TRIG_LEVEL] = 1; break;
   case 6:  Update[TRIG_SENSITIVITY] = 1; break;
   case 7:  Update[TRIG_SLOPE] = 1; break;
   case 8:  Update[INPUT_ATTENUATOR] = 1; break;
   case 9:  Update[RUNNING_STATUS] = 1; Update[SYNC_MODE] = 1; break;
   case 10: Update[TRIG_POS] = 1; break;
   case 11: Update[OUTPUT_FREQUENCY] = 1; break;
   case 12: Update[MEASURE_KIND] = 1; break;
   }
}

static void ctl_build_caps_locked(void)
{
   unsigned char *b = ctl_caps_buf;
   unsigned long crc;
   unsigned short i;
   static const unsigned short maxv[12] = {
      3, 18, 21, 218, 218, 98, 1, 1, 1, 6122, 15, 7
   };
   static const unsigned short minv[6] = { 21, 21, 0, 22, 0, 0 };

   for (i = 0; i < 64; i++)
      b[i] = 0;
   b[0] = 'S'; b[1] = 'C'; b[2] = 'P'; b[3] = 'B';
   ctl_put16(b + 4, 1);
   ctl_put16(b + 6, 64);
   ctl_put16(b + 8, 13);
   ctl_put16(b + 10, CTL_SETTLE_MS);
   ctl_put16(b + 12, CTL_LIFE_MS);
   ctl_put16(b + 14, 0x0007);
   ctl_put16(b + 16, 0x3FFE);
   ctl_put16(b + 18, 0x23FE);
   for (i = 0; i < 12; i++)
      ctl_put16(b + 20 + i * 2, maxv[i]);
   for (i = 0; i < 6; i++)
      ctl_put16(b + 44 + i * 2, minv[i]);
   ctl_put32(b + 56, 0);
   crc = Cap_Crc32((const volatile unsigned char *)b, 60);
   ctl_put32(b + 60, crc);
   ctl_caps_ready = 1;
}

static void ctl_build_settings_locked(void)
{
   unsigned char *b = ctl_set_buf;
   unsigned long crc;
   unsigned short i, v;

   for (i = 0; i < 64; i++)
      b[i] = 0;
   b[0] = 'S'; b[1] = 'C'; b[2] = 'S'; b[3] = 'E';
   ctl_put16(b + 4, 1);
   ctl_put16(b + 6, 64);
   ctl_put16(b + 8, ctl_rev);
   b[10] = ctl_source;
   b[11] = ctl_state;
   ctl_put16(b + 12, ctl_seq);
   b[14] = ctl_err;
   b[15] = ctl_err_id;
   ctl_put16(b + 16, ctl_mask_named);
   ctl_put16(b + 18, ctl_mask_coupled);
   ctl_put32(b + 20, ctl_first_id);
   for (i = 1; i <= 13; i++) {
      v = ctl_current_value((unsigned char)i);
      ctl_put16(b + 24 + (i - 1) * 2, v);
   }
   b[50] = Scan_Error;
   b[51] = Scan_Recovery_Level();
   ctl_put16(b + 52, ctl_settle_ms);
   ctl_put16(b + 54, 0);
   ctl_put32(b + 56, ctl_last_ms);
   crc = Cap_Crc32((const volatile unsigned char *)b, 60);
   ctl_put32(b + 60, crc);
}

static void ctl_ack_fill(unsigned char *b, unsigned char err,
                         unsigned char token, unsigned char id,
                         unsigned short value, unsigned short mask,
                         unsigned short seq, unsigned short rev)
{
   unsigned long crc;

   b[0] = 'A';
   b[1] = err;
   b[2] = token;
   b[3] = id;
   ctl_put16(b + 4, value);
   ctl_put16(b + 6, mask);
   ctl_put16(b + 8, seq);
   ctl_put16(b + 10, rev);
   crc = Cap_Crc32((const volatile unsigned char *)b, 12);
   ctl_put32(b + 12, crc);
}

static unsigned char ctl_token_valid_locked(unsigned char tok)
{
   if ((ctl_token == 0) || (tok != ctl_token))
      return 0;
   if (ctl_life_ms == 0) {
      ctl_token = 0;
      ctl_staged_mask = 0;
      return 0;
   }
   return 1;
}

static void ctl_stage_request_locked(unsigned short value,
                                     unsigned short index,
                                     unsigned char *out)
{
   unsigned char tok = (unsigned char)(index >> 8);
   unsigned char id = (unsigned char)(index & 0xFF);
   unsigned char err = 0;
   unsigned char ack_tok = tok;
   unsigned short ack_mask = ctl_staged_mask;
   unsigned short next = ctl_next_seq();

   if (ctl_state == CTL_STATE_PENDING) {
      err = CTL_ERR_PENDING;
   } else if (id == 0) {                 /* BEGIN */
      if (tok != 0) {
         err = CTL_ERR_TOKEN;
      } else {
         unsigned char nt = (unsigned char)(ctl_next_token + 1);
         if (nt == 0)
            nt = 1;
         ctl_next_token = nt;
         ctl_token = nt;
         ctl_life_ms = CTL_LIFE_MS;
         ctl_expected_rev = value;
         ctl_staged_mask = 0;
         ack_tok = nt;
         ack_mask = 0;
      }
   } else if (id <= 13) {                /* STAGE id 1..13 */
      if (!ctl_token_valid_locked(tok)) {
         err = CTL_ERR_TOKEN;
         ack_mask = ctl_staged_mask;
      } else if (!ctl_value_abs_ok(id, value)) {
         err = CTL_ERR_RANGE;
         ack_mask = ctl_staged_mask;
      } else {
         ctl_staged_vals[id] = value;
         ctl_staged_mask = (unsigned short)(ctl_staged_mask | (1U << id));
         ack_tok = ctl_token;
         ack_mask = ctl_staged_mask;
      }
   } else {                              /* unknown id */
      if (!ctl_token_valid_locked(tok)) {
         err = CTL_ERR_TOKEN;
         ack_mask = ctl_staged_mask;
      } else {
         err = CTL_ERR_ID;
      }
   }
   if (err != 0)
      next = ctl_seq;
   ctl_ack_fill(out, err, ack_tok, id, value, ack_mask, next, ctl_rev);
}

static void ctl_commit_request_locked(unsigned short value,
                                      unsigned short index,
                                      unsigned char *out)
{
   unsigned char tok = (unsigned char)(index >> 8);
   unsigned char err = 0;
   unsigned short ack_mask = ctl_staged_mask;

   if (ctl_state == CTL_STATE_PENDING) {
      err = CTL_ERR_PENDING;
   } else if (!ctl_token_valid_locked(tok)) {
      err = CTL_ERR_TOKEN;
      ack_mask = ctl_staged_mask;
   } else if ((value == 0) || (value != ctl_staged_mask)) {
      err = CTL_ERR_MASK;
      ack_mask = ctl_staged_mask;
      ctl_token = 0;
      ctl_life_ms = 0;
      ctl_staged_mask = 0;
   } else {
      unsigned char i;
      ctl_pend_mask = ctl_staged_mask;
      for (i = 1; i <= 13; i++)
         ctl_pend_vals[i] = ctl_staged_vals[i];
      ctl_pend_expected_rev = ctl_expected_rev;
      ctl_token = 0;
      ctl_life_ms = 0;
      ctl_staged_mask = 0;
      ctl_seq = ctl_next_seq();
      ctl_err = 0;
      ctl_err_id = 0;
      ctl_state = CTL_STATE_PENDING;
      ack_mask = ctl_pend_mask;
   }
   ctl_ack_fill(out, err, tok, 0, value, ack_mask, ctl_seq, ctl_rev);
}

void Ctl_Init(void)
{
   unsigned long pm;
   unsigned short i;

   CAP_LOCK(pm);
   ctl_rev = 1;
   ctl_source = CTL_SRC_STARTUP;
   ctl_state = CTL_STATE_NONE;
   ctl_seq = 0;
   ctl_err = 0;
   ctl_err_id = 0;
   ctl_mask_named = 0;
   ctl_mask_coupled = 0;
   ctl_first_id = 0;
   ctl_last_ms = 0;
   ctl_settle_ms = 0;
   ctl_life_ms = 0;
   ctl_token = 0;
   ctl_next_token = 0;
   ctl_staged_mask = 0;
   ctl_pend_mask = 0;
   ctl_pend_expected_rev = 0;
   for (i = 1; i <= 13; i++) {
      ctl_staged_vals[i] = 0;
      ctl_pend_vals[i] = 0;
      if (i <= 12)
         ctl_snap[i] = ctl_current_value((unsigned char)i);
   }
   ctl_build_caps_locked();
   CAP_UNLOCK(pm);
}

void Ctl_Track(unsigned char source)
{
   unsigned short i, v;
   unsigned char diff = 0;
   unsigned long pm;

   for (i = 1; i <= 12; i++) {
      v = ctl_current_value((unsigned char)i);
      if (v != ctl_snap[i]) {
         diff = 1;
         break;
      }
   }
   if (!diff)
      return;
   CAP_LOCK(pm);
   for (i = 1; i <= 12; i++)
      ctl_snap[i] = ctl_current_value((unsigned char)i);
   if (ctl_rev == 0xFFFF)
      ctl_rev = 1;
   else
      ctl_rev = (unsigned short)(ctl_rev + 1);
   ctl_source = source;
   CAP_UNLOCK(pm);
}

void Ctl_Tick(void)
{
   unsigned long pm;

   /* Runs every ms inside TIM3 and delays the scan stop by its length. */
   if ((ctl_life_ms | ctl_settle_ms) == 0)
      return;
   CAP_LOCK(pm);
   if (ctl_life_ms != 0)
      ctl_life_ms--;
   if (ctl_settle_ms != 0) {
      ctl_settle_ms--;
      if (ctl_settle_ms == 0)
         Cap_Gate(0);
   }
   CAP_UNLOCK(pm);
}

unsigned short Ctl_Usb_Request(unsigned char request, unsigned short value,
                               unsigned short index, unsigned short length,
                               const unsigned char **data)
{
   unsigned long pm;

   if (request == 0x55) {
      if ((value != 0) || (index != 0) || (length != 64))
         return 0;
      CAP_LOCK(pm);
      ctl_build_settings_locked();
      CAP_UNLOCK(pm);
      *data = ctl_set_buf;
      return 64;
   }
   if (request == 0x56) {
      if ((value != 0) || (index != 0) || (length != 64))
         return 0;
      CAP_LOCK(pm);
      if (!ctl_caps_ready)
         ctl_build_caps_locked();
      CAP_UNLOCK(pm);
      *data = ctl_caps_buf;
      return 64;
   }
   if (request == 0x57) {
      if (length != 16)
         return 0;
      CAP_LOCK(pm);
      ctl_stage_request_locked(value, index, ctl_ack57_buf);
      CAP_UNLOCK(pm);
      *data = ctl_ack57_buf;
      return 16;
   }
   if (request == 0x58) {
      if ((length != 16) || ((index & 0xFF) != 0))
         return 0;
      CAP_LOCK(pm);
      ctl_commit_request_locked(value, index, ctl_ack58_buf);
      CAP_UNLOCK(pm);
      *data = ctl_ack58_buf;
      return 16;
   }
   return 0;
}

void Ctl_Poll(void)
{
   unsigned short cur[14], res[14];
   unsigned short mask, rev_now;
   unsigned long pm, new_first;
   unsigned short i, action;
   unsigned short coupled;
   unsigned char err = 0, err_id = 0;
   unsigned char mode_named, probe_named, range_named;
   unsigned char v0_named, vt_named, vs_named, tp_named, run_named;
   unsigned char acq, do_settle, mode_trans, changed;

   Ctl_Track(CTL_SRC_DEVICE);

   /* One byte, and only this function ends the pending state: no lock here,
      it would delay the scan stop on every pass of the main loop. */
   if (ctl_state != CTL_STATE_PENDING)
      return;

   CAP_LOCK(pm);
   mask = ctl_pend_mask;
   rev_now = ctl_rev;
   for (i = 1; i <= 12; i++) {
      cur[i] = Item_Index[ctl_item_map[i - 1]];
      res[i] = cur[i];
   }
   cur[13] = 0;
   res[13] = 0;
   CAP_UNLOCK(pm);
   for (i = 1; i <= 12; i++) {
      if (mask & (1U << i))
         res[i] = ctl_pend_vals[i];
   }
   action = (mask & (1U << 13)) ? ctl_pend_vals[13] : 0;

   /* 1. expected revision */
   if ((ctl_pend_expected_rev != 0) && (ctl_pend_expected_rev != rev_now)) {
      err = CTL_ERR_REVISION;
      err_id = 0;
      goto reject;
   }

   /* 2. FIT must be left by naming mode or arming */
   if ((cur[1] == 4) && !(mask & (1U << 1)) && (action != 1)) {
      err = CTL_ERR_FIT;
      err_id = 0;
      goto reject;
   }

   /* 3. probe and range coupling and limits */
   probe_named = (mask & (1U << 8)) ? 1 : 0;
   range_named = (mask & (1U << 2)) ? 1 : 0;
   if (probe_named && !range_named && (res[8] != cur[8])) {
      int r = (int)cur[2] + (res[8] ? 9 : -9);
      int lo = res[8] ? 10 : 0;
      int hi = res[8] ? 18 : 9;
      if (r < lo) r = lo;
      if (r > hi) r = hi;
      res[2] = (unsigned short)r;
   }
   if (res[8] == 0) {
      if (res[2] > 9) {
         err = CTL_ERR_VALUE;
         err_id = 2;
         goto reject;
      }
   } else {
      if ((res[2] < 10) || (res[2] > 18)) {
         err = CTL_ERR_VALUE;
         err_id = 2;
         goto reject;
      }
   }

   /* 4. mode and time base coupling and limits */
   mode_named = (mask & (1U << 1)) ? 1 : 0;
   if (mode_named) {
      if (((res[1] == 0) && (res[3] >= 15)) ||
          ((res[1] == 3) && (res[3] < 15))) {
         err = CTL_ERR_VALUE;
         err_id = 1;
         goto reject;
      }
   } else {
      if ((res[1] == 0) && (res[3] >= 15))
         res[1] = 3;
      else if ((res[1] == 3) && (res[3] < 15))
         res[1] = 0;
   }

   /* 5. action */
   if (action == 1) {
      if (mode_named && (res[1] != 2)) {
         err = CTL_ERR_VALUE;
         err_id = 13;
         goto reject;
      }
      if ((mask & (1U << 9)) && (res[9] == 1)) {
         err = CTL_ERR_VALUE;
         err_id = 13;
         goto reject;
      }
      res[1] = 2;
      res[9] = 0;
   } else if (action == 2) {
      if ((mask & (1U << 9)) && (res[9] == 1)) {
         err = CTL_ERR_VALUE;
         err_id = 13;
         goto reject;
      }
      res[9] = 0;
   }

   /* 6. ground, trigger level and trigger sensitivity */
   v0_named = (mask & (1U << 4)) ? 1 : 0;
   vt_named = (mask & (1U << 5)) ? 1 : 0;
   vs_named = (mask & (1U << 6)) ? 1 : 0;
   if (v0_named && !vt_named) {
      int d = (int)res[4] - (int)cur[4];
      int vt = (int)cur[5] + d;
      int lo = 21 + (int)res[6];
      int hi = 218 - (int)res[6];
      if (vt < lo) vt = lo;
      if (vt > hi) vt = hi;
      res[5] = (unsigned short)vt;
   }
   {
      int lo = 21 + (int)res[6];
      int hi = 218 - (int)res[6];
      if (vt_named) {
         if (((int)res[5] < lo) || ((int)res[5] > hi)) {
            err = CTL_ERR_VALUE;
            err_id = 5;
            goto reject;
         }
      } else if (vs_named) {
         if (((int)res[5] < lo) || ((int)res[5] > hi)) {
            err = CTL_ERR_VALUE;
            err_id = 6;
            goto reject;
         }
      }
   }

   /* 7. trigger position */
   tp_named = (mask & (1U << 10)) ? 1 : 0;
   if (!tp_named && ((res[3] != cur[3]) || (res[2] != cur[2])))
      res[10] = BUFFER_SIZE;
   if (tp_named) {
      unsigned short k = Ks[res[3]];
      int lim = ((k > 3050) ? 3050 : k) / 25 * 25;
      if (((int)res[10] < ((int)BUFFER_SIZE - lim)) ||
          ((int)res[10] > ((int)BUFFER_SIZE + lim))) {
         err = CTL_ERR_VALUE;
         err_id = 10;
         goto reject;
      }
   }

   /* 8. mode change without run names RUN */
   run_named = (mask & (1U << 9)) ? 1 : 0;
   if ((res[1] != cur[1]) && !run_named)
      res[9] = 0;

   coupled = 0;
   changed = 0;
   for (i = 1; i <= 12; i++) {
      if (res[i] != cur[i]) {
         changed = 1;
         if (!(mask & (1U << i)))
            coupled = (unsigned short)(coupled | (1U << i));
      }
   }
   acq = 0;
   for (i = 1; i <= 8; i++) {
      if (res[i] != cur[i])
         acq = 1;
   }
   if ((cur[9] == 1) && (res[9] == 0))
      acq = 1;
   if (mask & (1U << 13))
      acq = 1;
   do_settle = ((res[2] != cur[2]) || (res[4] != cur[4]) ||
                (res[8] != cur[8])) ? 1 : 0;
   mode_trans = ((res[1] != cur[1]) &&
                 ((cur[1] == 3) || (res[1] == 3))) ? 1 : 0;

   /* (a) erase old marks and lines */
   if (res[4] != cur[4])
      Draw_Vi_Mark(Item_Index[V0], ERASE, WAV_COLOR);
   if ((res[4] != cur[4]) || (res[5] != cur[5]) || (res[6] != cur[6]))
      Erase_Sensitivity();
   if ((res[10] != cur[10]) || (res[3] != cur[3]) || (res[2] != cur[2])) {
      Draw_Ti_Line(Tp, ERASE, CH2_COLOR);
      Draw_Ti_Mark(Tp, ERASE, CH2_COLOR);
   }

   /* (b) acquisition change: stop, discard READY and clear the hold */
   if (acq) {
      Stop_Wave();
      Cap_Discard_Ready();
      new_first = Cap_Current_Id() + 1;
      if ((new_first & 0xFFFFUL) == 0)
         new_first++;
   } else {
      new_first = ctl_first_id;
   }
   if (mode_trans) {
      t0_scan = 0;
      Sync = 0;
      Refresh_Counter = 0;
   }

   /* (c) write Item_Index */
   for (i = 1; i <= 12; i++) {
      if (res[i] != cur[i])
         Item_Index[ctl_item_map[i - 1]] = res[i];
   }
   if ((res[10] != cur[10]) && tp_named)
      Hide_Index[TP] = 0;
   Ctl_Track(CTL_SRC_REMOTE);

   /* (d) update flags and display/hardware */
   if (changed) {
      for (i = 1; i <= 12; i++) {
         if (res[i] != cur[i])
            ctl_set_update((unsigned char)i);
      }
      if ((res[2] != cur[2]) || (res[8] != cur[8])) {
         Update[TRIG_LEVEL] = 1;
         Update[V1_CURSOR] = 1;
      }
      if (res[4] != cur[4]) {
         Update[TRIG_LEVEL] = 1;
         Update[V1_CURSOR] = 1;
      }
      if (res[3] != cur[3])
         Update[DELTA_T] = 1;
      Update[CURSORS] = 1;
      /* Redraw only a wave that exists. While RUN waits for its first start
         (after Stop_Wave, settling, recovery pause) a redraw would process the
         old buffer as a finished scan, and SING would end in HOLD unmeasured. */
      if ((res[10] != cur[10]) && tp_named && !acq &&
          ((Item_Index[RUNNING_STATUS] != RUN) || (ScanMode != 0) || (Sync > 1)))
         Redraw_Wave();
      Update_Item();
   }
   if (do_settle) {
      CAP_LOCK(pm);
      ctl_settle_ms = CTL_SETTLE_MS;
      CAP_UNLOCK(pm);
      Cap_Gate(1);
   }

   /* (e) state applied */
   CAP_LOCK(pm);
   if (acq)
      ctl_first_id = new_first;
   ctl_mask_named = mask;
   ctl_mask_coupled = coupled;
   ctl_last_ms = Rec_Uptime_ms;
   ctl_err = 0;
   ctl_err_id = 0;
   ctl_state = CTL_STATE_APPLIED;
   CAP_UNLOCK(pm);
   return;

reject:
   CAP_LOCK(pm);
   ctl_err = err;
   ctl_err_id = err_id;
   ctl_state = CTL_STATE_REJECTED;
   CAP_UNLOCK(pm);
}
/******************************** END OF FILE *********************************/
