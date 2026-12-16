"""88MW30x RTC and general-purpose timers (WMSDK rtc_reg.h / gpt_reg.h): a counter that runs from
host time, with the upper-value compare raising an interrupt."""
from .machine import Device

CNT_EN, INT_RAW, INT, INT_MSK, CNT_CNTL, CNT_VAL, CNT_UPP, CNT_ALARM, CLK_CNTL = \
    0x00, 0x20, 0x24, 0x28, 0x40, 0x50, 0x60, 0x70, 0x80

# IRQ numbers (WMSDK mw300.h IRQn_Type)
IRQ = {'rtc': 2, 'gpt0': 14, 'gpt1': 15, 'gpt2': 16, 'gpt3': 17}


class Timer(Device):
    def __init__(self, m, name, base, size, hz):
        super().__init__(m, base, size)
        self.name = name
        self.base_hz = hz
        self.running = False
        self.t0 = self.m.now()
        self.v0 = 0
        self.raw = 0
        self.irq = IRQ.get(name)

    def hz(self):
        c = self.regs.get(CLK_CNTL, 0)
        div = (c >> 8) & 0xf
        pre = (c >> 16) & 0xff if self.name != 'rtc' else 0
        return self.base_hz / (1 << div) / (pre + 1)

    def value(self):
        if not self.running:
            return self.v0
        return (self.v0 + int((self.m.now() - self.t0) * self.hz())) & 0xffffffff

    def upper(self):
        return self.regs.get(CNT_UPP, 0xffffffff) or 0xffffffff

    def read(self, off, size):
        if off == CNT_EN:
            return (1 << 18) | (1 << 17) | ((1 << 16) if self.running else 0)
        if off == CNT_VAL:
            v = self.value()
            return v % (self.upper() + 1) if self.upper() != 0xffffffff else v
        if off in (INT_RAW,):
            return self.raw
        if off == INT:
            return self.raw & ~self.regs.get(INT_MSK, 0xffffffff)
        return self.regs.get(off, 0)

    def write(self, off, size, v):
        if off == CNT_EN:
            if v & 4:                       # reset
                self.v0, self.t0 = 0, self.m.now()
            if v & 1 and not self.running:  # start
                self.running, self.t0 = True, self.m.now()
            if v & 2 and self.running:      # stop
                self.v0, self.running = self.value(), False
            return
        if off == INT_RAW or off == INT:    # write-1-to-clear
            self.raw &= ~v
            return
        if off == CNT_UPP:
            self.regs[off] = v
            self._next = None
            return
        self.regs[off] = v

    def next_event(self):
        if not self.running or self.upper() == 0xffffffff:
            return None
        period = (self.upper() + 1) / self.hz()
        return self.t0 + (getattr(self, '_fired', 0) + 1) * period

    def tick(self, now):
        if not self.running or self.upper() == 0xffffffff:
            return
        # overflow of the upper value: CNT_UPP_INT (bit 16) on the RTC, channel ints on GPTs
        period = (self.upper() + 1) / self.hz()
        n = int((now - self.t0) / period) if period > 0 else 0
        if n > getattr(self, '_fired', 0):
            self._fired = n
            self.raw |= 1 << 16
            if self.irq is not None and not (self.regs.get(INT_MSK, 0xffffffff) >> 16) & 1:
                self.m.scs.set_pending(self.irq)
