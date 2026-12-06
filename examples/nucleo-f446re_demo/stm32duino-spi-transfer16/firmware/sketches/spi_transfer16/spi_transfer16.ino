#include <Arduino.h>
#include <SPI.h>

extern "C" {
volatile uint32_t hq740_acquisition_ok;
volatile uint32_t hq740_live_cr1;
volatile uint32_t hq740_live_dff;
volatile uint32_t hq740_live_sr;
volatile uint32_t hq740_first_edge_ok;
volatile uint32_t hq740_cleanup_ok;
volatile uint32_t hq740_msb_wire_ok;
volatile uint32_t hq740_lsb_wire_ok;
volatile uint32_t hq740_receive_pulls_ok;
volatile uint32_t hq740_msb_rx_pull_up;
volatile uint32_t hq740_msb_rx_pull_down;
volatile uint32_t hq740_lsb_rx_pull_up;
volatile uint32_t hq740_lsb_rx_pull_down;

__attribute__((noinline, used, externally_visible)) void hq740_capture_complete();
__attribute__((noinline, used, externally_visible)) void hq740_uart_record_ready();
__attribute__((noinline, used, externally_visible)) void hq740_first_edge();
__attribute__((noinline, used, externally_visible)) void hq740_diagnostic_complete();
__attribute__((noinline, used, externally_visible)) void hq740_receive_complete();
}

void hq740_capture_complete()
{
  asm volatile("" ::: "memory");
}

void hq740_uart_record_ready()
{
  asm volatile("" ::: "memory");
}

void hq740_first_edge()
{
  asm volatile("" ::: "memory");
}

void hq740_diagnostic_complete()
{
  asm volatile("" ::: "memory");
}

void hq740_receive_complete()
{
  asm volatile("" ::: "memory");
}

namespace {

// CN10-25 PB10 (SPI2 SCK) -> CN10-19 PC7 (TIM8 TI2). SPI2 uses the
// same core transfer16() as SPI1. PB15 MOSI is observed at its own pad.
SPIClass spi(PB15, PB14, PB10);
constexpr uint32_t requestedSpiHz = 100000;
constexpr uint32_t timerDivider = 4;
// Each interval subtracts two input captures. Allow one timer tick of
// synchronization/quantization per endpoint and qualify against SPI bytes.
constexpr uint16_t endpointTolerance = 2;
constexpr uint16_t boundaryTolerance = 2 * endpointTolerance;
constexpr uint16_t msbWord = 0xA639;
constexpr uint16_t lsbWord = 0xC653;
constexpr uint32_t sckPin = 1U << 10;
constexpr uint32_t mosiPin = 1U << 15;
constexpr uint32_t misoPin = 1U << 14;
constexpr uint32_t misoPullMask = 3U << 28;
constexpr uint32_t misoPullUp = 1U << 28;
constexpr uint32_t misoPullDown = 2U << 28;
constexpr uint32_t capturePin = 1U << 7;
constexpr unsigned maxEdges = 34;  // Space for an unexpected additional clock.
constexpr unsigned maxSamples = maxEdges / 2;
constexpr uint32_t stream2Clear = DMA_LIFCR_CFEIF2 | DMA_LIFCR_CDMEIF2 |
                                 DMA_LIFCR_CTEIF2 | DMA_LIFCR_CHTIF2 | DMA_LIFCR_CTCIF2;
constexpr uint32_t stream3Clear = DMA_LIFCR_CFEIF3 | DMA_LIFCR_CDMEIF3 |
                                 DMA_LIFCR_CTEIF3 | DMA_LIFCR_CHTIF3 | DMA_LIFCR_CTCIF3;
constexpr uint32_t dmaErrors = DMA_LISR_FEIF2 | DMA_LISR_DMEIF2 | DMA_LISR_TEIF2 |
                               DMA_LISR_FEIF3 | DMA_LISR_DMEIF3 | DMA_LISR_TEIF3;

volatile uint16_t edges[maxEdges];
volatile uint16_t pads[maxSamples];
volatile bool firstEdgeSeen;

bool checkJumper()
{
  // Bias the receiver against each drive so a floating input cannot pass.
  pinMode(PC7, INPUT_PULLDOWN);
  digitalWrite(PB10, HIGH);
  pinMode(PB10, OUTPUT);
  digitalWrite(PB10, HIGH);
  delay(1);
  const bool high = digitalRead(PC7) == HIGH;
  pinMode(PC7, INPUT_PULLUP);
  digitalWrite(PB10, LOW);
  delay(1);
  const bool low = digitalRead(PC7) == LOW;
  pinMode(PB10, INPUT);
  pinMode(PC7, INPUT);

  Serial.print("HQ740 J high=");
  Serial.print(high);
  Serial.print(" low=");
  Serial.println(low);
  return high && low;
}

bool stopCapture()
{
  TIM8->CCER = 0;
  TIM8->DIER = 0;
  TIM8->CR1 = 0;
  DMA2_Stream2->CR &= ~DMA_SxCR_EN;
  DMA2_Stream3->CR &= ~DMA_SxCR_EN;
  const uint32_t start = millis();
  while ((DMA2_Stream2->CR | DMA2_Stream3->CR) & DMA_SxCR_EN) {
    if (millis() - start >= 10) {
      return false;
    }
  }
  __DMB();
  return true;
}

void armDma(DMA_Stream_TypeDef *stream, volatile void *source,
            volatile uint16_t *destination, unsigned count)
{
  constexpr uint32_t halfwords = DMA_SxCR_PSIZE_0 | DMA_SxCR_MSIZE_0;
  stream->PAR = reinterpret_cast<uint32_t>(source);
  stream->M0AR = reinterpret_cast<uint32_t>(destination);
  stream->NDTR = count;
  stream->FCR = 0;  // Direct mode.
  stream->CR = DMA_SxCR_CHSEL | DMA_SxCR_PL | DMA_SxCR_MINC | halfwords | DMA_SxCR_EN;
}

void armCapture()
{
  // CH2 captures TI2 on both polarities. CH1 sees the same TI2 through its
  // indirect input and triggers the GPIOB_IDR sample on each rising edge.
  // Both streams are on DMA2 channel 7. TIM2 and DMA2 stream 0 are unused.
  TIM8->CCMR1 = TIM_CCMR1_CC2S_0 | TIM_CCMR1_CC1S_1;
  TIM8->PSC = timerDivider - 1;
  TIM8->ARR = UINT16_MAX;
  TIM8->EGR = TIM_EGR_UG;
  TIM8->SR = 0;
  DMA2->LIFCR = stream2Clear | stream3Clear;
  armDma(DMA2_Stream2, &GPIOB->IDR, pads, maxSamples);
  armDma(DMA2_Stream3, &TIM8->CCR2, edges, maxEdges);
  TIM8->DIER = TIM_DIER_CC1DE | TIM_DIER_CC2DE;
  TIM8->CCER = TIM_CCER_CC1E | TIM_CCER_CC2E | TIM_CCER_CC2P | TIM_CCER_CC2NP;
  TIM8->CR1 = TIM_CR1_CEN;
}

uint32_t timerClockHz()
{
  const uint32_t pclk = HAL_RCC_GetPCLK2Freq();
  const uint32_t hclk = HAL_RCC_GetHCLKFreq();
  if (RCC->DCKCFGR & RCC_DCKCFGR_TIMPRE) {
    return min(hclk, 4 * pclk);
  }
  return min(hclk, 2 * pclk);
}

uint32_t expectedPeriod(uint32_t cr1)
{
  const uint32_t divider = 2U << ((cr1 & SPI_CR1_BR) >> SPI_CR1_BR_Pos);
  const uint64_t numerator = uint64_t(timerClockHz()) * divider;
  const uint32_t denominator = timerDivider * HAL_RCC_GetPCLK1Freq();
  return numerator % denominator == 0 ? numerator / denominator : 0;
}

void selectCaptureInput()
{
  // PC7 stays an input, first as GPIO and then as the TIM8 input on AF3.
  pinMode(PC7, INPUT);
  GPIOC->AFR[0] = (GPIOC->AFR[0] & ~(15U << 28)) | (3U << 28);
  GPIOC->MODER = (GPIOC->MODER & ~(3U << 14)) | (2U << 14);
}

bool releasePins()
{
  spi.end();
  pinMode(PB10, INPUT);
  pinMode(PB14, INPUT);
  pinMode(PB15, INPUT);
  pinMode(PC7, INPUT);
  return (GPIOB->MODER & ((3U << 20) | (3U << 28) | (3U << 30))) == 0 &&
         (GPIOC->MODER & (3U << 14)) == 0;
}

void printField(const char *label, uint32_t value, int base = DEC)
{
  Serial.print(' ');
  Serial.print(label);
  Serial.print('=');
  Serial.print(value, base);
}

void flushRecord()
{
  Serial.flush();
  hq740_uart_record_ready();
}

bool capture(const char *label, uint16_t word, unsigned bits, BitOrder order)
{
  if ((DMA2_Stream2->CR | DMA2_Stream3->CR) & DMA_SxCR_EN) {
    Serial.print("HQ740 C ");
    Serial.print(label);
    Serial.println(" ok=0 DMA still enabled");
    flushRecord();
    return false;
  }
  spi.beginTransaction(SPISettings(requestedSpiHz, order, SPI_MODE0));
  const uint32_t cr1 = SPI2->CR1;
  const uint32_t period = expectedPeriod(cr1);
  const bool idleLow = ((GPIOB->IDR & sckPin) | (GPIOC->IDR & capturePin)) == 0;
  armCapture();
  if (bits == 16) {
    spi.transfer16(word);
  } else {
    spi.transfer(static_cast<uint8_t>(word));
  }
  while ((SPI2->SR & SPI_SR_BSY) && !(TIM8->SR & TIM_SR_UIF)) {}
  // Both streams have ample time to retire the edge requests before disarming.
  delayMicroseconds(5);
  const uint32_t timerFlags = TIM8->SR;
  const uint32_t dmaFlags = DMA2->LISR & (stream2Clear | stream3Clear);
  const bool stopped = stopCapture();
  const unsigned edgeCount = maxEdges - DMA2_Stream3->NDTR;
  const unsigned sampleCount = maxSamples - DMA2_Stream2->NDTR;
  spi.endTransaction();
  // CC1OF is expected: the CC1 DMA request reads IDR instead of CCR1.
  bool valid = idleLow && stopped && period > 2 * endpointTolerance &&
               (timerFlags & (TIM_SR_UIF | TIM_SR_CC2OF)) == 0 &&
               (dmaFlags & dmaErrors) == 0 && edgeCount == 2 * bits && sampleCount == bits;
  uint16_t decoded = 0;
  for (unsigned index = 0; index < sampleCount; ++index) {
    valid &= (pads[index] & sckPin) != 0;
    if (index < bits && (pads[index] & mosiPin)) {
      const unsigned shift = order == LSBFIRST ? index : bits - 1 - index;
      decoded |= 1U << shift;
    }
  }

  uint16_t boundary = 0;
  uint16_t otherMin = UINT16_MAX;
  uint16_t otherMax = 0;
  bool regularHalfPeriods = true;
  for (unsigned index = 1; index < edgeCount; ++index) {
    const uint16_t halfPeriod = edges[index] - edges[index - 1];
    valid &= halfPeriod != 0;
    const bool wordBoundary = bits == 16 && index == 16;
    regularHalfPeriods &= wordBoundary ||
                          abs(int(halfPeriod) - int(period / 2)) <= endpointTolerance;
    if (index >= 2 && index % 2 == 0) {
      const uint16_t risingPeriod = edges[index] - edges[index - 2];
      if (wordBoundary) {
        boundary = risingPeriod;
      } else {
        otherMin = min(otherMin, risingPeriod);
        otherMax = max(otherMax, risingPeriod);
      }
    }
  }
  // The byte controls qualify the MOSI sampler and within-frame timing. A
  // different word or boundary interval in the 16-bit case is an observation.
  if (bits == 8) {
    valid &= regularHalfPeriods && decoded == word;
  } else {
    const bool wireOk = valid && regularHalfPeriods && decoded == word &&
                        boundary <= otherMax + boundaryTolerance &&
                        boundary + boundaryTolerance >= otherMin;
    if (order == LSBFIRST) {
      hq740_lsb_wire_ok = wireOk;
    } else {
      hq740_msb_wire_ok = wireOk;
    }
  }

  Serial.print("HQ740 C ");
  Serial.print(label);
  printField("tx", word, HEX);
  printField("mosi", decoded, HEX);
  printField("cr1", cr1, HEX);
  printField("sr", timerFlags, HEX);
  printField("dma", dmaFlags, HEX);
  printField("period", period);
  printField("boundary", boundary);
  printField("other_min", otherMin);
  printField("other_max", otherMax);
  printField("ok", valid);
  Serial.print(" edges=");
  for (unsigned index = 0; index < edgeCount; ++index) {
    if (index) {
      Serial.print(',');
    }
    Serial.print(edges[index], HEX);
  }
  Serial.print(" pads=");
  for (unsigned index = 0; index < sampleCount; ++index) {
    if (index) {
      Serial.print(',');
    }
    Serial.print(pads[index], HEX);
  }
  Serial.println();
  flushRecord();
  return valid;
}

void onFirstEdge()
{
  if (firstEdgeSeen) {
    return;
  }
  firstEdgeSeen = true;
  hq740_live_cr1 = SPI2->CR1;
  hq740_live_sr = SPI2->SR;
  hq740_live_dff = (hq740_live_cr1 & SPI_CR1_DFF) != 0;
  hq740_first_edge_ok = (hq740_live_cr1 & SPI_CR1_SPE) &&
                        (hq740_live_sr & SPI_SR_BSY) &&
                        (GPIOC->IDR & capturePin);
  hq740_first_edge();
}

void diagnoseFrameWidth(BitOrder order, uint16_t word)
{
  // The timing pass already ended. EXTI is armed only for this separate
  // diagnostic transfer, which stops in the first rising-edge callback.
  firstEdgeSeen = false;
  spi.begin();
  spi.beginTransaction(SPISettings(requestedSpiHz, order, SPI_MODE0));
  attachInterrupt(digitalPinToInterrupt(PC7), onFirstEdge, RISING);
  spi.transfer16(word);
  detachInterrupt(digitalPinToInterrupt(PC7));
  spi.endTransaction();
  const bool inputs = releasePins();
  hq740_cleanup_ok = inputs && !(TIM8->CR1 & TIM_CR1_CEN) &&
                     ((DMA2_Stream2->CR | DMA2_Stream3->CR) & DMA_SxCR_EN) == 0;
  hq740_diagnostic_complete();
}

bool sampleReceive(BitOrder order, uint16_t word,
                   volatile uint32_t &pulledUp, volatile uint32_t &pulledDown)
{
  spi.beginTransaction(SPISettings(requestedSpiHz, order, SPI_MODE0));
  // PB14 is unconnected. Bias its MISO input without changing the SPI AF.
  const uint32_t savedPull = GPIOB->PUPDR & misoPullMask;
  GPIOB->PUPDR = (GPIOB->PUPDR & ~misoPullMask) | misoPullUp;
  delayMicroseconds(10);
  const bool padHigh = (GPIOB->IDR & misoPin) != 0;
  pulledUp = spi.transfer16(word);

  GPIOB->PUPDR = (GPIOB->PUPDR & ~misoPullMask) | misoPullDown;
  delayMicroseconds(10);
  const bool padLow = (GPIOB->IDR & misoPin) == 0;
  pulledDown = spi.transfer16(word);

  GPIOB->PUPDR = (GPIOB->PUPDR & ~misoPullMask) | savedPull;
  spi.endTransaction();
  return padHigh && padLow;
}

void measureReceive()
{
  // Uniform bit patterns exercise reception with each bias. Arbitrary
  // returned words require a separate stimulus on MISO.
  spi.begin();
  const bool msbPullsOk = sampleReceive(MSBFIRST, msbWord, hq740_msb_rx_pull_up, hq740_msb_rx_pull_down);
  const bool lsbPullsOk = sampleReceive(LSBFIRST, lsbWord, hq740_lsb_rx_pull_up, hq740_lsb_rx_pull_down);
  hq740_receive_pulls_ok = msbPullsOk && lsbPullsOk;
  const bool inputs = releasePins();
  hq740_cleanup_ok = inputs && !(GPIOB->PUPDR & misoPullMask);
  hq740_receive_complete();
}

}  // namespace

void setup()
{
  Serial.begin(115200);
  const bool jumper = checkJumper();
  bool valid = jumper;
  if (jumper) {
    __HAL_RCC_TIM8_CLK_ENABLE();
    __HAL_RCC_DMA2_CLK_ENABLE();
    selectCaptureInput();
    spi.begin();
    Serial.print("HQ740 T");
    printField("timer_hz", timerClockHz() / timerDivider);
    printField("spi_bus_hz", HAL_RCC_GetPCLK1Freq());
    printField("endpoint_tolerance_ticks", endpointTolerance);
    printField("boundary_tolerance_ticks", boundaryTolerance);
    Serial.println();
    flushRecord();
    valid &= capture("msb_before", 0x96, 8, MSBFIRST);
    valid &= capture("msb_word", msbWord, 16, MSBFIRST);
    valid &= capture("msb_after", 0x69, 8, MSBFIRST);
    valid &= capture("lsb_before", 0xD2, 8, LSBFIRST);
    valid &= capture("lsb_word", lsbWord, 16, LSBFIRST);
    valid &= capture("lsb_after", 0x2D, 8, LSBFIRST);
    const bool stopped = stopCapture();
    const bool inputs = releasePins();
    valid &= stopped && inputs;
  } else {
    flushRecord();
  }
  hq740_acquisition_ok = valid;
  Serial.print("HQ740 END acquisition=");
  Serial.println(hq740_acquisition_ok);
  Serial.flush();
  hq740_capture_complete();

  if (valid) {
    diagnoseFrameWidth(MSBFIRST, msbWord);
    diagnoseFrameWidth(LSBFIRST, lsbWord);
    measureReceive();
  }
}

void loop() {}
