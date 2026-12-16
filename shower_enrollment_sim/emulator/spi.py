"""88MW30x SSP (SPI) controller, PXA-style registers (WMSDK ssp_reg.h). Each byte written to SSDR
is clocked into the attached device, whose answer goes into the receive FIFO."""
from collections import deque

from .machine import Device

SSCR0, SSCR1, SSSR, SSITR, SSDR = 0x0, 0x4, 0x8, 0xc, 0x10


class Ssp(Device):
    def __init__(self, m, name, base, size, device=None):
        super().__init__(m, base, size)
        self.name = name
        self.device = device
        self.rx = deque()
        self.overrun = False

    def read(self, off, size):
        if off == SSSR:
            # Transfers finish at once, so every byte sent is waiting in the 16-deep receive
            # FIFO: report the transmit FIFO full while that is full, as the real FIFOs pair up.
            v = (1 << 5) | ((1 << 2) if len(self.rx) < 16 else 0)      # TFS, TNF
            if self.rx:
                v |= (1 << 3) | (min(len(self.rx) - 1, 15) << 12)   # RNE, RFL
                if len(self.rx) >= 8:
                    v |= 1 << 6                    # RFS
            if self.overrun:
                v |= 1 << 7
            return v
        if off == SSDR:
            return self.rx.popleft() if self.rx else 0
        return self.regs.get(off, 0)

    def write(self, off, size, v):
        if off == SSDR:
            width = (self.regs.get(SSCR0, 0) & 0xf) + 1
            nbytes = max(1, (width + 7) // 8) if width > 8 else 1
            resp = 0
            for i in range(nbytes):
                b = (v >> (8 * (nbytes - 1 - i))) & 0xff
                r = self.device.xfer(b) if self.device else 0xff
                resp = (resp << 8) | r
            if len(self.rx) >= 16:
                self.rx.popleft()
                self.overrun = True
            self.rx.append(resp)
            return
        if off == SSSR:
            if v & (1 << 7):
                self.overrun = False
            return
        if off == SSCR0 and not v & (1 << 7):
            self.rx.clear()             # clearing SSE resets the port and empties its FIFOs
            self.overrun = False
        self.regs[off] = v
