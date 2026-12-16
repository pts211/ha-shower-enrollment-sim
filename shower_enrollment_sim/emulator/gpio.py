"""88MW30x GPIO (PXA-style registers, WMSDK gpio_reg.h), 50 pins in two banks... three words each."""
from .machine import Device

GPLR, GPDR, GPSR, GPCR, GRER, GFER, GEDR = 0x00, 0x0c, 0x18, 0x24, 0x30, 0x3c, 0x48
GPIO_IRQ = 9


class Gpio(Device):
    def __init__(self, m, name, base, size):
        super().__init__(m, base, size)
        self.name = name
        self.out = [0, 0, 0]          # output latch per bank
        self.dir = [0, 0, 0]          # 1 = output
        self.inp = [0, 0, 0]          # levels driven from outside
        self.edge = [0, 0, 0]
        self.listeners = {}           # pin -> [fn(level)]

    def level(self, pin):
        b, bit = pin >> 5, 1 << (pin & 31)
        src = self.out[b] if self.dir[b] & bit else self.inp[b]
        return 1 if src & bit else 0

    def on_change(self, pin, fn):
        self.listeners.setdefault(pin, []).append(fn)

    def drive(self, pin, level):
        """Set an input pin from outside (a button, a chip's interrupt line)."""
        b, bit = pin >> 5, 1 << (pin & 31)
        old = 1 if self.inp[b] & bit else 0
        if level:
            self.inp[b] |= bit
        else:
            self.inp[b] &= ~bit
        if old != level:
            rise = self.regs.get(GRER + 4 * b, 0) & bit
            fall = self.regs.get(GFER + 4 * b, 0) & bit
            if (level and rise) or (not level and fall):
                self.edge[b] |= bit
                self.m.scs.set_pending(GPIO_IRQ)
                self.m.scs.set_pending(pin_irq(pin))

    def _outputs_changed(self, b, old):
        changed = (old ^ self.out[b]) & self.dir[b]
        if not changed:
            return
        for i in range(32):
            if changed >> i & 1:
                for fn in self.listeners.get(b * 32 + i, ()):
                    fn(1 if self.out[b] >> i & 1 else 0)

    def read(self, off, size):
        b = (off % 0xc) // 4
        reg = off - (off % 0xc)
        if reg == GPLR:
            return (self.out[b] & self.dir[b]) | (self.inp[b] & ~self.dir[b])
        if reg == GPDR:
            return self.dir[b]
        if reg == GEDR:
            return self.edge[b]
        return self.regs.get(off, 0)

    def write(self, off, size, v):
        b = (off % 0xc) // 4
        reg = off - (off % 0xc)
        old = self.out[b]
        if reg == GPSR:
            self.out[b] |= v
        elif reg == GPCR:
            self.out[b] &= ~v
        elif reg == GPDR:
            self.dir[b] = v
        elif reg == GEDR:
            self.edge[b] &= ~v
            return
        elif reg == 0x54:   # GSDR: set direction bits
            self.dir[b] |= v
        elif reg == 0x60:   # GCDR
            self.dir[b] &= ~v
        elif reg == 0x6c:   # GSRER
            self.regs[GRER + 4 * b] = self.regs.get(GRER + 4 * b, 0) | v
        elif reg == 0x78:   # GCRER
            self.regs[GRER + 4 * b] = self.regs.get(GRER + 4 * b, 0) & ~v
        elif reg == 0x84:   # GSFER
            self.regs[GFER + 4 * b] = self.regs.get(GFER + 4 * b, 0) | v
        elif reg == 0x90:   # GCFER
            self.regs[GFER + 4 * b] = self.regs.get(GFER + 4 * b, 0) & ~v
        else:
            self.regs[off] = v
        self._outputs_changed(b, old)


def pin_irq(pin):
    """Each of pins 0-27 also has its own 'external pin' interrupt (ExtPin0..)."""
    if pin == 0:
        return 0
    if pin == 1:
        return 1
    if pin == 2:
        return 30
    return 31 + pin   # ExtPin3 = 34 ...
