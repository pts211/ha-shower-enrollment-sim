"""lwIP socket boundary used by the original Moen client. Only two local TLS listeners."""
import hashlib
import secrets
import socket
import struct
import time

from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_R3

from .levels import BUILT_IMAGES, STOCK, _bl
from .machine import XIP, SRAM0, SRAM1

HOST = '127.0.0.1'
DNS = {'www.moen-iot.com': 1, 'moen-iot.herokuapp.com': 1, 'ws-us2.pusher.com': 2}
SERIAL = '9990001'
SCRATCH = 0x21001000
START = 0x1fe10000
WAIT = START + 32
CHOOSE = START + 64
READ = 0x1f03de0c
TICK = 0x1f015480
SCAN_RETURN = 0x1f0155c3
# The bench builds retain all of the original network call sites.
# Only the stock digest is eligible for the in-memory levels loader.
SUPPORTED_IMAGES = {
    **{key: version for key, (version, _) in BUILT_IMAGES.items()},
    STOCK: '3.3.0',
    '0ccd307922a40647ebccb0e231ea28ef8c002f0b5c36c30d25baaeab22d86ec9': '3.3.2',
    '2d1ddd6101bccb32a779c72afb1848ca59755b50441135ed78127b20a6ffaaae': '3.3.3',
}


def ram(ptr, size):
    return 0 < size <= 65536 and any(
        base <= ptr < ptr + size <= base + length for base, length in (SRAM0, SRAM1))


class Network:
    """Use the stock tasks, HTTP, TLS, WebSockets and RPC implementation above lwIP."""

    def __init__(self, m, ports, factory, notify=None):
        digest = hashlib.sha256(m.uc.mem_read(XIP[0], m.image_size)).hexdigest()
        if m.now() or digest not in SUPPORTED_IMAGES:
            raise ValueError('Local Moen mode requires unmodified 3.3.0 or a pinned bench build before boot')
        self.version = SUPPORTED_IMAGES[digest]
        self.factory = factory
        self.notify = notify
        self.ports = ports
        self.socks = {}
        self.timeouts = {}
        self.deadlines = {}
        self.started = False
        self.online = True
        m.uc.mem_map(SCRATCH, 4096)
        # Only the virtual CPU sees these two thunks, outside the image. On the first
        # scan after setup, sync UTC and let the firmware check its own PSM.
        # Choose a master event based on that result, then resume the scan.
        m.uc.mem_write(START, _bl(START, 0x1f0088b4) + _bl(START + 4, 0x1f010064)
                       + _bl(START + 8, CHOOSE) + _bl(START + 12, 0x1f003904)
                       + _bl(START + 16, TICK)
                       + bytes.fromhex('dff800f0') + struct.pack('<I', SCAN_RETURN))
        # lwip_read takes three args. Carry its return address in r3. Sleep inside
        # FreeRTOS while waiting for TCP so the UI, timers and UART keep running.
        # push {r0-r3}, movs r0,#20, bl sleep_ms, pop {r0-r3}, mov lr,r3, ldr.w pc,[pc]
        m.uc.mem_write(WAIT, bytes.fromhex('0fb41420') + _bl(WAIT + 4, 0x1f03bee0)
                       + bytes.fromhex('0fbc9e46dff800f0') + struct.pack('<I', READ | 1))
        m.hle(0x1f028450, self.read_factory)
        m.hle(TICK, self.start)
        m.hle(CHOOSE, self.choose)
        m.hle(0x1f035b48, lambda _: -1)  # no radio signal measurements
        m.hle(0x1f035960, self.no_wlan)
        m.hle(0x1f03cec0, self.lookup)
        m.hle(0x1f03dff4, self.open)
        m.hle(0x1f03dacc, self.connect)
        m.hle(0x1f03da74, self.close)
        m.hle(0x1f03df64, self.send)
        m.hle(READ, self.read)
        m.hle(0x1f03e2fc, self.option)
        m.hle(0x1f03e4b8, lambda cpu: self.option(cpu, write=True))

    def read_factory(self, m):
        # Only the manufacturing table loader, never application PSM reads.
        if m.uc.reg_read(UC_ARM_REG_LR) != 0x1f0067a1:
            return m.NOT_HANDLED
        value = self.factory.get(m.cstr(m.arg(0)))
        if value is None:
            return m.NOT_HANDLED
        if len(value) > m.arg(2) or not ram(m.arg(1), len(value)):
            return -1
        m.uc.mem_write(m.arg(1), value)
        return len(value)

    def choose(self, m):
        paired = bool(m.arg(0))
        if self.notify:
            self.notify('boot', paired=paired)
        if paired:
            return 10  # network ready, use the stored credential
        # Only the values normally provided by the phone. The device credential
        # comes back over HTTPS and the firmware persists it in shower_tok.
        m.uc.mem_write(0x20002409, b'Simulator\0')
        m.uc.mem_write(0x20002429, secrets.token_hex(32).encode() + b'\0')
        return 13  # register_shower posts the network-ready event on success

    def prepare_api(self, m):
        # Most network checks model an already chosen service. A persistence
        # check can leave this entirely to the guest.
        m.uc.mem_write(0x20001eca, b'https://www.moen-iot.com\0')

    def start(self, m):
        if self.started or not m.setup_complete or m.uc.reg_read(UC_ARM_REG_LR) != SCAN_RETURN:
            return m.NOT_HANDLED
        self.started = True
        # Model available networking without seeding any device credentials.
        self.prepare_api(m)
        self._link_flags(m)
        # Two different consumers of the WFW version (report and version check).
        m.uc.mem_write(0x1046b4, struct.pack('<I', SCRATCH + 512))
        m.uc.mem_write(SCRATCH + 512 + 0x68, bytes([36, 88, 14, 135]))
        m.uc.mem_write(0x20006805, b'emu,emu,emu,14.88.36.p135\0')
        m.uc.reg_write(UC_ARM_REG_LR, START | 1)
        return int(time.time())

    @staticmethod
    def no_wlan(m):
        # The report reads the SSID even if no WLAN entry was found.
        if ram(m.arg(0), 0x15c):
            m.uc.mem_write(m.arg(0), bytes(0x15c))
        return 3

    def _link_flags(self, m):
        m.uc.mem_write(0x20001f45, bytes([self.online]))  # Pusher readiness
        m.uc.mem_write(0x200001b0, bytes([not self.online]))  # offline home screen

    def set_link(self, m, online):
        """Called on the CPU thread. Let the stock client own retries and closes."""
        if self.online == online:
            return
        self.online = online
        self._link_flags(m)
        if self.notify:
            self.notify('link', online=online)
        if not online:
            for sock in self.socks.values():
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already closed by peer or still connecting

    def lookup(self, m):
        # Hostent with a 32-bit address length and a null-terminated address list.
        idx = DNS.get(m.cstr(m.arg(0)))
        if not self.online or not idx:
            return 0
        base = SCRATCH + idx * 32
        m.uc.mem_write(base, struct.pack('<7I4B', 0, 0, 2, 4, base+20, base+28, 0, 127, 0, 0, idx))
        return base

    def open(self, m):
        if not self.online or (m.arg(0), m.arg(1), m.arg(2)) != (2, 1, 0) or len(self.socks) >= 8:
            return -1
        fd = next(i for i in range(1, 9) if i not in self.socks)
        self.socks[fd] = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.timeouts[fd] = 0
        return fd

    def connect(self, m):
        fd, ptr, length = m.arg(0), m.arg(1), m.arg(2)
        if not self.online or fd not in self.socks or length != 24 or not ram(ptr, length):
            return -1
        addr = bytes(m.uc.mem_read(ptr, 8))
        if addr[1:7] != bytes([2, 1, 187, 127, 0, 0]) or addr[7] not in self.ports:
            return -1
        sock = self.socks[fd]
        try:
            sock.settimeout(0.25)
            sock.connect((HOST, self.ports[addr[7]]))
            sock.setblocking(False)
            return 0
        except OSError:
            return -1

    def option(self, m, write=False):
        fd, ptr = m.arg(0), m.arg(3)
        if fd not in self.socks or (m.arg(1), m.arg(2)) != (0xfff, 0x1006) or not ram(ptr, 4):
            return -1
        if write:
            self.timeouts[fd] = m._rd(ptr)
        else:
            m.uc.mem_write(ptr, struct.pack('<I', self.timeouts[fd]))
        return 0

    def send(self, m):
        fd, ptr, size = m.arg(0), m.arg(1), m.arg(2)
        if not self.online or fd not in self.socks or not ram(ptr, size):
            return -1
        try:
            return self.socks[fd].send(bytes(m.uc.mem_read(ptr, size)))
        except OSError:
            return -1

    def read(self, m):
        fd, ptr, size = m.arg(0), m.arg(1), m.arg(2)
        if fd not in self.socks or not ram(ptr, size):
            return -1
        if not self.online:
            self.deadlines.pop(fd, None)
            return 0  # wake a blocked guest reader with EOF
        try:
            data = self.socks[fd].recv(size)
        except BlockingIOError:
            timeout = self.timeouts[fd]
            if timeout and m.now() >= self.deadlines.setdefault(fd, m.now() + timeout / 1000):
                self.deadlines.pop(fd)
                # newlib's current reentrancy structure starts with errno.
                errno = m._rd(0x20001950)
                if ram(errno, 4):
                    m.uc.mem_write(errno, struct.pack('<I', 11))
                return -1
            m.uc.reg_write(UC_ARM_REG_R3, m.uc.reg_read(UC_ARM_REG_LR))
            m.uc.reg_write(UC_ARM_REG_LR, WAIT | 1)
            return None
        except OSError:
            return -1
        self.deadlines.pop(fd, None)
        if data:
            m.uc.mem_write(ptr, data)
        return len(data)

    def close(self, m):
        fd = m.arg(0)
        sock = self.socks.pop(fd, None)
        if sock is None:
            return -1
        self.timeouts.pop(fd)
        self.deadlines.pop(fd, None)
        sock.close()
        return 0

    def shutdown(self):
        for sock in self.socks.values():
            sock.close()
        self.socks.clear()
