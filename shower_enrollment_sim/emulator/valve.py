"""A virtual S3104 valve on the controller's RS-485 link.

Protocol (knowledge/valve-protocol.md): request [0xC0|n][0x20][opcode][value][fletcher16 lo, hi],
reply [0xC0|n][status 0 = ok][reply opcode][value][fletcher16]. Outlet values are 0-100 and pass
through an 11-point table to a motor target, as valve firmware 1.25 does.

The physical side is a rough model, not a measurement: each outlet motor moves at a fixed rate,
flow through an outlet grows with its position, and the mixed water temperature moves toward the
target while water flows and toward the pipe temperature when it does not. The calibration table
is assumed linear because the real one (in the valve's EEPROM) has not been read.
"""
import math
from collections import deque

OUTLET_OPCODES = {0x02: 0, 0x03: 1, 0x05: 2, 0x06: 3}
REPLY = {0x11: 0x12, 0x13: 0x14, 0x16: 0x17, 0x18: 0x20, 0x21: 0x22}


def fletcher16(data):
    s1 = s2 = 0
    for b in data:
        s1 = (s1 + b) % 255
        s2 = (s2 + s1) % 255
    return bytes([s1, s2])


class Valve:
    def __init__(self, uart_feed, clock, outlets=4, version=(1, 25), log=print):
        self.feed = uart_feed            # fn(bytes): bytes back to the controller
        self.clock = clock               # fn() -> virtual seconds
        self.log = log
        self.n_outlets = outlets
        self.version = version
        self.buf = bytearray()
        # state the controller sets
        self.outlet_value = [0] * 4      # 0-100 as commanded
        self.target_c = 38.0
        # physical model
        self.calibration = [i * 100 for i in range(11)]   # assumed linear (see docstring)
        self.position = [0.0] * 4        # motor position, same units as the table
        self.motor_rate = 2000.0         # table units per second (full travel in 0.5 s)
        self.supply_lpm = [6.0, 6.0, 6.0, 6.0]   # flow of each outlet when fully open
        self.water_c = 20.0
        self.water_rate = 0.0  # degrees C per simulated second
        self.pipe_c = 20.0
        self.hot_c, self.cold_c = 49.0, 12.0     # the house limits hot water to 120 F
        self.t_last = clock()
        # bookkeeping for the stats window
        self.frames_in = 0
        self.bad_frames = 0
        self.counts = {}
        self.history = deque(maxlen=200)
        self.bootloader = False

    # ---- protocol
    def rx_byte(self, b):
        self.buf.append(b)
        if (self.buf[0] & 0xc0) != 0xc0:
            self.buf.clear()
            self.bad_frames += 1
            return
        n = (self.buf[0] & 0x3f) + 1
        if len(self.buf) < n:
            return
        frame, self.buf = bytes(self.buf[:n]), self.buf[n:]
        self.frames_in += 1
        if fletcher16(frame[:-2]) != frame[-2:]:
            self.bad_frames += 1
            self.log(f'[valve] bad checksum in {frame.hex()}')
            return
        self.handle(frame[1:-2])

    def reply(self, status, opcode, value):
        body = bytes([0xc0 | 5, status & 0xff, opcode & 0xff, value & 0xff])
        self.feed(body + fletcher16(body))

    def handle(self, p):
        self.step()
        if len(p) < 3:
            return
        _addr, op, val = p[0], p[1], p[2]
        self.counts[op] = self.counts.get(op, 0) + 1
        if op in REPLY:
            self.reply(0, REPLY[op], self.read(op))
            return
        if op == 0x01:
            # Stock controller uses half-degrees Fahrenheit on the link.
            self.target_c = (val / 2 - 32) * 5 / 9
            self._note(f'target temperature {self.target_c:.1f} C')
        elif op in OUTLET_OPCODES:
            i = OUTLET_OPCODES[op]
            if i < self.n_outlets and self.outlet_value[i] != val:
                self._note(f'outlet {i + 1} -> {val}')
                self.outlet_value[i] = val
        elif op == 0x15:
            self._note('boot loader requested (ignored)')
        else:
            self._note(f'unknown opcode {op:#04x} value {val}')
        self.reply(0, op, val)

    def _note(self, text):
        self.history.append((round(self.clock(), 2), text))

    def read(self, op):
        if op == 0x11:
            return 0x80 | (0x20 if self.bootloader else 0)
        if op == 0x13:
            return max(0, min(255, round((self.water_c * 9 / 5 + 32) * 2)))
        if op == 0x16:
            return self.version[0]
        if op == 0x18:
            return self.version[1]
        if op == 0x21:
            return self.n_outlets
        return 0

    # ---- physics
    def target_position(self, value):
        """FUN_08005e20 in valve 1.25: value / 10 picks a table point, value % 10 interpolates."""
        if value <= 0:
            return 0.0
        if value >= 100:
            return float(self.calibration[10])
        i, f = divmod(value, 10)
        a, b = self.calibration[i], self.calibration[i + 1]
        return a + (b - a) * f / 10

    def flow(self, i):
        full = self.calibration[10] or 1
        return self.supply_lpm[i] * max(0.0, self.position[i]) / full

    def step(self):
        now = self.clock()
        dt = max(0.0, min(1.0, now - self.t_last))
        self.t_last = now
        for i in range(4):
            tgt = self.target_position(self.outlet_value[i])
            d = tgt - self.position[i]
            mv = self.motor_rate * dt
            self.position[i] += max(-mv, min(mv, d))
        total = sum(self.flow(i) for i in range(4))
        mix = max(self.cold_c, min(self.hot_c, self.target_c))
        if total <= 0.2:
            self.water_rate = 0.0
            self.water_c += (self.pipe_c - self.water_c) * -math.expm1(-dt / 60)
            return
        # Damped step response, integrated analytically so browser polling
        # doesn't change the warm-up. From 68 F to 100 F this crosses the
        # target in 1.7 s and peaks about 1 F high at 2.2 s.
        decay, omega = 1.5, 1.4
        error = self.water_c - mix
        b = (self.water_rate + decay * error) / omega
        angle = omega * dt
        scale = math.exp(-decay * dt)
        cos, sin = math.cos(angle) * scale, math.sin(angle) * scale
        offset = error * cos + b * sin
        self.water_rate = omega * (b * cos - error * sin) - decay * offset
        self.water_c = max(self.cold_c, min(self.hot_c, mix + offset))
        if self.water_c != mix + offset:
            self.water_rate = 0.0

    def snapshot(self):
        self.step()
        return {
            't': round(self.clock(), 2),
            'outlets': [{'value': self.outlet_value[i],
                         'target': round(self.target_position(self.outlet_value[i]), 1),
                         'position': round(self.position[i], 1),
                         'flow_lpm': round(self.flow(i), 2)} for i in range(4)],
            'n_outlets': self.n_outlets,
            'total_flow_lpm': round(sum(self.flow(i) for i in range(4)), 2),
            'water_c': round(self.water_c, 1),
            'target_c': self.target_c,
            'calibration': self.calibration,
            'frames': self.frames_in, 'bad_frames': self.bad_frames,
            'counts': {f'{k:#04x}': v for k, v in sorted(self.counts.items())},
            'history': list(self.history)[-40:],
            'version': f'{self.version[0]}.{self.version[1]}',
        }
