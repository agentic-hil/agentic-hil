#include <SPI.h>

void setup()
{
  SPI.begin();
  SPI.beginTransaction(SPISettings(100000, MSBFIRST, SPI_MODE0));
  SPI.transfer(uint8_t(0x96));
  SPI.transfer16(uint16_t(0xA639));
  SPI.endTransaction();
  SPI.end();
}

void loop() {}
