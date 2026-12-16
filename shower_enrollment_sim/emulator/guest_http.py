"""In-process HTTP requests for the stock guest. Never binds a host port."""
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

from .config_http import ConfigHTTP, V4, V6, CLIENT
from .machine import XIP


class GuestHTTP(ConfigHTTP):
    def __init__(self, m, network):
        super().__init__(m, network, SimpleNamespace(flash=Path('unused')), probe=True)
        for address, name in ((0x1f03dff4, 'open'), (0x1f03dacc, 'connect'),
                              (0x1f03df64, 'send'), (0x1f03de1e, 'recv'), (0x1f03da74, 'close')):
            m.hle(address, self._route(name, network))

    def _route(self, name, network):
        def invoke(m):
            result = self.socket(m, name)
            if result is m.NOT_HANDLED and name != 'recv':
                return getattr(network, name)(m)
            return result
        return invoke

    def listen(self, m):
        if m.arg(0) not in (V4, V6):
            return m.NOT_HANDLED
        if not self.listening:
            self.server = SimpleNamespace(pending=Queue(1))
            self.deadline = float('inf')
            self.listening = True
            self.starts += 1
        return 0

    def shutdown(self):
        self.server = None
        super().shutdown()

    def socket(self, m, name):
        if name == 'send' and m.arg(0) == CLIENT and self.current:
            # Stock HTTPD also writes status and content headers directly
            # from flash. Only the in-memory transport may see these bytes.
            ptr, size = m.arg(1), m.arg(2)
            if XIP[0] <= ptr < ptr + size <= XIP[0] + m.image_size and size <= 20000 - len(self.output):
                self.output.extend(m.uc.mem_read(ptr, size))
                return size
        return super().socket(m, name)

    def exchange(self, m, wire, seconds=15):
        if not self.listening or self.current or not self.server.pending.empty():
            raise RuntimeError('Guest HTTP server unavailable')
        reply = Queue(1)
        self.server.pending.put_nowait((wire, reply))
        m.run(seconds, until=lambda _: not reply.empty())
        if m.halted or reply.empty() or not (response := reply.get_nowait()):
            raise RuntimeError('Guest HTTP server did not reply')
        return response
