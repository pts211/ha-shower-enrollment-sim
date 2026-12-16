"""Loopback wire for the stock FreeRTOS HTTP server, combined simulator only.

The PC limits the virtual NIC to one path and normalizes request framing.
Firmware owns the TCP task, HTTP dispatch, PIN, settings and response bytes.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import struct
import threading
import time

from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_R3
from .levels import BASE, SCRATCH, _bl
from .moen_net import ram

CONFIG = SCRATCH + 0x400
PAGE = BASE + 0x18000
HOST_CALL = BASE + 0x10100
SLEEP = HOST_CALL + 16
V4, V6, CLIENT, WAKE = range(10, 14)

# The stock server writes errors from flash. Allow only those literal bytes,
# including the chunk delimiter. Dropping them hid a second HTTP response.
HTTP_LITERALS = {
    0x1f07f987: b'Content-Type',
    0x1f0848f0: b'Content-Length',
    0x1f09000e: b': ',
    0x1f084af7: b'HTTP/1.1 404 Not Found\r\n',
    0x1f084b41: b'HTTP/1.1 500 Internal Server Error\r\n',
    0x1f084b66: b'HTTP/1.1 505 HTTP Version Not Supported\r\n',
    0x1f084a3d: b'Transfer-Encoding: chunked\r\n',
    0x1f084ba4: b'Content-Type: text/plain\r\n',
    0x1f08263b: b'\r\n',
    0x1f084a37: b'0\r\n\r\n',
}

# Never forward browser cookies or other local headers. The guest must still
# consume headers after the request line on a realistic HTTP/1.1 connection.
COMMON_HEADERS = (b'Host: 192.168.100.201\r\nConnection: keep-alive\r\n'
                  b'User-Agent: Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36\r\n')
POST_HEADERS = COMMON_HEADERS + b'Accept: text/html,application/xhtml+xml,*/*;q=0.8\r\nAccept-Language: en-US,en;q=0.9\r\n'
GET_HEADERS = COMMON_HEADERS + (
    b'Accept: text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,'
    b'image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7\r\n'
    b'Accept-Encoding: gzip, deflate\r\nSec-Fetch-Mode: navigate\r\nAccept-Language: en-US,en;q=0.9\r\n')


class Wire(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def exchange(self):
        self.close_connection = True
        host = '127.0.0.1:%d' % self.server.server_port
        if (self.headers.get('Host') != host or self.path != '/setup' or
                self.headers.get('Transfer-Encoding') or self.headers.get('Origin', 'http://'+host) != 'http://'+host):
            return self.send_error(404)
        if self.command == 'POST':
            size = self.headers.get('Content-Length', '')
            if (not size.isdigit() or len(size) > 2 or not 1 <= int(size) <= 64 or
                    self.headers.get_content_type() != 'application/x-www-form-urlencoded'):
                return self.send_error(400)
            body = self.rfile.read(int(size))
            if len(body) != int(size):
                return
            request = (b'POST /setup HTTP/1.1\r\n' + POST_HEADERS
                       + b'Content-Type: application/x-www-form-urlencoded\r\n'
                       + b'Content-Length: %d\r\n\r\n' % len(body) + body)
        else:
            request = b'GET /setup HTTP/1.1\r\n' + GET_HEADERS + b'\r\n'
        reply = Queue(1)
        try:
            self.server.pending.put_nowait((request, reply))
            output = reply.get(timeout=8)
        except (Empty, Full):
            return self.send_error(503)
        if output:
            self.connection.sendall(output)
        else:
            self.send_error(503)

    do_GET = do_POST = exchange


class Loopback(ThreadingHTTPServer):
    allow_reuse_address = False

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(5)
        return conn, addr


class ConfigHTTP:
    def __init__(self, m, net, profile, *, probe=False):
        self.probe = probe
        self.path = profile.flash.with_name('appearance.txt')
        self.server = self.current = None
        self.deadline = 0
        self.requests = self.replies = self.starts = self.stops = 0
        self.listening = False
        self.output = bytearray()
        self.input = b''
        self.port = 0
        self.phase = 0
        self.settings = 3
        self.endpoint = None
        if not probe and self.path.exists():
            raw = self.path.read_bytes()
            if raw in (b'0', b'1', b'2', b'3'):
                self.settings = int(raw)
        if not probe:
            m.uc.mem_write(CONFIG+1, bytes([self.settings]))
            page = Path(__file__).with_name('ui').joinpath('setup.html').read_bytes()
            if len(page) > 16384:
                raise ValueError('Setup page is too large')
            m.uc.mem_write(PAGE, struct.pack('<I', len(page))+page)
            m.hle(HOST_CALL, self.control)
        # Yield only the HTTPD task while select waits. Return zero ready fds.
        m.uc.mem_write(SLEEP, bytes.fromhex('0cb42820') + _bl(SLEEP+4, 0x1f03bee0)
                       + bytes.fromhex('002004bd'))
        m.hle(0x1f03d9c0, self.bind)
        m.hle(0x1f03db8c, self.listen)
        m.hle(0x1f03e09c, self.select)
        m.hle(0x1f03d860, self.accept)
        m.hle(0x1f03e4b8, lambda cpu: 0 if cpu.arg(0) in (V4, V6, CLIENT)
              else net.option(cpu, write=True))

    def status(self):
        return dict(phase=self.phase, port=self.port if self.listening else 0,
                    requests=self.requests, replies=self.replies, starts=self.starts,
                    stops=self.stops, preferences=self.settings,
                    endpoint=self.endpoint,
                    remaining=max(0, int(self.deadline-time.monotonic())) if self.phase else 0)

    def control(self, m):
        op = m.arg(0)
        if op == 1:
            if self.server:
                return 0
            self.server = Loopback(('127.0.0.1', 0), Wire)
            self.server.pending = Queue(2)
            self.port = self.server.server_port
            self.deadline = time.monotonic()+120
            self.phase = 1
            pin = f'{secrets.randbelow(1000000):06d}'
            url = f'127.0.0.1:{self.port}/setup'
            m.uc.mem_write(CONFIG+8, (pin+'\0'+secrets.token_hex(16)+'\0'+url+'\0').encode())
            return 1
        if op == 2:
            self.phase = m.arg(1)
            return max(0, int(self.deadline-time.monotonic()+0.999))
        if op == 4:
            self.settings = m.arg(1)
            dest = bytes(m.uc.mem_read(CONFIG+88, 6))
            self.endpoint = '.'.join(str(i) for i in dest[:4]) + ':' + str(int.from_bytes(dest[4:], 'big')) if any(dest) else 'Off'
            return 1
        self.shutdown()
        return 0

    def shutdown(self):
        if self.server:
            if self.listening:
                self.server.shutdown()
            self.server.server_close()
            while not self.server.pending.empty():
                self.server.pending.get_nowait()[1].put_nowait(None)
            self.server = None
            self.stops += 1
        if self.current:
            self.current.put_nowait(None)
        self.current = None
        self.input = b''
        self.output.clear()
        self.listening = False
        self.phase = 0

    def bind(self, m):
        if m.arg(0) not in (V4, V6):
            return m.NOT_HANDLED
        return 0 if bytes(m.uc.mem_read(m.arg(1)+2, 2)) == b'\0P' else -1

    def listen(self, m):
        if m.arg(0) not in (V4, V6):
            return m.NOT_HANDLED
        if self.probe and not self.server:
            self.server = Loopback(('127.0.0.1', 0), Wire)
            self.server.pending = Queue(2)
            self.port = self.server.server_port
            self.deadline = float('inf')
        if not self.server:
            return -1
        if not self.listening:
            self.listening = True
            self.starts += 1
            threading.Thread(target=self.server.serve_forever, args=(.025,), daemon=True).start()
        return 0

    def select(self, m):
        if not 0x1f025d8c <= m.uc.reg_read(UC_ARM_REG_LR) < 0x1f026090:
            return m.NOT_HANDLED
        bits = 0
        if self.current:
            bits = 1 << CLIENT  # data, then EOF on the next read
        elif self.server and time.monotonic() < self.deadline and not self.server.pending.empty():
            bits = 1 << V4
        m.uc.mem_write(m.arg(1), struct.pack('<Q', bits))
        if bits:
            return 1
        m.uc.reg_write(UC_ARM_REG_R3, m.uc.reg_read(UC_ARM_REG_LR))
        m.uc.reg_write(UC_ARM_REG_LR, SLEEP | 1)
        return None

    def accept(self, m):
        if m.arg(0) not in (V4, V6):
            return m.NOT_HANDLED
        if not self.server or self.current or time.monotonic() >= self.deadline:
            return -1
        try:
            self.input, self.current = self.server.pending.get_nowait()
        except Empty:
            return -1
        self.requests += 1
        self.output.clear()
        return CLIENT

    def socket(self, m, name):
        fd = m.arg(0)
        if name == 'open':
            lr = m.uc.reg_read(UC_ARM_REG_LR)
            if 0x1f025d8c <= lr < 0x1f025e50 and m.arg(2) == 6:
                return V4 if fd == 2 else V6
            if 0x1f025ba0 <= lr < 0x1f025c70:
                return WAKE
            return m.NOT_HANDLED
        if fd not in (V4, V6, CLIENT, WAKE):
            return m.NOT_HANDLED
        if name == 'connect' and fd == WAKE:
            return 0
        if name == 'close':
            if self.probe and fd == V4:
                self.shutdown()
            if fd == CLIENT and self.current:
                self.current.put_nowait(bytes(self.output))
                self.replies += bool(self.output)
                self.current = None
                self.output.clear()
            return 0
        ptr, size = m.arg(1), m.arg(2)
        if fd != CLIENT or not self.current:
            return -1
        if name == 'recv' and ram(ptr, size):
            data, self.input = self.input[:size], self.input[size:]
            if data:
                m.uc.mem_write(ptr, data)
            return len(data)
        if name == 'send' and 0 < size <= 20000 - len(self.output) and (
                (ptr in HTTP_LITERALS and size == len(HTTP_LITERALS[ptr])
                 and m.uc.mem_read(ptr, size) == HTTP_LITERALS[ptr]) or
                ram(ptr, size) or BASE <= ptr < ptr+size <= PAGE+16388 or
                (self.probe and 0x1f093bd8 <= ptr < ptr+size <= 0x1f000000 + m.image_size) or
                CONFIG <= ptr < ptr+size <= CONFIG+128):
            self.output.extend(m.uc.mem_read(ptr, size))
            return size
        return -1
