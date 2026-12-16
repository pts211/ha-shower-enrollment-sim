"""The controller's external SPI NOR flash, the QSPI controller in front of it, and a builder for
a flash image with a WMSDK partition table.

The real flash layout of a TS3304 has not been read; the one built here only has to satisfy the
firmware: a partition table at 0x4000/0x5000 naming the partitions the firmware asks for.
"""
import struct
from pathlib import Path

from .machine import Device

SECTOR = 0x1000


def soft_crc32(data, crc=0):
    """WMSDK soft_crc32: reflected 0xEDB88320, given initial value, no final xor."""
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
    return crc


# type numbers: enum flash_comp in WMSDK partition.h
FC_BOOT2, FC_FW, FC_WLAN_FW, FC_FTFS, FC_PSM, FC_USER_APP = range(6)


def build_layout(size, parts):
    """parts: list of (type, name, start, length). Returns the 4 KiB table sector."""
    hdr = struct.pack('<IHHI', 0x54504D57, 1, len(parts), 1)
    hdr += struct.pack('<I', soft_crc32(hdr))
    ents = b''.join(struct.pack('<BB8s2xIII', t, 0, n.encode(), s, l, 1) for t, n, s, l in parts)
    blob = hdr + ents + struct.pack('<I', soft_crc32(ents))
    return blob + b'\xff' * (SECTOR - len(blob))


def default_layout(image_path, rpkg_path=None, wfw_path=None, size=8 << 20):
    """A layout big enough for 3.3.x: two firmware slots, two resource-package slots."""
    parts = [
        (FC_BOOT2, 'boot2', 0x000000, 0x004000),
        (FC_PSM, 'psm', 0x006000, 0x010000),
        (FC_FW, 'mcufw', 0x020000, 0x0e0000),
        (FC_FW, 'mcufw', 0x100000, 0x0e0000),
        (FC_FTFS, 'ftfs', 0x1e0000, 0x100000),
        (FC_FTFS, 'ftfs', 0x2e0000, 0x100000),
        (FC_WLAN_FW, 'wififw', 0x3e0000, 0x080000),
        (FC_WLAN_FW, 'wififw', 0x460000, 0x080000),
        (FC_USER_APP, 'fwbuf', 0x4e0000, 0x040000),
        (FC_USER_APP, 'mfg', 0x520000, 0x001000),
        (FC_USER_APP, 'ed_data', 0x521000, 0x001000),
        (FC_USER_APP, 'rsa', 0x522000, 0x001000),
        (FC_USER_APP, 'fwupg', 0x523000, 0x001000),
        (FC_USER_APP, 'upart', 0x524000, 0x010000),
    ]
    flash = bytearray(b'\xff' * size)
    table = build_layout(size, parts)
    flash[0x4000:0x5000] = table
    flash[0x5000:0x6000] = table

    def put(start, path):
        if path:
            data = Path(path).read_bytes()
            flash[start:start + len(data)] = data

    put(0x020000, image_path)        # the active firmware slot holds the running image
    put(0x1e0000, rpkg_path)
    put(0x3e0000, wfw_path)
    return flash, parts


class SpiFlash:
    """A generic SPI NOR flash (Winbond W25Q64-like)."""
    JEDEC = bytes([0xEF, 0x40, 0x17])

    def __init__(self, data, path=None):
        self.data = data
        self.path = path              # if set, writes are saved here
        self.wel = False
        self.dirty = False
        self.writes = 0

    def save(self):
        if self.path and self.dirty:
            Path(self.path).write_bytes(self.data)
            self.dirty = False

    def transact(self, cmd, addr, out, nread):
        """One chip-select cycle. out: bytes written after the header. Returns bytes read."""
        a = addr % len(self.data)
        if cmd in (0x03, 0x0B, 0x3B, 0x6B, 0xBB, 0xEB):
            return bytes(self.data[a:a + nread])
        if cmd == 0x9F:
            return (self.JEDEC * (nread // 3 + 1))[:nread]
        if cmd in (0x90, 0xAB):
            return bytes([0xEF, 0x16] * nread)[:nread]
        if cmd == 0x4B:  # unique ID
            return bytes(range(nread))
        if cmd in (0x05, 0x35, 0x15):
            return bytes([0x02 if (cmd == 0x05 and self.wel) else 0x00] * nread)
        if cmd == 0x06:
            self.wel = True
        elif cmd == 0x04:
            self.wel = False
        elif cmd in (0x02, 0x32):
            if self.wel:
                page = a & ~0xff
                for i, b in enumerate(out):
                    p = page | ((a + i) & 0xff)
                    self.data[p] &= b
                self.dirty, self.wel = True, False
                self.writes += 1
        elif cmd in (0x20, 0x52, 0xD8):
            if self.wel:
                n = {0x20: 0x1000, 0x52: 0x8000, 0xD8: 0x10000}[cmd]
                s = a & ~(n - 1)
                self.data[s:s + n] = b'\xff' * n
                self.dirty, self.wel = True, False
        elif cmd in (0xC7, 0x60):
            if self.wel:
                self.data[:] = b'\xff' * len(self.data)
                self.dirty, self.wel = True, False
        return bytes(nread)


class Qspi(Device):
    """88MW30x QSPI controller (regs: WMSDK qspi_reg.h)."""
    CNTL, CONF, DOUT, DIN, INSTR, ADDR, RDMODE, HDRCNT, DINCNT = range(0, 0x24, 4)

    def __init__(self, m, name, base, size, flash):
        super().__init__(m, base, size)
        self.name = name
        self.flash = flash
        self.regs = {self.CONF: 0}
        self.ss = False
        self.started = False
        self.rw = 0
        self.out = bytearray()
        self.rbuf = b''
        self.rpos = 0
        self._consumed = 0

    def _hdr(self):
        h = self.regs.get(self.HDRCNT, 0)
        return h & 3, (h >> 4) & 7, (h >> 8) & 3, (h >> 12) & 3

    def read(self, off, size):
        if off == self.CNTL:
            v = (1 if self.ss else 0) | 2 | 0x40          # XFER_RDY, WFIFO_EMPTY
            if self.rpos >= len(self.rbuf) and not (self.started and self.rw == 0):
                v |= 0x10                                  # RFIFO_EMPTY
            return v
        if off == self.CONF:
            v = self.regs.get(self.CONF, 0) & ~(1 << 9)    # FIFO_FLUSH completes at once
            if not self.started:
                v &= ~(1 << 15)
            return v
        if off == self.DIN:
            if self.rpos >= len(self.rbuf):
                self._fill_more()
            if size == 4 and self.regs.get(self.CONF, 0) & (1 << 5):
                b = self.rbuf[self.rpos:self.rpos + 4]
                self.rpos += 4
                return int.from_bytes(b.ljust(4, b'\0'), 'little')
            b = self.rbuf[self.rpos] if self.rpos < len(self.rbuf) else 0
            self.rpos += 1
            return b
        if off in (0x2c, 0x34):
            return 0x3 | 0x40
        return self.regs.get(off, 0)

    def _command(self):
        ic, ac, _rc, _dc = self._hdr()
        instr = self.regs.get(self.INSTR, 0)
        addr = self.regs.get(self.ADDR, 0)
        if ic:
            return instr & 0xff, addr if ac else 0, bytes(self.out)
        # the command went out through DOUT
        raw = bytes(self.out)
        if not raw:
            return None, 0, b''
        cmd = raw[0]
        if cmd in (0x02, 0x32, 0x20, 0x52, 0xD8, 0x03, 0x0B) and len(raw) >= 4:
            return cmd, int.from_bytes(raw[1:4], 'big'), raw[4:]
        return cmd, 0, raw[1:]

    def _fill_more(self):
        cmd, addr, _out = self._command()
        if cmd is None:
            self.rbuf, self.rpos = b'\0' * 4, 0
            return
        cnt = self.regs.get(self.DINCNT, 0) or 256
        self.rbuf = self.flash.transact(cmd, addr + self._consumed, b'', cnt)
        self._consumed += cnt
        self.rpos = 0

    def write(self, off, size, v):
        if off == self.CNTL:
            ss = bool(v & 1)
            if self.ss and not ss:
                self._end()
            self.ss = ss
            self.regs[off] = v
            return
        if off == self.CONF:
            if v & (1 << 9):
                self.out.clear()
                self.rbuf, self.rpos = b'', 0
            if v & (1 << 15) and not self.started:
                self.started = True
                self.rw = (v >> 13) & 1
                self.out.clear()
                self.rbuf, self.rpos, self._consumed = b'', 0, 0
                if self.rw == 0:
                    self._fill_more()
            if v & (1 << 14) and self.started:
                self._end()
            self.regs[off] = v & ~((1 << 14) | (1 << 9))
            if not self.started:
                self.regs[off] &= ~(1 << 15)
            return
        if off == self.DOUT:
            if size == 4 and self.regs.get(self.CONF, 0) & (1 << 5):
                self.out += struct.pack('<I', v)
            else:
                self.out.append(v & 0xff)
            return
        self.regs[off] = v

    def _end(self):
        if self.started and self.rw == 1:
            cmd, addr, out = self._command()
            if cmd is not None:
                self.flash.transact(cmd, addr, out, 0)
        self.started = False
        self.out.clear()


class Crc(Device):
    """88MW30x CRC engine. Every mode computes WMSDK's soft_crc32: the partition table check only
    needs the firmware's own CRCs to agree with the ones the flash builder wrote."""

    def __init__(self, m, name, base, size):
        super().__init__(m, base, size)
        self.name = name
        self.stream = bytearray()

    def read(self, off, size):
        if off == 0x1c:                              # RESULT
            return soft_crc32(bytes(self.stream))
        if off in (0x0, 0x4):                        # ISR / IRSR: done
            return 1
        return self.regs.get(off, 0)

    def write(self, off, size, v):
        if off == 0x18:                              # STREAM_IN
            self.stream += v.to_bytes(4, 'little')
            n = self.regs.get(0x14, 0) + 1           # STREAM_LEN_M1
            del self.stream[n:]
            return
        if off == 0x10 and v & 1:                    # CTRL.ENABLE starts a new stream
            self.stream.clear()
        self.regs[off] = v
