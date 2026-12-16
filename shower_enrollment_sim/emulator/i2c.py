"""88MW30x I2C controllers (a DesignWare APB I2C core) and the chips on the controller's bus."""
from collections import deque

from .machine import Device

CON, TAR, DATA_CMD = 0x00, 0x04, 0x10
INTR_STAT, INTR_MASK, RAW_INTR_STAT = 0x2c, 0x30, 0x34
CLR_INTR, CLR_TX_ABRT, CLR_STOP_DET = 0x40, 0x54, 0x60
ENABLE, STATUS, TXFLR, RXFLR = 0x6c, 0x70, 0x74, 0x78
TX_ABRT_SOURCE, ENABLE_STATUS = 0x80, 0x9c

R_RX_FULL, R_TX_EMPTY, R_TX_ABRT, R_STOP_DET = 1 << 2, 1 << 4, 1 << 6, 1 << 9


class RegisterChip:
    """An I2C chip addressed as: first written byte = register pointer, then data. The pointer
    auto-increments on reads and writes."""
    name = 'chip'

    def __init__(self):
        self.mem = bytearray(256)
        self.ptr = 0

    def on_write(self, data):
        if not data:
            return
        self.ptr = data[0]
        for b in data[1:]:
            self.write_reg(self.ptr, b)
            self.ptr = (self.ptr + 1) & 0xff

    def on_read(self, n):
        out = bytes(self.read_reg((self.ptr + i) & 0xff) for i in range(n))
        self.ptr = (self.ptr + n) & 0xff
        return out

    def read_reg(self, r):
        return self.mem[r]

    def write_reg(self, r, v):
        self.mem[r] = v


class I2c(Device):
    def __init__(self, m, name, base, size, chips=None):
        super().__init__(m, base, size)
        self.name = name
        self.chips = chips if chips is not None else {}     # 7-bit address -> chip
        self.rx = deque()
        self.wbuf = bytearray()
        self.raw = R_TX_EMPTY
        self.enabled = 0
        self.abort = 0
        self.seen = set()

    def _target(self):
        return self.regs.get(TAR, 0) & 0x7f

    def _finish_write(self):
        if self.wbuf:
            chip = self.chips.get(self._target())
            if chip:
                chip.on_write(bytes(self.wbuf))
            self.wbuf.clear()

    def read(self, off, size):
        if off == DATA_CMD:
            return self.rx.popleft() if self.rx else 0
        if off == STATUS:
            v = 0x2 | 0x4                       # TFNF, TFE
            if self.rx:
                v |= 0x8                        # RFNE
            return v
        if off == RXFLR:
            return len(self.rx)
        if off == TXFLR:
            return 0
        if off == RAW_INTR_STAT:
            return self.raw | (R_RX_FULL if self.rx else 0)
        if off == INTR_STAT:
            return (self.raw | (R_RX_FULL if self.rx else 0)) & self.regs.get(INTR_MASK, 0)
        if off == ENABLE_STATUS:
            return self.enabled & 1
        if off == TX_ABRT_SOURCE:
            return self.abort
        if off in (CLR_INTR, CLR_TX_ABRT, CLR_STOP_DET) or 0x40 <= off <= 0x68:
            if off in (CLR_INTR, CLR_TX_ABRT):
                self.raw &= ~R_TX_ABRT
                self.abort = 0
            if off in (CLR_INTR, CLR_STOP_DET):
                self.raw &= ~R_STOP_DET
            return 0
        return self.regs.get(off, 0)

    def write(self, off, size, v):
        if off == DATA_CMD:
            addr = self._target()
            chip = self.chips.get(addr)
            if addr not in self.seen:
                self.seen.add(addr)
                self.m.log(f'[{self.name}] first access to address {addr:#04x}'
                           f' ({chip.name if chip else "nothing there"})')
            if chip is None:
                self.raw |= R_TX_ABRT | R_STOP_DET
                self.abort = 1                  # 7-bit address not acknowledged
                return
            if v & 0x100:                       # read command
                self._finish_write()
                self.rx.extend(chip.on_read(1))
            else:
                self.wbuf.append(v & 0xff)
            if v & 0x200:                       # STOP
                self._finish_write()
                self.raw |= R_STOP_DET
            return
        if off == ENABLE:
            self.enabled = v & 1
            if not self.enabled:
                self._finish_write()
        if off == TAR:
            self._finish_write()
        self.regs[off] = v


class LedDriver(RegisterChip):
    """The LED driver at 0x66 (ledTask): writes [register, level], level 0-63."""
    name = 'led driver'

    def __init__(self):
        super().__init__()
        self.changes = 0

    def write_reg(self, r, v):
        if self.mem[r] != v:
            self.changes += 1
        self.mem[r] = v


class Pca9555(RegisterChip):
    """16-bit I/O expander (registers: 0-1 input, 2-3 output, 4-5 polarity, 6-7 config).
    The buttons are on its inputs; its open-drain INT output goes low when an input changes and
    is released when the input port is read."""
    name = 'io expander (PCA9555-type)'

    def __init__(self, on_int=None):
        super().__init__()
        self.inputs = 0xffff               # pulled up: buttons read 1 when released
        self.mem[6] = self.mem[7] = 0xff   # all inputs after reset
        self.on_int = on_int               # fn(level) for the INT line (active low)
        self.int_active = False

    def read_reg(self, r):
        if r in (0, 1):
            v = (self.inputs >> (8 * r)) & 0xff
            v ^= self.mem[4 + r]
            if self.int_active:
                self.int_active = False
                if self.on_int:
                    self.on_int(1)
            return v
        return self.mem[r]

    def set_inputs(self, value):
        if value != self.inputs:
            self.inputs = value & 0xffff
            if not self.int_active:
                self.int_active = True
                if self.on_int:
                    self.on_int(0)

    def set_bit(self, bit, level):
        v = self.inputs | (1 << bit) if level else self.inputs & ~(1 << bit)
        self.set_inputs(v)
