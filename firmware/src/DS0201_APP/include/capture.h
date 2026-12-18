/*******************************************************************************
 File name  : capture.h
 *******************************************************************************/
#ifndef __capture_h
#define __capture_h

unsigned char  Cap_Try_Start(void);
unsigned long  Cap_Current_Id(void);
void           Cap_Trigger(unsigned char kind);
void           Cap_Complete(void);
void           Cap_Abort(void);
void           Cap_Tick(void);
unsigned short Cap_Usb_Request(unsigned char request, unsigned short value,
                               unsigned short index, unsigned short length,
                               const unsigned char **data);
unsigned long  Cap_Crc32(const volatile unsigned char *p, unsigned short len);
void           Cap_Discard_Ready(void);
void           Cap_Gate(unsigned char on);

#endif
/******************************** END OF FILE *********************************/
