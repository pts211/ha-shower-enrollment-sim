"""The TS3304 controller board: the 88MW30x's peripherals and what is wired to them."""
import struct
from functools import lru_cache

from unicorn.arm_const import UC_ARM_REG_R6, UC_ARM_REG_SP

from .machine import Device, Machine

# name, base, size  (WMSDK 3.3.33 drivers/mw300/mw300.h)
PERIPHERALS = [
    ('dma', 0x44000000, 0x1000), ('usb', 0x44001000, 0x1000), ('sdio', 0x44002000, 0x1000),
    ('flashc', 0x44003000, 0x1000), ('aes', 0x44004000, 0x1000), ('crc', 0x44005000, 0x1000),
    ('i2c0', 0x46000000, 0x10000), ('qspi0', 0x46010000, 0x10000), ('ssp0', 0x46020000, 0x10000),
    ('uart0', 0x46040000, 0x10000), ('gpio', 0x46060000, 0x10000), ('gpt0', 0x46070000, 0x10000),
    ('gpt1', 0x46080000, 0x10000), ('rc32m', 0x460A0000, 0x10000), ('adc', 0x460B0000, 0x10000),
    ('uart1', 0x460C0000, 0x10000), ('ssp1', 0x460D0000, 0x10000),
    ('ssp2', 0x48000000, 0x10000), ('pinmux', 0x48010000, 0x10000), ('uart2', 0x48020000, 0x10000),
    ('wdt', 0x48040000, 0x10000), ('i2c1', 0x48050000, 0x10000), ('gpt2', 0x48070000, 0x10000),
    ('gpt3', 0x48080000, 0x10000), ('rtc', 0x48090000, 0x10000), ('pmu', 0x480A0000, 0x10000),
    ('sysctrl', 0x480B0000, 0x10000),
]
NVRAM = 0x480C0000        # 4 KiB battery-backed RAM; the firmware keeps a console log ring in it


class NvramConsole:
    """Follows the console log the firmware writes into NVRAM: head index at +0x44, text from
    +0x48 to the end of the 4 KiB."""
    START, END = 0x48, 0x1000

    def __init__(self, m, out):
        self.m, self.out = m, out
        self.pos = None
        self.line = ''

    def tick(self, now):
        head = int.from_bytes(self.m.uc.mem_read(NVRAM + 0x44, 4), 'little')
        if not (self.START <= head < self.END):
            return
        if self.pos is None:
            self.pos = self.START
        if head == self.pos:
            return
        if head > self.pos:
            chunk = bytes(self.m.uc.mem_read(NVRAM + self.pos, head - self.pos))
        else:
            chunk = bytes(self.m.uc.mem_read(NVRAM + self.pos, self.END - self.pos)) + \
                bytes(self.m.uc.mem_read(NVRAM + self.START, head - self.START))
        self.pos = head
        self.line += chunk.decode('latin-1')
        *lines, self.line = self.line.replace('\r', '').split('\n')
        for ln in lines:
            self.out(ln)


# Bits that read as set regardless of what was written: "ready", "done" and "locked" flags that
# real hardware raises by itself. (device, offset) -> mask.
READY_BITS = {
    ('pmu', 0x118): 0x70,          # WLAN_CTRL: REFCLK_SYS/AUD/USB_RDY
    ('pmu', 0x028): 0x5d,          # CLK_RDY: PLL, RC32M, X32K, PLL_AUDIO, XTAL32M
    ('pmu', 0x03c): 1 << 26,       # SFLL_CTRL0: SFLL_LOCK
    ('pmu', 0x044): 0x82,          # PWR_STAT: V12_LDO_RDY, AV18_RDY
    ('pmu', 0x058): 0x4,           # AUPLL_LOCK
    ('pmu', 0x0bc): 0x3,           # RC32K_CTRL1: CAL_DONE, RDY
    ('pmu', 0x0c0): 0x1,           # XTAL32K_CTRL: X32K_RDY
    ('pmu', 0x0c4): 0x2,           # PMIP_CMP_CTRL: COMP_RDY
    ('pmu', 0x0c8): 1 << 9,        # BRNDET_AV18_RDY
    ('pmu', 0x0d0): (1 << 1) | (1 << 11),
    ('pmu', 0x0d4): 1 << 6,
    ('rc32m', 0x004): 0x3,         # STATUS: CLK_RDY, CAL_DONE
    ('adc', 0x030): 0x1, ('adc', 0x038): 0x1,            # ISR / IRSR: conversion ready
    ('adc', 0x02c): 0x2,                                 # STATUS: FIFO not empty
}


class Generic(Device):
    def __init__(self, m, name, base, size):
        super().__init__(m, base, size)
        self.name = name

        self._last, self._repeat = None, 0

    def read(self, off, size):
        mask = READY_BITS.get((self.name, off), 0)
        v = self.regs.get(off, 0) | mask
        # A status bit polled many times in a row is being waited on in whichever direction we
        # are not showing: give the opposite value once.
        if off == self._last:
            self._repeat += 1
            if mask and self._repeat % 64 == 0:
                v ^= mask
        else:
            self._last, self._repeat = off, 0
        return v


def build(image, rpkg=None, wfw=None, flash_file=None, overrides=None, console=print,
          offline=True, native_math=False, **kw):
    """flash_file: keep the virtual flash (settings, PSM) in this file between runs."""
    from pathlib import Path
    from . import flash as fl
    m = Machine(image, **kw)
    if flash_file and Path(flash_file).exists():
        data = bytearray(Path(flash_file).read_bytes())
    else:
        data, _parts = fl.default_layout(image, rpkg, wfw)
    m.flash = fl.SpiFlash(data, flash_file)
    m.uc.mem_map(NVRAM, 0x1000)
    m.console_lines = []
    def _out(line):
        m.console_lines.append(line)
        if console:
            console(line)
    m.console = NvramConsole(m, _out)
    m.devices.append(m.console)
    from . import i2c, timers
    m.leds = i2c.LedDriver()
    m.iox = i2c.Pca9555(on_int=lambda level: m.gpio.drive(IOX_INT_PIN, level) if IOX_INT_PIN is not None else None)
    m.i2c_chips = {0: {0x66: m.leds, 0x20: m.iox}, 1: {}}
    devs = {'qspi0': lambda m_, n, b, s: fl.Qspi(m_, n, b, s, m.flash), 'crc': fl.Crc,
            'i2c0': lambda m_, n, b, s: i2c.I2c(m_, n, b, s, m.i2c_chips[0]),
            'i2c1': lambda m_, n, b, s: i2c.I2c(m_, n, b, s, m.i2c_chips[1]),
            'rtc': lambda m_, n, b, s: timers.Timer(m_, n, b, s, 32768)}
    from . import gpio, spi, eve
    m.eve = eve.Eve(log=m.log)
    devs['gpio'] = gpio.Gpio
    from . import uart, valve
    m.valve = valve.Valve(lambda data: m.uart0.feed(data), m.now, log=m.log)
    devs['uart0'] = lambda m_, n, b, s: uart.Uart(m_, n, b, s, m.valve)   # RS-485 to the valve
    devs['uart1'] = uart.Uart
    devs['uart2'] = uart.Uart
    devs['ssp1'] = lambda m_, n, b, s: spi.Ssp(m_, n, b, s, m.eve)
    for g in ('gpt0', 'gpt1', 'gpt2', 'gpt3'):
        devs[g] = lambda m_, n, b, s: timers.Timer(m_, n, b, s, 32_000_000)
    devs.update(overrides or {})
    for name, base, size in PERIPHERALS:
        cls = devs.get(name)
        dev = cls(m, name, base, size) if cls else Generic(m, name, base, size)
        m.add_device(dev)
        setattr(m, name, dev)
    _wire(m)
    if not native_math:
        _accelerate_multiply(m)
    m.setup_complete = False
    if offline:
        # After setup, uFrameworkStart would try HomeKit/WLAN initialization and
        # wait for a network task that cannot start on this board. Leave WLAN down.
        def offline_start(m_):
            m_.log('[board] offline: skipping HomeKit and WLAN startup')
            m_.setup_complete = True
            return 0
        m.hle(0x1f008abc, offline_start)
    m.install_preempt_points()
    m.set_idle(0x1f03a9a0)      # return of the idle hook that prvIdleTask calls every loop
    return m


def _wire(m):
    """Board wiring found by watching the firmware: which GPIO does what."""
    seen = set()

    def watch(pin):
        def fn(level):
            if pin not in seen:
                seen.add(pin)
                m.log(f'[gpio] pin {pin} first driven to {level}')
            if pin == EVE_CS_PIN:
                m.eve.select(level == 0)
        return fn
    for pin in range(64):
        m.gpio.on_change(pin, watch(pin))
    # the expander's INT line is open-drain with a pull-up: idle high
    m.gpio.inp[IOX_INT_PIN >> 5] |= 1 << (IOX_INT_PIN & 31)

    # FLASH_Read(readMode, address, buffer, num) from WMSDK mw300_flash.c, in RAM at 0x1006ec:
    # copy straight from the virtual flash instead of driving the QSPI controller byte by byte
    def flash_read(m_):
        addr, buf, num = m_.arg(1), m_.arg(2), m_.arg(3)
        data = m_.flash.data
        a = addr % len(data)
        m_.uc.mem_write(buf, bytes(data[a:a + num]))
        return num
    m.hle(0x001006ec, flash_read)

    # The localization scanner rewinds the .strings file for every label and
    # reads it one byte at a time. Position the open FTFS file at the matching
    # line or EOF. The firmware still parses the value and handles missing keys.
    m.watch(0x1f00d902, _seek_label)

    # One FIFO submission per drawing command (over 1,200 per home frame).
    # Avoid four separate SPI transfers per command while the FIFO has space.
    def submit(m_):
        buf, length = m_.arg(1), m_.arg(2)
        if ((length + 3) & ~3) > m_.eve.reg('CMDB_SPACE'):
            return m_.NOT_HANDLED
        m_.eve.submit(m_.uc.mem_read(buf, length))
        return 0
    m.hle(0x1f015a30, submit)

    # The SSP driver's transfer routines, for the display port only (ssp1 = port 1): clock the
    # bytes straight through the display model instead of polling the SSP registers per byte.
    #   0x1f0579c8 (mdev, tx, rx, len, readback)   0x1f057d80 (mdev, rx, len)
    def ssp_port_ok(m_):
        mdev = m_.arg(0)
        port = m_.uc.mem_read(mdev + 0xc, 1)[0]
        cfg = int.from_bytes(m_.uc.mem_read(mdev + 0x10, 4), 'little')
        width = m_.uc.mem_read(cfg + 0x25, 1)[0]
        flags = m_.uc.mem_read(cfg + 0x24, 1)[0]
        return port == 1 and width == 0 and not flags & 0x5     # 8-bit, no DMA/interrupts

    def ssp_write(m_):
        if not ssp_port_ok(m_):
            return m_.NOT_HANDLED
        tx, rx, n = m_.arg(1), m_.arg(2), m_.arg(3)
        data = bytes(m_.uc.mem_read(tx, n)) if tx else bytes(n)
        out = bytes(m_.eve.xfer(b) for b in data)
        if rx:
            m_.uc.mem_write(rx, out)
        return n

    def ssp_read(m_):
        if not ssp_port_ok(m_):
            return m_.NOT_HANDLED
        rx, n = m_.arg(1), m_.arg(2)
        m_.uc.mem_write(rx, bytes(m_.eve.xfer(0) for _ in range(n)))
        return n
    m.hle(0x1f0579c8, ssp_write)
    m.hle(0x1f057d80, ssp_read)

    # the firmware's fatal-error report: (message, source file, line, code)
    m.watch(0x1f002b24, lambda m_: m_.log(
        f'** firmware error: {m_.cstr(m_.arg(0))} ({m_.cstr(m_.arg(1)).split("/")[-1]}:'
        f'{m_.arg(2)}) code {m_.arg(3):#x}'))


def _accelerate_multiply(m):
    """Speed up the large-integer arithmetic used by the first-boot prime search.

    Leave the RNG, candidate selection, primality tests, key encoding and storage
    to the firmware. This is for the offline model only, not constant-time crypto.
    """
    @lru_cache(maxsize=1)
    def inverse(modulus):
        return pow(1 << 1024, -1, modulus)

    def multiply(m_):
        # mbedTLS MPI: sign, allocated 32-bit limbs, little-endian magnitude pointer.
        # Only handle the normal 1024-bit Montgomery product A = A * B / R mod N.
        uc = m_.uc
        n, np = struct.unpack('<II', uc.mem_read(m_.arg(2) + 4, 8))
        if n != 32:
            return m_.NOT_HANDLED
        an, ap = struct.unpack('<II', uc.mem_read(m_.arg(0) + 4, 8))
        bn, bp = struct.unpack('<II', uc.mem_read(m_.arg(1) + 4, 8))
        scratch = m_._rd(uc.reg_read(UC_ARM_REG_SP))
        tn, tp = struct.unpack('<II', uc.mem_read(scratch + 4, 8))
        if an < n + 1 or tn < n + 1 or not tp or not bn:
            return m_.NOT_HANDLED
        modulus = int.from_bytes(uc.mem_read(np, 128), 'little')
        if not modulus & 1:
            return m_.NOT_HANDLED
        a = int.from_bytes(uc.mem_read(ap, 128), 'little')
        b = int.from_bytes(uc.mem_read(bp, min(n, bn) * 4), 'little')
        product = (a * b * inverse(modulus)) % modulus
        uc.mem_write(ap, product.to_bytes(132, 'little'))
        m_.stats['montgomery'] += 1
        return 0

    m.hle(0x1f067986, multiply)


def _seek_label(m):
    handle = m._rd(0x20002aec)
    offset, length, pos, fs = struct.unpack('<4I', m.uc.mem_read(handle, 16))
    if pos:  # already scanning
        return
    base = m._rd(fs + 0x120) + 24 + offset
    data = m.flash.data[base:base + length]
    key = m.cstr(m.uc.reg_read(UC_ARM_REG_R6)).encode('latin-1')
    # Only skip whole lines. A suffix such as settings-language.english
    # must not match language.english.
    quoted = b'"' + key + b'"'
    if data.startswith(quoted):
        return
    index = data.find(b'\n' + quoted)
    m.uc.mem_write(handle + 8, struct.pack('<I', length if index < 0 else index + 1))


EVE_CS_PIN = 43
# Buttons: expander inputs 0-8, active low (button task at 0x1f0155a4: 50 ms-5 s = short press,
# 5 s or more = long press). Roles found so far by pressing them in the emulator:
BUTTONS = {0: 'Back', 3: 'Next', 6: 'Up', 7: 'Down'}   # setup screens; see knowledge/hardware.md
SHOWER_BUTTONS = {0: 'Outlet 1', 1: 'Outlet 2', 2: 'Outlet 3', 3: 'Outlet 4',
                  4: 'Preset 1', 5: 'Preset 2', 6: 'Up', 7: 'Down', 8: 'On/Off'}
IOX_INT_PIN = 24
