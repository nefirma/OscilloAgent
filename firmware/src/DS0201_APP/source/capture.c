/*******************************************************************************
 File name  : capture.c
 Description: USB capture protocol state, metadata and CRC
 *******************************************************************************/
#include "Function.h"
#include "Menu.h"
#include "capture.h"
#include "control.h"
#include "stm32f10x_lib.h"
#include "HW_V1_Config.h"
#include "Files.h"
#include "stack_diag.h"

#define RCC_CFGR (*(volatile unsigned long *)0x40021004UL)

#define CAP_STATE_NONE      0
#define CAP_STATE_SAMPLING  1
#define CAP_STATE_READY     2

#define CAP_FLAG_CHANGED    0x00000001UL
#define CAP_FLAG_CONTINUITY 0x00000002UL
#define CAP_FLAG_LATE_TRIG  0x00000004UL
#define CAP_FLAG_USB_REQ    0x00000008UL
#define CAP_FLAG_SHORT      0x00000010UL

extern unsigned short t0, tp_to_abs;

typedef struct {
   unsigned long  rcc_cfgr;      /* 32 */
   unsigned short tim1_psc;      /* 36 */
   unsigned short tim1_arr;      /* 38 */
   unsigned short tim1_ccr1;     /* 40 */
   unsigned short tim1_cr1;      /* 42 */
   unsigned long  adc1_cr1;      /* 44 */
   unsigned long  adc1_cr2;      /* 48 */
   unsigned long  adc1_smpr1;    /* 52 */
   unsigned long  adc1_smpr2;    /* 56 */
   unsigned long  adc1_sqr1;     /* 60 */
   unsigned long  adc1_sqr3;     /* 64 */
   unsigned short range_sw;      /* 68 */
   unsigned short tim2_ccr4;     /* 70 */
   unsigned short tim2_arr;      /* 72 */
   unsigned short v0;            /* 74 */
   unsigned short vt;            /* 76 */
   unsigned short vs;            /* 78 */
   unsigned short km;            /* 80 */
   unsigned short y_posm;        /* 82 */
   short          y_posn;        /* 84 */
   unsigned short cal_offset;    /* 86 */
   unsigned short cal_range;     /* 88 */
   unsigned char  timebase;      /* 90 */
   unsigned char  voltage;       /* 91 */
   unsigned char  attenuator;    /* 92 */
   unsigned char  sync_mode;     /* 93 */
   unsigned char  trig_slope;    /* 94 */
   unsigned char  cal_source;    /* 95 */
   unsigned long  uv_per_pixel;  /* 96 */
   unsigned long  ns_per_pixel;  /* 100 */
   short          th1;           /* 104 */
   short          th2;           /* 106 */
} Cap_Settings;

typedef struct {
   char           magic[4];      /* 0 */
   unsigned short version;       /* 4 */
   unsigned short size;          /* 6 */
   unsigned long  id;            /* 8 */
   unsigned long  data_crc;      /* 12 */
   unsigned short buffer_size;   /* 16 */
   unsigned short valid;         /* 18 */
   unsigned short first_index;   /* 20 */
   unsigned short trig_pos;      /* 22 */
   unsigned short segment_size;  /* 24 */
   unsigned char  bits;          /* 26 */
   unsigned char  trig_kind;     /* 27 */
   unsigned long  flags;         /* 28 */
   Cap_Settings   settings;      /* 32 */
   unsigned long  dma_ccr1;      /* 108 */
   unsigned short dma_cndtr1;    /* 112 */
   unsigned short usb_requests;  /* 114 */
   unsigned short trig_pos_menu; /* 116 */
   unsigned char  running_status;/* 118 */
   unsigned char  clock_check;   /* 119 */
   long           clock_excess;  /* 120 */
   unsigned long  crc;           /* 124 */
} Cap_Header;

typedef struct {
   char           magic[4];      /* 0 */
   unsigned short version;       /* 4 */
   unsigned short size;          /* 6 */
   char           firmware[16];  /* 8 */
   unsigned long  app_sig;       /* 24 */
   unsigned long  lib_sig;       /* 28 */
   unsigned short header_size;   /* 32 */
   unsigned short buffer_size;   /* 34 */
   unsigned short block_size;    /* 36 */
   unsigned short blocks;        /* 38 */
   unsigned char  readonly;      /* 40 */
   unsigned char  reserved[23];  /* 41 */
} Cap_Info;

typedef struct {
   char           magic[4];      /* 0 */
   unsigned short version;       /* 4 */
   unsigned char  state;         /* 6 */
   unsigned char  scanmode;      /* 7 */
   unsigned long  id;            /* 8 */
   unsigned char  running_status;/* 12 */
   unsigned char  sync_mode;     /* 13 */
   unsigned char  timebase;      /* 14 */
   unsigned char  voltage;       /* 15 */
   unsigned short hold;          /* 16 */
   unsigned short dma_remaining; /* 18 */
   unsigned short stack_free;    /* 20 */
   unsigned char  stack_state;   /* 22 */
   unsigned char  segment;       /* 23 */
   unsigned short dma_errors;    /* 24 */
   unsigned short scan_stalls;   /* 26 */
   unsigned long  zero;          /* 28 */
} Cap_Status;

typedef char cap_settings_size_check[(sizeof(Cap_Settings) == 76) ? 1 : -1];
typedef char cap_header_size_check[(sizeof(Cap_Header) == 128) ? 1 : -1];
typedef char cap_info_size_check[(sizeof(Cap_Info) == 64) ? 1 : -1];
typedef char cap_status_size_check[(sizeof(Cap_Status) == 32) ? 1 : -1];
typedef char cap_settings_off_check[(__builtin_offsetof(Cap_Header, settings) == 32) ? 1 : -1];
typedef char cap_header_crc_off_check[(__builtin_offsetof(Cap_Header, crc) == 124) ? 1 : -1];
typedef char cap_header_clock_off_check[(__builtin_offsetof(Cap_Header, clock_excess) == 120) ? 1 : -1];
typedef char cap_status_stalls_off_check[(__builtin_offsetof(Cap_Status, scan_stalls) == 26) ? 1 : -1];

#if READONLY_CONFIG
#define CAP_READONLY_FLAG 1
#else
#define CAP_READONLY_FLAG 0
#endif

static const Cap_Info cap_info = {
   {'S', 'C', 'L', 'P'},
   1, 64,
   SCOPELAB_VERSION,
   APP_SIGNATURE, LIB_SIGNATURE,
   128, 3072, 1024, 6, CAP_READONLY_FLAG,
   {0}
};

static Cap_Header cap_hdr;
static Cap_Status cap_status;
static unsigned char cap_diag[128];

static volatile unsigned char cap_state;
static volatile unsigned short cap_hold;
static volatile unsigned long cap_id;
static volatile unsigned short cap_usb_requests;
static unsigned char cap_trigger_kind;
static unsigned long cap_flags;
static volatile unsigned char cap_gate;

static void cap_set_magic(char *p, char a, char b, char c, char d)
{
   p[0] = a;
   p[1] = b;
   p[2] = c;
   p[3] = d;
}

static unsigned long cap_crc32(const volatile unsigned char *p, unsigned short len)
{
   static const unsigned long table[16] = {
      0x00000000UL, 0x1DB71064UL, 0x3B6E20C8UL, 0x26D930ACUL,
      0x76DC4190UL, 0x6B6B51F4UL, 0x4DB26158UL, 0x5005713CUL,
      0xEDB88320UL, 0xF00F9344UL, 0xD6D6A3E8UL, 0xCB61B38CUL,
      0x9B64C2B0UL, 0x86D3D2D4UL, 0xA00AE278UL, 0xBDBDF21CUL
   };
   unsigned long crc = 0xFFFFFFFFUL;
   unsigned short i;
   unsigned char b;

   for (i = 0; i < len; i++) {
      b = p[i];
      crc ^= b;
      crc = (crc >> 4) ^ table[crc & 0x0FUL];
      crc = (crc >> 4) ^ table[crc & 0x0FUL];
   }
   return crc ^ 0xFFFFFFFFUL;
}

static unsigned short cap_range_switches(void)
{
   unsigned short r = 0;

   if (GPIOB_ODR & 0x0001) r |= 1;
   if (GPIOC_ODR & 0x0020) r |= 2;
   if (GPIOC_ODR & 0x0010) r |= 4;
   if (GPIOB_ODR & 0x0002) r |= 8;
   return r;
}

static unsigned char cap_cal_source(void)
{
#if READONLY_CONFIG
   if ((Item_Index[CALIBRATE_OFFSET] == 100) && (Item_Index[CALIBRATE_RANGE] == 100))
      return 0;
   return 1;
#else
   return 2;
#endif
}

static short cap_threshold(int sig)
{
   int v = SigToAdc(sig);

   if (v > 32767) v = 32767;
   if (v < -32768) v = -32768;
   return (short)v;
}

static void cap_record_settings(Cap_Settings *s)
{
   s->rcc_cfgr = RCC_CFGR;
   s->tim1_psc = (unsigned short)TIM1_PSC;
   s->tim1_arr = (unsigned short)TIM1_ARR;
   s->tim1_ccr1 = (unsigned short)TIM1_CCR1;
   s->tim1_cr1 = (unsigned short)TIM1_CR1;
   s->adc1_cr1 = ADC1_CR1;
   s->adc1_cr2 = ADC1_CR2;
   s->adc1_smpr1 = ADC1_SMPR1;
   s->adc1_smpr2 = ADC1_SMPR2;
   s->adc1_sqr1 = ADC1_SQR1;
   s->adc1_sqr3 = ADC1_SQR3;
   s->range_sw = cap_range_switches();
   s->tim2_ccr4 = (unsigned short)TIM2_CCR4;
   s->tim2_arr = (unsigned short)TIM2_ARR;
   s->v0 = Item_Index[V0];
   s->vt = Item_Index[VT];
   s->vs = Item_Index[VS];
   s->km = Km[Item_Index[Y_SENSITIVITY]];
   s->y_posm = Y_POSm[Item_Index[Y_SENSITIVITY]];
   s->y_posn = Y_POSn[Item_Index[Y_SENSITIVITY]];
   s->cal_offset = Item_Index[CALIBRATE_OFFSET];
   s->cal_range = Item_Index[CALIBRATE_RANGE];
   s->timebase = (unsigned char)Item_Index[X_SENSITIVITY];
   s->voltage = (unsigned char)Item_Index[Y_SENSITIVITY];
   s->attenuator = (unsigned char)Item_Index[INPUT_ATTENUATOR];
   s->sync_mode = (unsigned char)Item_Index[SYNC_MODE];
   s->trig_slope = (unsigned char)Item_Index[TRIG_SLOPE];
   s->cal_source = cap_cal_source();
   s->uv_per_pixel = V_Scale[Item_Index[Y_SENSITIVITY]];
   s->ns_per_pixel = T_Scale[Item_Index[X_SENSITIVITY]];
   s->th1 = cap_threshold((int)Item_Index[VT] - (int)Item_Index[TRIG_SENSITIVITY]);
   s->th2 = cap_threshold((int)Item_Index[VT] + (int)Item_Index[TRIG_SENSITIVITY]);
}

static unsigned char cap_settings_changed(void)
{
   Cap_Settings *s = &cap_hdr.settings;

   if (s->rcc_cfgr != RCC_CFGR) return 1;
   if (s->tim1_psc != (unsigned short)TIM1_PSC) return 1;
   if (s->tim1_arr != (unsigned short)TIM1_ARR) return 1;
   if (s->tim1_ccr1 != (unsigned short)TIM1_CCR1) return 1;
   if (s->tim1_cr1 != (unsigned short)TIM1_CR1) return 1;
   if (s->adc1_cr1 != ADC1_CR1) return 1;
   if (s->adc1_cr2 != ADC1_CR2) return 1;
   if (s->adc1_smpr1 != ADC1_SMPR1) return 1;
   if (s->adc1_smpr2 != ADC1_SMPR2) return 1;
   if (s->adc1_sqr1 != ADC1_SQR1) return 1;
   if (s->adc1_sqr3 != ADC1_SQR3) return 1;
   if (s->range_sw != cap_range_switches()) return 1;
   if (s->tim2_ccr4 != (unsigned short)TIM2_CCR4) return 1;
   if (s->tim2_arr != (unsigned short)TIM2_ARR) return 1;
   if (s->v0 != Item_Index[V0]) return 1;
   if (s->vt != Item_Index[VT]) return 1;
   if (s->vs != Item_Index[VS]) return 1;
   if (s->km != Km[Item_Index[Y_SENSITIVITY]]) return 1;
   if (s->y_posm != Y_POSm[Item_Index[Y_SENSITIVITY]]) return 1;
   if (s->y_posn != Y_POSn[Item_Index[Y_SENSITIVITY]]) return 1;
   if (s->cal_offset != Item_Index[CALIBRATE_OFFSET]) return 1;
   if (s->cal_range != Item_Index[CALIBRATE_RANGE]) return 1;
   if (s->timebase != (unsigned char)Item_Index[X_SENSITIVITY]) return 1;
   if (s->voltage != (unsigned char)Item_Index[Y_SENSITIVITY]) return 1;
   if (s->attenuator != (unsigned char)Item_Index[INPUT_ATTENUATOR]) return 1;
   if (s->sync_mode != (unsigned char)Item_Index[SYNC_MODE]) return 1;
   if (s->trig_slope != (unsigned char)Item_Index[TRIG_SLOPE]) return 1;
   if (s->cal_source != cap_cal_source()) return 1;
   if (s->uv_per_pixel != V_Scale[Item_Index[Y_SENSITIVITY]]) return 1;
   if (s->ns_per_pixel != T_Scale[Item_Index[X_SENSITIVITY]]) return 1;
   if (s->th1 != cap_threshold((int)Item_Index[VT] - (int)Item_Index[TRIG_SENSITIVITY])) return 1;
   if (s->th2 != cap_threshold((int)Item_Index[VT] + (int)Item_Index[TRIG_SENSITIVITY])) return 1;
   return 0;
}

unsigned long Cap_Current_Id(void)
{
   return cap_id;
}

unsigned long Cap_Crc32(const volatile unsigned char *p, unsigned short len)
{
   return cap_crc32(p, len);
}

void Cap_Discard_Ready(void)
{
   unsigned long primask;

   CAP_LOCK(primask);
   if (cap_state == CAP_STATE_READY)
      cap_state = CAP_STATE_NONE;
   cap_hold = 0;
   CAP_UNLOCK(primask);
}

void Cap_Gate(unsigned char on)
{
   unsigned long primask;

   CAP_LOCK(primask);
   cap_gate = on;
   CAP_UNLOCK(primask);
}

unsigned char Cap_Try_Start(void)
{
   unsigned long primask;

   CAP_LOCK(primask);
   if (cap_gate) {
      CAP_UNLOCK(primask);
      return 0;
   }
   if ((cap_hold != 0) && (cap_state == CAP_STATE_READY)) {
      CAP_UNLOCK(primask);
      return 0;
   }
   cap_state = CAP_STATE_SAMPLING;
   cap_id++;
   if ((cap_id & 0xFFFFUL) == 0)
      cap_id++;
   cap_trigger_kind = 0;
   cap_flags = 0;
   cap_usb_requests = 0;
   CAP_UNLOCK(primask);

   cap_record_settings(&cap_hdr.settings);
   return 1;
}

void Cap_Trigger(unsigned char kind)
{
   if (cap_state != CAP_STATE_SAMPLING)
      return;

   cap_trigger_kind = kind;
}

void Cap_Complete(void)
{
   unsigned long primask;
   unsigned short valid, first, trig;

   if (cap_state != CAP_STATE_SAMPLING)
      return;

   if (Scan_Error != 0) {
      cap_state = CAP_STATE_NONE;
      return;
   }

   if ((ScanMode != 0) || (DMA_CNDTR1 != 0)) {
      cap_state = CAP_STATE_NONE;
      return;
   }

   if (cap_settings_changed())
      cap_flags |= CAP_FLAG_CHANGED;

   Stack_Check();

   valid = Scan_Valid;
   first = tp_to_abs;
   trig = t0;
   if (valid < 3072)
      cap_flags |= CAP_FLAG_SHORT;
   if (Scan_Late)
      cap_flags |= CAP_FLAG_LATE_TRIG;
   if (valid == 0) {
      cap_state = CAP_STATE_NONE;
      return;
   }

   cap_set_magic(cap_hdr.magic, 'S', 'C', 'A', 'P');
   cap_hdr.version = 1;
   cap_hdr.size = 128;
   cap_hdr.id = cap_id;
   cap_hdr.buffer_size = 3072;
   cap_hdr.valid = valid;
   cap_hdr.first_index = first;
   cap_hdr.trig_pos = trig;
   cap_hdr.segment_size = 1024;
   cap_hdr.bits = 12;
   cap_hdr.trig_kind = cap_trigger_kind;
   cap_hdr.flags = cap_flags;
   cap_hdr.dma_ccr1 = DMA_CCR1;
   cap_hdr.dma_cndtr1 = (unsigned short)DMA_CNDTR1;
   cap_hdr.trig_pos_menu = Item_Index[TP];
   cap_hdr.running_status = (unsigned char)Item_Index[RUNNING_STATUS];
   cap_hdr.clock_check = Scan_Clock_Check;
   cap_hdr.clock_excess = Scan_Clock_Excess;
   cap_hdr.data_crc = cap_crc32((const volatile unsigned char *)Scan_Buffer, 6144);

   CAP_LOCK(primask);
   if (Scan_Error != 0) {
      cap_state = CAP_STATE_NONE;
      CAP_UNLOCK(primask);
      return;
   }
   if (cap_usb_requests != 0)
      cap_flags |= CAP_FLAG_USB_REQ;
   cap_hdr.flags = cap_flags;
   cap_hdr.usb_requests = cap_usb_requests;
   cap_hdr.crc = cap_crc32((const volatile unsigned char *)&cap_hdr, 124);
   __asm volatile ("" : : : "memory");
   cap_state = CAP_STATE_READY;
   CAP_UNLOCK(primask);
}

void Cap_Abort(void)
{
   if (cap_state == CAP_STATE_SAMPLING)
      cap_state = CAP_STATE_NONE;
}

void Cap_Tick(void)
{
   if (cap_hold != 0)
      cap_hold--;
}

static void cap_build_status(void)
{
   cap_set_magic(cap_status.magic, 'S', 'C', 'S', 'T');
   cap_status.version = 1;
   cap_status.state = cap_state;
   cap_status.scanmode = ScanMode;
   cap_status.id = cap_id;
   cap_status.running_status = (unsigned char)Item_Index[RUNNING_STATUS];
   cap_status.sync_mode = (unsigned char)Item_Index[SYNC_MODE];
   cap_status.timebase = (unsigned char)Item_Index[X_SENSITIVITY];
   cap_status.voltage = (unsigned char)Item_Index[Y_SENSITIVITY];
   cap_status.hold = cap_hold;
   cap_status.dma_remaining = (unsigned short)DMA_CNDTR1;
   cap_status.stack_free = Stack_Min_Free;
   cap_status.stack_state = Stack_State;
   cap_status.segment = GetScanPos() / SEGMENT_SIZE;
   cap_status.dma_errors = Scan_Dma_Errors;
   cap_status.scan_stalls = Scan_Stalls;
   cap_status.zero = 0;
}

unsigned short Cap_Usb_Request(unsigned char request, unsigned short value,
                               unsigned short index, unsigned short length,
                               const unsigned char **data)
{
   unsigned char st;
   unsigned long crc;

   if (request == 0x54) {
      if ((value == 0) && (length == 128) && ((index == 0) || (index == 1))) {
         Diag_Build((unsigned char)index, cap_diag);
         crc = cap_crc32((const volatile unsigned char *)cap_diag, 124);
         cap_diag[124] = (unsigned char)crc;
         cap_diag[125] = (unsigned char)(crc >> 8);
         cap_diag[126] = (unsigned char)(crc >> 16);
         cap_diag[127] = (unsigned char)(crc >> 24);
         *data = cap_diag;
         return 128;
      }
      return 0;
   }
   if (request == 0x51) {
      if ((value == 0) && (index == 0) && (length == 64)) {
         *data = (const unsigned char *)&cap_info;
         return 64;
      }
      return 0;
   }
   if (request == 0x52) {
      if ((value == 0) && (index == 0) && (length == 32)) {
         cap_build_status();
         *data = (const unsigned char *)&cap_status;
         return 32;
      }
      return 0;
   }
   if ((request >= 0x55) && (request <= 0x58))
      return Ctl_Usb_Request(request, value, index, length, data);
   if (request == 0x53) {
      cap_hold = 1000;
      if (cap_state == CAP_STATE_SAMPLING) {
         if (cap_usb_requests != 0xFFFF)
            cap_usb_requests++;
      }
      st = cap_state;
      if ((st == CAP_STATE_READY) && (index == 0) && (length == 128) &&
          ((value == 0) || (value == (unsigned short)cap_id))) {
         *data = (const unsigned char *)&cap_hdr;
         return 128;
      }
      if ((st == CAP_STATE_READY) && (length == 1024) &&
          (value != 0) && (value == (unsigned short)cap_id) &&
          (index >= 1) && (index <= 6)) {
         *data = (const unsigned char *)Scan_Buffer + (index - 1) * 1024;
         return 1024;
      }
      return 0;
   }
   return 0;
}
/******************************** END OF FILE *********************************/
