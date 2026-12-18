# OscilloAgent USB capture protocol, version 1

Read-only access to the last complete ADC capture. All integers are little-endian.

## Transport

Vendor control transfers on endpoint 0 of the existing mass-storage device (0483:5720).
Descriptors and the bulk endpoints of the mass-storage interface are unchanged, so the
SD card reader keeps working and the host kernel driver stays attached.

`bmRequestType` is always 0xC0 (device to host, vendor, device). Every request needs the exact
`wLength` shown. Anything else is answered with STALL.

| bRequest | Name | wValue | wIndex | wLength |
|---|---|---|---|---|
| 0x51 | INFO | 0 | 0 | 64 |
| 0x52 | STATUS | 0 | 0 | 32 |
| 0x53 | GET_CAPTURE, header | 0 or id16 | 0 | 128 |
| 0x53 | GET_CAPTURE, data block n = 1..6 | id16 | n | 1024 |
| 0x54 | DIAG, first episode since power-on | 0 | 0 | 128 |
| 0x54 | DIAG, latest episode | 0 | 1 | 128 |
| 0x55 | SETTINGS | 0 | 0 | 64 |
| 0x56 | CAPS | 0 | 0 | 64 |
| 0x57 | STAGE (token, id) | value | (token<<8) \| id | 16 |
| 0x58 | COMMIT (token) | staged mask | token<<8 | 16 |

`id16` is the low half of the capture ID and is never 0. A data request for another capture, or when
no capture is ready, gets STALL. Block n holds bytes (n-1)*1024 .. n*1024-1 of `Scan_Buffer`: 3072
unsigned 16-bit words in **physical** buffer order, exactly as written by the DMA.

## Consistency

* A capture becomes READY only after the DMA has stopped by itself (remaining count 0) and the
  metadata and CRC have been stored.
* Every GET_CAPTURE request, also a refused one, (re)starts a 1000 ms hold. While the hold runs and a
  capture is READY the firmware does not start a new one. In HOLD nothing restarts anyway.
  To wait for a later capture ID, poll GET_STATUS: polling GET_CAPTURE keeps the old capture held.
* The host checks the header CRC, the data CRC, and reads the header again at the end: the capture ID
  must be the same. If one check fails the whole read is repeated.
* Refused header request: wait at least 200 ms before the next one. Firmware 0.2.0: requests during
  sampling delay the DMA interrupt and can add a gap. Firmware 0.3.0: capture requests during
  sampling cannot cause gaps. In both versions requests are counted in `usb_requests` and flag
  bit 3 is informational.

## INFO, 64 bytes

| Offset | Type | Field |
|---|---|---|
| 0 | char[4] | "SCLP" |
| 4 | u16 | protocol version = 1 |
| 6 | u16 | 64 |
| 8 | char[16] | firmware version, zero padded |
| 24 | u32 | APP signature |
| 28 | u32 | LIB signature |
| 32 | u16 | capture header size = 128 |
| 34 | u16 | buffer size in samples = 3072 |
| 36 | u16 | block size in bytes = 1024 |
| 38 | u16 | number of data blocks = 6 |
| 40 | u8 | 1 = READONLY_CONFIG build |
| 41 | u8[23] | 0 |

## STATUS, 32 bytes

| Offset | Type | Field |
|---|---|---|
| 0 | char[4] | "SCST" |
| 4 | u16 | protocol version |
| 6 | u8 | capture state: 0 none, 1 sampling, 2 ready |
| 7 | u8 | ScanMode: 0 idle, 1 pre-fetch, 2 trigger search, 3 post-fetch |
| 8 | u32 | capture ID (of the running or ready capture) |
| 12 | u8 | 0 run, 1 hold |
| 13 | u8 | sync mode: 0 AUTO, 1 NORM, 2 SING, 3 SCAN, 4 FIT |
| 14 | u8 | time base index |
| 15 | u8 | voltage range index |
| 16 | u16 | remaining hold, ms |
| 18 | u16 | DMA remaining count (firmware 0.2.0); firmware 0.3.0: goes up to 3072 |
| 20 | u16 | stack bytes never used (valid if the next field is 0 or 1) |
| 22 | u8 | stack state: 0 ok, 1 low, 2 guard damaged, 3 unavailable |
| 23 | u8 | buffer segment being written = DMA position / 1024 (firmware 0.2.0 / 0.3.0) |
| 24 | u16 | DMA transfer errors since power-on (saturates, never cleared); firmware 0.2.0: 0 |
| 26 | u16 | scan stalls since power-on (saturates, never cleared); firmware 0.2.0: 0 |
| 28 | u32 | 0 |

STATUS notes: firmware 0.3.1 and later: fault counters count every fault, saturate, and
are never cleared, not even after a successful recovery. firmware 0.2.0 / 0.3.0: `dma_remaining` is the DMA CNDTR count; in 0.3.0 the
circular DMA count goes up to 3072, and `buffer_segment` is the DMA position divided by 1024.
Firmware 0.3.0: a nonzero `dma_errors` or `scan_stalls` means a scan failed and never became
READY; a growing counter while waiting for NOT_READY points to a DMA error or stall.

## Recovery episode (firmware 0.3.1 and later)

Constants: QUIET 1000 ms, WAIT2 100 ms, WAIT3 1000 ms.

* An episode opens with the first fault (Scan_Error set by Scan_Fail) while none is open.
* Fault n of the open episode gets level = min(n, 3):
  * level 1: ADC1 power cycle, next start at once;
  * level 2: full ADC1 reset through RCC, next start after WAIT2;
  * level 3 "persistent": full reset again, next start after WAIT3, the same for every
    further fault; on first entry the old waveform is erased from the screen.
* A calibration of ADC1 that does not finish (bounded wait, 100 us) is a fault of kind 3. ADC1
  is then switched off and no scan starts until a later calibration succeeds. The repeated
  calibrations are the recovery actions above and keep the same pauses: at most 4 attempts in the
  first second of an episode, then one per second. A time base change while a fault is pending
  only stores the new timing. Kind 3 does not change `dma_errors` and `scan_stalls`; it is counted
  in `episodes` and in the calibration timeouts.
* The episode closes when at least 1024 samples arrived in a scan since the last fault
  AND QUIET ms passed since the last fault. Outcome = level at that moment. A fault before
  closing belongs to the same episode, so repeated short recoveries cannot cause fast
  restarts.
* Upper bound: at most 3 starts in the first second of an episode, at most 1 per second
  later. No capture ID is used up while waiting. Waiting never blocks the main loop:
  keys, menu and USB keep working.
* HOLD: the recovery action is done, no start. SING stays armed.
* A manual time base change during an episode does not reset the level or the wait.

## DIAG, 128 bytes (firmware 0.3.1 and later)

Request 0x54 with wValue 0, wIndex 0 = first episode since power-on, wIndex 1 = latest
episode. Anything else is refused with STALL. It does not touch the capture hold and
changes nothing. Firmware 0.3.0 and older refuse 0x54.

| Offset | Type | Field |
|---|---|---|
| 0 | char[4] | "SCFD" |
| 4 | u16 | version = 1 |
| 6 | u16 | size = 128 |
| 8 | u16 | episodes (saturates) |
| 10 | u16 | episodes closed at level 1 |
| 12 | u16 | episodes closed at level 2 |
| 14 | u16 | episodes closed at level 3 |
| 16 | u16 | episodes that reached level 3 |
| 18 | u16 | starts made at level 3 |
| 20 | u16 | dma_errors (as STATUS, never cleared) |
| 22 | u16 | scan_stalls (as STATUS, never cleared) |
| 24 | u8 | level of the open episode, 0 = none open |
| 25 | u8 | record valid (0: bytes 26..121 are 0) |
| 26 | u8 | fault kind: 1 DMA transfer error / silent channel stop, 2 stall, 3 ADC1 calibration did not finish |
| 27 | u8 | outcome: 0 open, else level at closing |
| 28 | u32 | capture ID at the fault |
| 32 | u32 | ms since start of the APP |
| 36 | u8 | time base index |
| 37 | u8 | previous time base index (before the last Set_Base that changed the hardware) |
| 38 | u8 | ScanMode at the fault |
| 39 | u8 | place: 1 ADC_Start wait, 2 Scan_Check, 3 stop (Scan_Tick), 4 DMA interrupt, 5 ADC1 calibration |
| 40 | u32 | ms since the last Set_Base that changed the hardware |
| 44 | u32 | samples of the scan (passes*3072 + position) |
| 48 | u32 | scan period in CPU cycles |
| 52 | u16 | ADC1_SR first read |
| 54 | u16 | ADC1_SR second read |
| 56 | u32 | ADC1_CR1 |
| 60 | u32 | ADC1_CR2 |
| 64 | u32 | ADC1_SQR3 |
| 68 | u32 | DMA_ISR |
| 72 | u32 | DMA_CCR1 |
| 76 | u16 | DMA_CNDTR1 first read |
| 78 | u16 | DMA_CNDTR1 second read |
| 80 | u32 | DMA_CPAR1 |
| 84 | u32 | DMA_CMAR1 |
| 88 | u32 | RCC_CFGR |
| 92 | u32 | RCC_APB2ENR |
| 96 | u16 | RCC_AHBENR |
| 98 | u16 | RCC_APB2RSTR low half |
| 100 | u16 x10 | TIM1 CR1, SR, PSC, ARR, CCR1, CNT first, CNT second, CCER, CCMR1, BDTR |
| 120 | u16 | CPU cycles between first and second reads (>= 300) |
| 122 | u16 | ADC1 calibration timeouts since power-on (saturates, never cleared; live, also when no record is valid) |
| 124 | u32 | CRC-32 of bytes 0..123 |

The record is taken at the FIRST fault of the episode, before anything is changed.
Later faults of the episode do not overwrite it. ADC1_DR is never read for it. A record
is never torn: the answer is a copy made with interrupts masked, with its own CRC.

Meaning for the host:

* DMA_CNDTR1 unchanged in both reads and EOC (ADC1_SR bit 1) set in both reads: the ADC
  converts, the DMA does not fetch (`finding: dma_not_fetching`).
* DMA_CNDTR1 unchanged, EOC clear in both reads, and the fault is a stall (no sample for
  more than 2 scan periods) or the read gap is >= 2 * scan period: the ADC produces no
  conversions (`finding: adc_not_converting`). EOC stays set until ADC1_DR is read, so a
  conversion that the DMA did not fetch would be visible.
* Otherwise `finding: undetermined`.

## Capture header, 128 bytes

| Offset | Type | Field |
|---|---|---|
| 0 | char[4] | "SCAP" |
| 4 | u16 | protocol version |
| 6 | u16 | 128 |
| 8 | u32 | capture ID, counts started captures since power-on |
| 12 | u32 | CRC-32 of the 6144 data bytes |
| 16 | u16 | buffer size in samples = 3072 |
| 18 | u16 | valid samples: 0..3072; when smaller than 3072 flag bit 4 is set (firmware 0.2.0 / 0.3.0) |
| 20 | u16 | physical index of the oldest valid sample: firmware 0.2.0: 0, 1024 or 2048; firmware 0.3.0: any 0..3071 (when valid samples < 3072 it is 1 and flag bit 4 is set) |
| 22 | u16 | trigger position, chronological index (0 = oldest valid sample) |
| 24 | u16 | segment size = 1024 |
| 26 | u8 | significant bits per sample = 12 |
| 27 | u8 | trigger kind: 0 unknown, 1 edge found, 2 forced by AUTO timeout, 3 set by HOLD in SCAN mode |
| 28 | u32 | flags, see below |
| 32 | u32 | RCC_CFGR |
| 36 | u16 x4 | TIM1 PSC, ARR, CCR1, CR1 |
| 44 | u32 x6 | ADC1 CR1, CR2, SMPR1, SMPR2, SQR1, SQR3 |
| 68 | u16 | range switches: bit 0 A (PB0), 1 B (PC5), 2 C (PC4), 3 D (PB1) |
| 70 | u16 | TIM2 CCR4 (vertical offset PWM) |
| 72 | u16 | TIM2 ARR |
| 74 | u16 | V0, ground position, pixels |
| 76 | u16 | VT, trigger level, pixels |
| 78 | u16 | VS, trigger sensitivity, pixels |
| 80 | u16 | Km of the range |
| 82 | u16 | Y_POSm of the range |
| 84 | s16 | Y_POSn of the range |
| 86 | u16 | offset calibration, 100 = neutral |
| 88 | u16 | range calibration, 100 = neutral |
| 90 | u8 | time base index |
| 91 | u8 | voltage range index |
| 92 | u8 | attenuator: 0 x1, 1 x10 |
| 93 | u8 | sync mode |
| 94 | u8 | trigger slope: 0 rising, 1 falling |
| 95 | u8 | calibration source: 0 built-in defaults, 1 changed in the menu, 2 possibly loaded from flash or SD |
| 96 | u32 | microvolts per pixel |
| 100 | u32 | nanoseconds per pixel (screen label, not the sample period) |
| 104 | s16 | trigger threshold 1, ADC counts |
| 106 | s16 | trigger threshold 2, ADC counts |
| 108 | u32 | DMA CCR1 when the capture was stored |
| 112 | u16 | DMA CNDTR1 when the capture was stored, must be 0 |
| 114 | u16 | number of capture requests answered or refused while sampling |
| 116 | u16 | trigger position menu value, 3072 = centre |
| 118 | u8 | 0 run, 1 hold, when the capture was stored |
| 119 | u8 | clock check mode: 0 not measured, 1 fine (P <= 2880 CPU cycles), 2 coarse (P > 2880); firmware 0.2.0: 0 |
| 120 | i32 | clock check excess in CPU cycles (see below); firmware 0.2.0: 0 |
| 124 | u32 | CRC-32 of bytes 0..123 |

Offsets 32..107 are the acquisition settings, recorded when sampling starts and compared when it ends.
CRC-32 is the zlib one (reflected, 0xEDB88320, initial value and final XOR 0xFFFFFFFF).

Flags:

| Bit | Meaning |
|---|---|
| 0 | a setting changed while the capture ran, the header holds the values from its start |
| 1 | software re-arm gaps possible at segment boundaries: firmware 0.2.0 always sets it; firmware 0.3.0 clears it because DMA is circular in hardware. A clear bit does not prove that no sample was lost: the ADC has no overrun flag, so use the clock check fields |
| 2 | the trigger was found too late and its neighbourhood was overwritten: the trigger position is wrong |
| 3 | USB capture requests arrived while sampling: informational in firmware 0.2.0 / 0.3.0 (in 0.2.0 they can add a gap; in 0.3.0 they cannot) |
| 4 | fewer valid samples than the buffer size |

## Interpretation

* Chronological order: `sample[i] = buffer[(first_index + i) % 3072]`.
  Firmware 0.2.0: `first_index` is 0, 1024 or 2048. Firmware 0.3.0: `first_index` can be any value
  0..3071; if `valid_samples` < 3072 (flag bit 4), `first_index` is 1 and `valid_samples` can be any
  value up to 3072.
* Nominal sample period:
  * Firmware 0.2.0 / firmware 0.3.0 time bases with `ADC1_CR2` bit 1 (CONT) = 0: `(PSC + 1) * (ARR + 1)
    / f_TIM1`. f_TIM1 follows from RCC_CFGR and the 8 MHz crystal (72 MHz normally).
  * Firmware 0.3.0 time bases 0..4: the ADC runs in continuous mode (`ADC1_CR2` bit 1 = 1). The sample
    period is the conversion time `(sample_cycles + 12.5) / f_ADC`, not the TIM1 period; for example
    with ADC clock 12 MHz (RCC_CFGR prescaler /6) and 1.5 sample cycles: 14 / 12 MHz = 1166.667 ns.
    Firmware 0.3.0 other time bases have CONT = 0 and use the TIM1 period.
* Firmware 0.2.0: the DMA is re-armed by an interrupt after physical indices 1023 and 2047 and at the
  wrap 3071 -> 0. Samples may be missing there. The firmware does not measure this. Within a segment
  the DMA runs without software. Firmware 0.3.0: the DMA is circular in hardware; flag bit 1 is
  clear because the software re-arm is gone (capture requests during sampling cannot add a gap
  either), but this does not prove that no sample is missing: a conversion not fetched by DMA
  disappears without a flag.
* Firmware 0.3.0 clock check (header offsets 119/120). The sample period in CPU cycles P comes from
  the header registers (TIM1 and RCC for timer mode; ADC sample time and RCC for continuous mode).
  The measurement covers the whole scan since its start, including samples overwritten before the
  trigger. Fine mode (P <= 2880): `excess = (c1 - c0) - (n1 - 2) * P`, signed 32-bit; each lost
  sample adds P. Coarse mode (P > 2880): `excess = (c1 - c0) - n * P`; no loss lies between -2P
  and +P. A missing CYCCNT or a changed time base gives mode 0 (not measured).
* ADC counts fall when the input voltage rises. Estimate, not calibrated:
  `y = Km * (2048 - adc) / 4096 + 120 + (offset - 100)`, `y += (y - V0) * (range - 100) / 200`,
  `volts = (y - V0) * microvolts_per_pixel / 1e6`.
* No calibration source proves that the voltage scale is right for the individual device.
* Edge trigger: rising means a sample < threshold 2 after a sample > threshold 1; falling means a
  sample >= threshold 1 after a sample <= threshold 2. The host verifies this in the data.


## Remote control (firmware 0.4.0 and later)

Firmware before 0.4.0 answers STALL to requests 0x55..0x58. All four are 0xC0
IN requests; any other field value is answered with STALL. A write is an IN
request whose argument is wValue/wIndex and whose answer is an acknowledgement.
LIB passes only device-to-host control requests to the APP handler once per SETUP
in the USB interrupt. The interrupt only stores numbers; validation against the
live state and every hardware change happen in the main loop (`Ctl_Poll`). No
request takes an address, a register or a pointer.

Parameters (`id` = bit number in every mask):

| id | name | values | Item_Index |
|---|---|---|---|
| 1 | mode | 0 AUTO, 1 NORM, 2 SING, 3 SCAN | SYNC_MODE |
| 2 | voltage range | 0..9 with probe x1, 10..18 with probe x10 | Y_SENSITIVITY |
| 3 | time base | 0..21 | X_SENSITIVITY |
| 4 | ground position V0, px | 21..218 | V0 |
| 5 | trigger level VT, px | (20+VS+1)..(219-VS-1) | VT |
| 6 | trigger sensitivity VS, px | 0..98 | VS |
| 7 | trigger slope | 0 rising, 1 falling | TRIG_SLOPE |
| 8 | probe | 0 x1, 1 x10 | INPUT_ATTENUATOR |
| 9 | run | 0 RUN, 1 HOLD | RUNNING_STATUS |
| 10 | trigger position TP | 3072-lim..3072+lim, lim = Ks_Limit() of resulting time base | TP |
| 11 | test output frequency | 0..15 | OUTPUT_FREQUENCY |
| 12 | measurement shown on LCD | 0..7 | MEASURE_KIND |
| 13 | action (write only; reads 0) | 1 arm a single capture, 2 restart the capture | - |

Not offered: FIT (changes settings by itself), cursors, reference wave, SD/profile/image files, calibration, anything that writes Flash.

### 0x55 SETTINGS, wValue 0, wIndex 0, wLength 64

| Off | Type | Content |
|---|---|---|
| 0 | char[4] | "SCSE" |
| 4 | u16 | 1 |
| 6 | u16 | 64 |
| 8 | u16 | revision: 1 at start, +1 for every change of a value 1..12 from any source, 65535 -> 1 |
| 10 | u8 | source of the last change: 0 start-up, 1 keys, 2 remote, 3 the device itself (SING completed -> HOLD, FIT, SCAN stop) |
| 11 | u8 | state of the last transaction: 0 none, 1 pending, 2 applied, 3 rejected |
| 12 | u16 | sequence number of the last committed transaction (0 none) |
| 14 | u8 | error of the last transaction (below), 0 if none |
| 15 | u8 | parameter id of that error, 0 if none |
| 16 | u16 | mask: parameters the caller named in the last applied transaction |
| 18 | u16 | mask: parameters NOT named whose value the device changed with them (coupling rules) |
| 20 | u32 | first capture ID that can belong to the settings in force since the last acquisition change made by a remote transaction (0: none yet) |
| 24 | u16[13] | current values of ids 1..13 (13 always 0) |
| 50 | u8 | Scan_Error kind now pending: 0 none, 1 DMA, 2 stall, 3 calibration |
| 51 | u8 | open recovery level (as DIAG byte 24) |
| 52 | u16 | settling time left, ms |
| 54 | u16 | 0 |
| 56 | u32 | ms since start at the last applied transaction |
| 60 | u32 | CRC-32 of bytes 0..59 |

The answer is built with interrupts masked. While state is pending the values may be partly old.

### 0x56 CAPS, wValue 0, wIndex 0, wLength 64 (constant)

0 "SCPB"; 4 u16 1; 6 u16 64; 8 u16 parameter count 13; 10 u16 settling time ms (200);
12 u16 transaction lifetime ms (3000); 14 u16 feature flags (bit 0 transactions,
bit 1 arm, bit 2 restart); 16 u16 mask of writable ids 0x3FFE; 18 u16 mask of ids
that restart the acquisition (1,2,3,4,5,6,7,8,9,13); 20 u16[12] absolute maximum
of ids 1..12 (3,18,21,218,218,98,1,1,1,6122,15,7); 44 u16[6] absolute minimum of
ids 4,5,6,10,11,12 (21,21,0,22,0,0), minima of the others are 0; 56 u32 0;
60 u32 CRC-32 of bytes 0..59. STALL means "remote control not supported by
firmware X".

### 0x57 STAGE, wLength 16

wIndex = token<<8 | id, wValue = value.

* id 0 = BEGIN: token must be 0, wValue = expected revision or 0 (do not check).
  Drops any staged but uncommitted transaction. The answer gives a new token
  (1..255) and the sequence number the transaction will have.
* id 1..13: stores the value under the valid token. Naming one id twice replaces
  the value.

### 0x58 COMMIT, wLength 16

wIndex = token<<8, wValue = mask of the ids the host staged. Must equal the
device's staged mask and not be 0. Consumes the token (also on an error), state
becomes pending. The acknowledgement is accepted, not applied: only 0x55 with
the same sequence number and state 2 means applied. A pending transaction makes
BEGIN, STAGE and COMMIT answer error 2.

### Acknowledgement for 0x57/0x58, 16 bytes

0 u8 'A'; 1 u8 error code (0 = accepted); 2 u8 token; 3 u8 id; 4 u16 value;
6 u16 staged mask; 8 u16 sequence number; 10 u16 revision; 12 u32 CRC-32 of
bytes 0..11.

### Error codes

1 bad or expired token; 2 another transaction is pending; 3 unknown id; 4 value
out of the absolute range; 5 staged mask does not match or is empty; 6 revision
differs from the expected one (settings were changed meanwhile); 7 value not
allowed together with the other values (id = the offending one); 8 FIT is active
and the transaction does not name mode. 1..5 come in the acknowledgement; 6..8
(and 7) are found in the main loop and are reported by 0x55 as state 3. A
rejected transaction changes nothing at all.

### Rules in the main loop (Ctl_Poll)

The staged set is taken under CAP_LOCK; the complete resulting set is computed
in locals and validated before any write.

1. Expected revision != 0 and != current -> error 6.
2. Device in FIT: mode (or action 1) must be named, else error 8 (mode reads 4 = FIT).
3. Probe/range: probe named without range -> range moves as the key does (x10:
   r+9, x1: r-9) but always into the allowed interval (x10 gives at least 10).
   Range outside the interval of the resulting probe -> error 7 id 2. Nothing
   changes if probe already has that value and range is not named.
4. Mode/time base: if mode is not named, AUTO with time base >= 15 becomes SCAN,
   SCAN with < 15 becomes AUTO. If mode is named: AUTO with >= 15 or SCAN with
   < 15 -> error 7 id 1.
5. Action 1: result mode SING and RUN; mode named and != SING, or run named HOLD
   -> error 7 id 13. Action 2: RUN; run named HOLD -> error 7 id 13.
6. V0 named without VT: VT moves by the same number of pixels, clamped into its
   range. VS/VT: the resulting VT must lie in its range for the resulting VS: if
   VT was named -> error 7 id 5; if only VS was named -> error 7 id 6.
7. TP not named and time base or range changes -> TP = 3072. TP named must be
   inside the limit of the resulting time base, else error 7 id 10.
8. Mode changes without run named -> RUN.

Coupled changes of not named parameters are reported in the mask at offset 18.

Applying: an "acquisition change" is a change of a value of ids 1..8, run going
HOLD->RUN, or an action. Then Stop_Wave() runs, the READY capture is discarded
(state NONE), the USB capture hold is cleared, and first capture ID = current ID
+ 1. RUN->HOLD alone, TP, output frequency and the LCD measurement do not
restart and do not discard anything. A transaction that changes nothing is
applied and leaves first capture ID as it is. Old marks and lines are erased,
the matching Update[] flags and Update[CURSORS] are set, and Update_Item() runs
at once. Hardware changes only there (Set_Range, Set_Y_Pos, Set_Base). No
ADC/DMA/TIM1 register is written by the new code or by the USB handler. Range,
probe or V0 changed -> no capture starts for 200 ms (settling), counted in TIM3
and never blocking the loop. After the hardware was updated state = applied; an
ADC fault caused by the change does not make it rejected: bytes 50/51 show the
fault and the recovery runs. Revision tracking compares the 12 values with a
copy: at top of loop (source 3), after a transaction (2), after key code (1).
Keys and the screen work as before; keys do not cancel a transaction; whichever
the main loop handles later wins and the revision shows it. Nothing is written
to Flash.

Host rules: 0x56 STALL -> "remote control not supported by firmware X"; one USB
lock for the whole transaction and the wait; if the COMMIT acknowledgement is
lost, read 0x55 and compare the sequence number from BEGIN, never repeat COMMIT
blindly; a capture belongs to the new settings only if its ID >= first capture
ID and its header shows the requested values.
