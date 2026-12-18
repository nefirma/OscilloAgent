/*******************************************************************************
 File name  : control.h
 Description: ScopeLab 0.4.0 remote control of the settings
 *******************************************************************************/
#ifndef __control_h
#define __control_h

void Ctl_Init(void);
void Ctl_Poll(void);
void Ctl_Track(unsigned char source);
void Ctl_Tick(void);
unsigned short Ctl_Usb_Request(unsigned char request, unsigned short value,
                               unsigned short index, unsigned short length,
                               const unsigned char **data);

#endif
/******************************** END OF FILE *********************************/
