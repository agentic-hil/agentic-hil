#include <HardwareTimer.h>

namespace {
volatile uint64_t observedPeriod;
}

void setup()
{
  HardwareTimer timer(TIM2);
  const uint64_t fullPeriod = UINT64_C(1) << 32;
  timer.setOverflow(fullPeriod, TICK_FORMAT);
  observedPeriod = timer.getOverflow(TICK_FORMAT);
  timer.setOverflow(100, MICROSEC_FORMAT);
  observedPeriod = timer.getOverflow(MICROSEC_FORMAT);
  timer.setOverflow(10000, HERTZ_FORMAT);
  observedPeriod = timer.getOverflow(HERTZ_FORMAT);
}

void loop() {}
