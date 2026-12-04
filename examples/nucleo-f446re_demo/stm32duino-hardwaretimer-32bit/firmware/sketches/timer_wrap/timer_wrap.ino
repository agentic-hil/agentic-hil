#include <Arduino.h>
#include <HardwareTimer.h>
#include <inttypes.h>
#include <stdio.h>

extern "C" {
__attribute__((used, externally_visible)) volatile uint32_t hq727_full_api_arr;
__attribute__((used, externally_visible)) volatile uint32_t hq727_baseline_ok;
__attribute__((used, externally_visible)) volatile uint32_t hq727_candidate_ok;

__attribute__((noinline, used, externally_visible)) void hq727_measurement_complete();
}

void hq727_measurement_complete()
{
  asm volatile("" ::: "memory");
}

namespace {

class WrapFixture {
  static constexpr uint64_t full32 = UINT64_C(1) << 32;
  static constexpr uint32_t full16 = UINT32_C(1) << 16;
  static constexpr uint32_t sourcePeriod = 20000;
  static constexpr unsigned pairsPerCase = 20;

  struct Channel {
    TIM_TypeDef *timer;
    volatile uint32_t *mode;
    volatile uint32_t *compare;
    uint32_t enable, captured, overcapture;
    GPIO_TypeDef *gpio;
    unsigned pin, af;
  };

  struct Pair {
    uint32_t before, after;
  };

  static bool verifyJumper()
  {
    // CN10-25 PB10 senses CN10-19 PC7. Bias the receiver against each drive.
    pinMode(PB10, INPUT_PULLDOWN);
    pinMode(PC7, OUTPUT);
    digitalWrite(PC7, HIGH);
    delay(1);
    const bool high = digitalRead(PB10) == HIGH;
    pinMode(PB10, INPUT_PULLUP);
    digitalWrite(PC7, LOW);
    delay(1);
    const bool low = digitalRead(PB10) == LOW;
    releasePins();
    return high && low;
  }

  static void releasePins()
  {
    pinMode(PC7, INPUT);
    pinMode(PB10, INPUT);
  }

  static void selectAf(const Channel &channel)
  {
    const unsigned modeShift = 2 * channel.pin;
    const unsigned afShift = 4 * (channel.pin & 7);
    auto &afr = channel.gpio->AFR[channel.pin / 8];
    afr = (afr & ~(15UL << afShift)) | (channel.af << afShift);
    auto &moder = channel.gpio->MODER;
    moder = (moder & ~(3UL << modeShift)) | (2UL << modeShift);
  }

  static bool readCapture(const Channel &channel, uint32_t &value)
  {
    const uint32_t start = millis();
    while ((channel.timer->SR & channel.captured) == 0) {
      if (millis() - start >= 20) {
        return false;
      }
    }
    value = *channel.compare;  // Reading CCR clears CCxIF in input mode.
    return true;
  }

  static bool capturePair(const Channel &source, const Channel &sink,
                          uint32_t arr, uint32_t expected, Pair &pair)
  {
    // The disabled output starts low in PWM mode 2. Its first two rising
    // edges straddle wrap when the capture counter starts one interval below ARR.
    source.timer->EGR = TIM_EGR_UG;
    sink.timer->EGR = TIM_EGR_UG;
    sink.timer->CNT = arr - expected;
    sink.timer->SR = 0;
    sink.timer->CCER = sink.enable;
    source.timer->CCER = source.enable;
    sink.timer->CR1 = TIM_CR1_CEN;
    source.timer->CR1 = TIM_CR1_CEN;
    const bool bothEdges = readCapture(sink, pair.before) && readCapture(sink, pair.after);
    source.timer->CR1 = 0;
    sink.timer->CR1 = 0;
    const uint32_t flags = sink.timer->SR;
    sink.timer->CCER = 0;
    source.timer->CCER = 0;
    return bothEdges && (flags & (sink.overcapture | sink.captured)) == 0 &&
           (flags & TIM_SR_UIF) != 0 && pair.before > pair.after;
  }

  static bool measure(const char *label, const Channel &source, const Channel &sink,
                      uint32_t sourceClock, uint32_t sinkClock, uint64_t nativePeriod,
                      uint32_t targetArr)
  {
    source.timer->CR1 = 0;
    sink.timer->CR1 = 0;
    source.timer->DIER = 0;
    sink.timer->DIER = 0;
    source.timer->CCER = 0;
    sink.timer->CCER = 0;
    // CH2 and CH3 occupy opposite byte positions in CCMR1 and CCMR2.
    const unsigned sourceShift = source.timer == TIM3 ? 8 : 0;
    const unsigned sinkShift = sink.timer == TIM3 ? 8 : 0;
    *source.mode = 7UL << (sourceShift + 4);  // PWM mode 2
    *sink.mode = 1UL << sinkShift;            // Direct input, rising edge
    source.timer->PSC = 0;
    source.timer->ARR = sourcePeriod - 1;
    *source.compare = sourcePeriod / 2;
    pinMode(PB10, INPUT_PULLDOWN);
    pinMode(PC7, INPUT_PULLDOWN);
    selectAf(sink);
    selectAf(source);

    const uint32_t arr = sink.timer->ARR;
    const uint32_t psc = sink.timer->PSC;
    const uint32_t sourceArr = source.timer->ARR;
    const uint32_t sourcePsc = source.timer->PSC;
    const uint64_t numerator = (uint64_t(sourceArr) + 1) * (sourcePsc + 1) * sinkClock;
    const uint64_t denominator = uint64_t(sourceClock) * (psc + 1);
    const uint64_t interval = denominator ? numerator / denominator : 0;
    const uint32_t expected = uint32_t(interval);
    const uint64_t period = uint64_t(arr) + 1;
    bool ok = arr == targetArr && sourceClock == sinkClock && denominator &&
              numerator % denominator == 0 && interval > 0 && interval < period &&
              interval <= UINT16_MAX;

    // W: case, capture ARR/PSC, stimulus ARR/PSC, expected ticks, native excess,
    // packed pairs. Each eight-digit pair preserves both raw captures. Prefix
    // CCR-before with the upper 16 bits of ARR and zero-extend CCR-after.
    char row[100];
    snprintf(row, sizeof(row),
             "W %s %08" PRIx32 " %" PRIx32 " %" PRIx32 " %" PRIx32
             " %" PRIx32 " %" PRIx32 " ",
             label, arr, psc, sourceArr, sourcePsc, expected,
             uint32_t(nativePeriod - period));
    Serial.print(row);

    for (unsigned sample = 0; ok && sample < pairsPerCase; ++sample) {
      Pair pair{};
      const bool clean = capturePair(source, sink, arr, expected, pair);
      const uint64_t nativeDelta = (uint64_t(pair.after) + nativePeriod - pair.before)
                                   % nativePeriod;
      const uint64_t actualDelta = (uint64_t(pair.after) + period - pair.before) % period;
      ok = clean && pair.before <= arr && pair.after <= arr &&
           (pair.before >> 16) == (arr >> 16) && pair.after <= UINT16_MAX &&
           actualDelta == expected && nativeDelta == expected + nativePeriod - period;
      if (ok) {
        snprintf(row, sizeof(row), "%04" PRIx32 "%04" PRIx32,
                 pair.before & UINT32_C(0xffff), pair.after);
      } else {
        snprintf(row, sizeof(row), " error=%08" PRIx32 ",%08" PRIx32,
                 pair.before, pair.after);
      }
      Serial.print(row);
    }
    releasePins();  // Both ends are inputs before the next case changes direction.
    Serial.println();
    return ok;
  }

  static uint64_t cycles(TIM_TypeDef *timer)
  {
    return (uint64_t(timer->ARR) + 1) * (timer->PSC + 1);
  }

  static bool formats(HardwareTimer &api, TIM_TypeDef *timer, uint32_t clock)
  {
    api.setPrescaleFactor(1);
    api.setOverflow(1024, TICK_FORMAT);
    const bool tick = timer->ARR == 1023 && api.getOverflow(TICK_FORMAT) == 1024;
    api.setOverflow(100, MICROSEC_FORMAT);
    const bool time = cycles(timer) * 1000000 == uint64_t(clock) * 100 &&
                      api.getOverflow(MICROSEC_FORMAT) == 100;
    api.setOverflow(10000, HERTZ_FORMAT);
    const bool frequency = cycles(timer) * 10000 == clock &&
                           api.getOverflow(HERTZ_FORMAT) == 10000;
    return tick && time && frequency;
  }

  static bool wideFormats(HardwareTimer &api, uint32_t clock)
  {
    // One minute crosses 32-bit cycle arithmetic at the F446 timer clock.
    const uint32_t minuteUs = 60000000;
    api.setOverflow(minuteUs, MICROSEC_FORMAT);
    const bool time = cycles(TIM2) == uint64_t(clock) * 60 &&
                      api.getOverflow(MICROSEC_FORMAT) == minuteUs;

    // At 90 MHz this duration fits exactly with a prescale factor of 91.
    // Narrowing the request first would instead set a period of 17 us.
    const uint64_t longUs = full32 + 17;
    const uint64_t scaledCycles = longUs * clock;
    api.setOverflow(longUs, MICROSEC_FORMAT);
    const bool wideTime = scaledCycles % 1000000 == 0 &&
                          cycles(TIM2) == scaledCycles / 1000000 &&
                          api.getOverflow(MICROSEC_FORMAT) == longUs;

    api.setOverflow(1, HERTZ_FORMAT);
    const bool frequency = cycles(TIM2) == clock && api.getOverflow(HERTZ_FORMAT) == 1;
    const uint32_t previousArr = TIM2->ARR;
    const uint32_t previousPsc = TIM2->PSC;
    // This frequency exceeds the timer clock. A 32-bit cast makes it 10 kHz.
    const uint64_t invalidHz = full32 + 10000;
    api.setOverflow(invalidHz, HERTZ_FORMAT);
    const bool rejected = TIM2->ARR == previousArr && TIM2->PSC == previousPsc;
    const bool saturated = cycles(TIM2) == 1;
    return time && wideTime && frequency && (rejected || saturated);
  }

  static bool rejectsWrappedPeriod(HardwareTimer &api, TIM_TypeDef *timer, uint64_t maximum)
  {
    api.setOverflow(1024, TICK_FORMAT);
    const uint32_t previous = timer->ARR;
    api.setOverflow(maximum + 8, TICK_FORMAT);
    // Both preserving the last setting and saturating reject a wrapped period.
    return timer->ARR == previous || uint64_t(timer->ARR) + 1 == maximum;
  }

public:
  bool run()
  {
    const bool wired = verifyJumper();
    HardwareTimer api2(TIM2);
    HardwareTimer api3(TIM3);
    const uint32_t clock2 = api2.getTimerClkFreq();
    const uint32_t clock3 = api3.getTimerClkFreq();
    const Channel tim2{TIM2, &TIM2->CCMR2, &TIM2->CCR3, TIM_CCER_CC3E,
                       TIM_SR_CC3IF, TIM_SR_CC3OF, GPIOB, 10, 1};
    const Channel tim3{TIM3, &TIM3->CCMR1, &TIM3->CCR2, TIM_CCER_CC2E,
                       TIM_SR_CC2IF, TIM_SR_CC2OF, GPIOC, 7, 2};
    char summary[160];
    snprintf(summary, sizeof(summary), "HQ727 BEGIN %08" PRIx32 " %" PRIu32 " %" PRIu32 " %u",
             uint32_t(RCC->CSR), clock2, clock3, unsigned(wired));
    Serial.println(summary);

    const bool formats2 = formats(api2, TIM2, clock2);
    const bool formats3 = formats(api3, TIM3, clock3);
    api2.setPrescaleFactor(1);
    api2.setOverflow(full32, TICK_FORMAT);
    hq727_full_api_arr = TIM2->ARR;
    const uint64_t apiPeriod = api2.getOverflow(TICK_FORMAT);
    const bool full = wired && hq727_full_api_arr == UINT32_MAX &&
                      measure("full", tim3, tim2, clock3, clock2, full32, UINT32_MAX);

    // UINT32_MAX is the largest period expressible by the pristine public API.
    api2.setPrescaleFactor(1);
    api2.setOverflow(UINT32_MAX, TICK_FORMAT);
    const uint64_t limitPeriod = api2.getOverflow(TICK_FORMAT);
    const bool limit = wired && measure("limit", tim3, tim2, clock3, clock2,
                                        full32, UINT32_MAX - 1);
    TIM2->ARR = UINT32_MAX;
    const bool reference = wired && measure("ref", tim3, tim2, clock3, clock2,
                                            full32, UINT32_MAX);

    api3.setPrescaleFactor(1);
    api3.setOverflow(full16, TICK_FORMAT);
    const uint64_t controlPeriod = api3.getOverflow(TICK_FORMAT);
    const bool control = wired && measure("tim3", tim2, tim3, clock2, clock3,
                                          full16, full16 - 1);

    const bool wideGetter = sizeof(decltype(api2.getOverflow(TICK_FORMAT))) == sizeof(uint64_t);
    const bool converted = wideGetter && wideFormats(api2, clock2);
    const bool range2 = wideGetter && rejectsWrappedPeriod(api2, TIM2, full32);
    const bool range3 = wideGetter && rejectsWrappedPeriod(api3, TIM3, full16);
    hq727_baseline_ok = wired && limit && limitPeriod == UINT32_MAX && reference &&
                        control && controlPeriod == full16 && formats2 && formats3;
    hq727_candidate_ok = hq727_baseline_ok && full && apiPeriod == full32 && converted &&
                         range2 && range3;
    // A: full request, full ARR and getter (high/low hex), limit request and
    // getter, control getter, small formats, wide formats, range, wide getter.
    snprintf(summary, sizeof(summary),
             "A 100000000 %08" PRIx32 " %" PRIx32 "%08" PRIx32
             " ffffffff %" PRIx32 "%08" PRIx32 " %" PRIx32 " %u%u %u %u%u %u",
             uint32_t(hq727_full_api_arr), uint32_t(apiPeriod >> 32), uint32_t(apiPeriod),
             uint32_t(limitPeriod >> 32), uint32_t(limitPeriod), uint32_t(controlPeriod),
             unsigned(formats2), unsigned(formats3), unsigned(converted),
             unsigned(range2), unsigned(range3), unsigned(wideGetter));
    Serial.println(summary);
    Serial.println(hq727_baseline_ok ? "HQ727 READY" : "HQ727 BASELINE FAILED");
    Serial.flush();
    return wired;
  }
};

}  // namespace

void setup()
{
  Serial.begin(115200);
  WrapFixture fixture;
  if (fixture.run()) {
    hq727_measurement_complete();
  }
}

void loop() {}
