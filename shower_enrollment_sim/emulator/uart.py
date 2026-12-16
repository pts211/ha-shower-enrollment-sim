"""88MW30x UART (PXA-style 16550 registers, WMSDK uart_reg.h) with an optional attached device.

Unlike a 16550, the transmit interrupt is level-triggered on the FIFO level and reading IIR does
not clear it; the firmware's interrupt handler reads IIR twice and depends on that.

The attached device gets every transmitted byte through device.rx_byte(byte) and answers by
calling uart.feed(bytes). Bytes from the device are available immediately: the firmware's RS-485
driver reads the valve's reply without waiting.
"""
from collections import deque

from .machine import Device

RBR, IER, IIR, LCR, MCR, LSR, MSR, SCR, ISR, RFOR = 0x0, 0x4, 0x8, 0xc, 0x10, 0x14, 0x18, 0x1c, 0x20, 0x24
IRQ = {'uart0': 18, 'uart1': 19, 'uart2': 20}


class Uart(Device):
    def __init__(self, m, name, base, size, device=None):
        super().__init__(m, base, size)
        self.name = name
        self.device = device
        self.rx = deque()
        self.tx_log = bytearray()
        self.irq = IRQ.get(name)
        self.regs = {LCR: 0, IER: 0}
        self.thre = False          # 'transmitter empty' interrupt latched (16550 semantics)
        self.tx_fifo = 0           # bytes still being shifted out
        self.tx_done_at = 0.0      # when the last of them has gone

    def feed(self, data):
        self.rx.extend(data)
        self._update_irq()

    def _dlab(self):
        return self.regs.get(LCR, 0) & 0x80

    def _irq_cause(self):
        ier = self.regs.get(IER, 0)
        if ier & 1 and self.rx:
            return 0x4 | (0x8 if len(self.rx) < 8 else 0)   # rx data (with timeout flag)
        if ier & 2 and self.tx_fifo < 8:
            return 0x2              # PXA UART: TX request is level-triggered on FIFO level
        return None

    def _update_irq(self):
        if self.irq is not None and self._irq_cause() is not None:
            self.m.scs.set_pending(self.irq)

    def char_time(self):
        div = (self.regs.get(('dl', IER), 0) << 8) | self.regs.get(('dl', RBR), 0)
        baud = 14_745_600 / (16 * div) if div else 115200
        return 10.0 / baud

    def tick(self, now):
        if self.tx_fifo and now >= self.tx_done_at:
            self.tx_fifo = 0
            self.thre = True                                # FIFO drained: THR empty again
        self._update_irq()

    def next_event(self):
        return self.tx_done_at if self.tx_fifo else None

    def read(self, off, size):
        if off == RBR and not self._dlab():
            v = self.rx.popleft() if self.rx else 0
            # If the line is still asserted, the NVIC must see it again at
            # exception return. Waiting for the next device tick between bytes
            # lets the reader run with only part of a buffered reply.
            self._update_irq()
            return v
        if off == IIR and not self._dlab():
            cause = self._irq_cause()
            return 0xc0 | (cause if cause is not None else 1)
        if off == LSR:
            self.tick(self.m.now())
            v = 1 if self.rx else 0                           # DR
            if self.tx_fifo < 16:
                v |= 0x20                                     # TDRQ: room in the FIFO
            if not self.tx_fifo:
                v |= 0x40                                     # TEMT
            return v
        if off == RFOR:
            return min(len(self.rx), 63)
        if off == MSR:
            return 0x30
        return self.regs.get(off, 0) if not (self._dlab() and off in (RBR, IER)) else \
            self.regs.get(('dl', off), 0)

    def write(self, off, size, v):
        if self._dlab() and off in (RBR, IER):
            self.regs[('dl', off)] = v
            return
        if off == RBR:
            b = v & 0xff
            self.tx_log.append(b)
            if len(self.tx_log) > 4096:
                del self.tx_log[:2048]
            if self.device:
                self.device.rx_byte(b)
            now = self.m.now()
            self.tx_done_at = max(now, self.tx_done_at if self.tx_fifo else now) + self.char_time()
            self.tx_fifo += 1
            self.thre = False                               # THRE again once it has gone out
            self._update_irq()       # still below the TX threshold?
            return
        if off == IIR:          # FCR
            if v & 2:
                self.rx.clear()
            self.regs['fcr'] = v
            return
        if off == IER and v & 2 and not self.tx_fifo:
            self.thre = True    # a 16550 re-raises THRE on any IER write with TIE set and THR empty
        self.regs[off] = v
        if off == IER:
            self._update_irq()
