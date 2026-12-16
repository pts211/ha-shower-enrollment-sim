"""A model of the controller's display chip: a Bridgetek EVE FT812 on SPI.

What it does: the SPI protocol (memory reads and writes, host commands), RAM_G / RAM_DL / RAM_CMD /
registers, the co-processor's command FIFO for the commands the firmware uses, and a software
renderer for the display list. Sounds are recorded, not played.

Written from Bridgetek's public FT81x programmer's guide (command codes, register addresses and
display-list encoding), not from any Bridgetek code. Parts not used by this firmware are missing;
unknown commands are logged.
"""
import struct
import zlib

import numpy as np

RAM_G, RAM_G_SIZE = 0x000000, 0x100000
ROM_CHIPID = 0x0C0000
ROM_FONT_ADDR = 0x2FFFFC
RAM_DL, RAM_DL_SIZE = 0x300000, 0x2000
RAM_REG = 0x302000
RAM_CMD, RAM_CMD_SIZE = 0x308000, 0x1000

# register offsets from RAM_REG
REG = dict(ID=0x00, FRAMES=0x04, CLOCK=0x08, FREQUENCY=0x0c, CPURESET=0x20, HCYCLE=0x2c,
           HOFFSET=0x30, HSIZE=0x34, VCYCLE=0x40, VOFFSET=0x44, VSIZE=0x48, DLSWAP=0x54,
           ROTATE=0x58, PCLK=0x70, TAG_X=0x74, TAG_Y=0x78, TAG=0x7c, VOL_PB=0x80, VOL_SOUND=0x84,
           SOUND=0x88, PLAY=0x8c, GPIO_DIR=0x90, GPIO=0x94, GPIOX_DIR=0x98, GPIOX=0x9c,
           INT_FLAGS=0xa8, INT_EN=0xac, INT_MASK=0xb0, PLAYBACK_START=0xb4,
           PLAYBACK_LENGTH=0xb8, PLAYBACK_READPTR=0xbc, PLAYBACK_FREQ=0xc0,
           PLAYBACK_FORMAT=0xc4, PLAYBACK_LOOP=0xc8, PLAYBACK_PLAY=0xcc, PWM_HZ=0xd0,
           PWM_DUTY=0xd4, MACRO_0=0xd8, MACRO_1=0xdc, CMD_READ=0xf8, CMD_WRITE=0xfc,
           CMD_DL=0x100, TOUCH_MODE=0x104, CMDB_SPACE=0x574, CMDB_WRITE=0x578)
R = {v: k for k, v in REG.items()}

# co-processor commands: code -> (name, number of fixed 32-bit argument words, trailing data)
# trailing: None, 'str' (NUL-terminated string padded to 4), 'mem' (word count given by arg 1),
# 'inflate' (a zlib stream padded to 4), 'image'
CMDS = {
    0x00: ('DLSTART', 0, None), 0x01: ('SWAP', 0, None), 0x02: ('INTERRUPT', 1, None),
    0x09: ('BGCOLOR', 1, None), 0x0a: ('FGCOLOR', 1, None), 0x0b: ('GRADIENT', 4, None),
    0x0c: ('TEXT', 2, 'str'), 0x0d: ('BUTTON', 3, 'str'), 0x0e: ('KEYS', 3, 'str'),
    0x0f: ('PROGRESS', 4, None), 0x10: ('SLIDER', 4, None), 0x11: ('SCROLLBAR', 4, None),
    0x12: ('TOGGLE', 3, 'str'), 0x13: ('GAUGE', 4, None), 0x14: ('CLOCK', 4, None),
    0x15: ('CALIBRATE', 1, None), 0x16: ('SPINNER', 2, None), 0x17: ('STOP', 0, None),
    0x18: ('MEMCRC', 3, None), 0x19: ('REGREAD', 2, None), 0x1a: ('MEMWRITE', 2, 'mem'),
    0x1b: ('MEMSET', 3, None), 0x1c: ('MEMZERO', 2, None), 0x1d: ('MEMCPY', 3, None),
    0x1e: ('APPEND', 2, None), 0x1f: ('SNAPSHOT', 1, None), 0x20: ('TOUCH_TRANSFORM', 13, None),
    0x21: ('BITMAP_TRANSFORM', 13, None), 0x22: ('INFLATE', 1, 'inflate'),
    0x23: ('GETPTR', 1, None), 0x24: ('LOADIMAGE', 2, 'image'), 0x25: ('GETPROPS', 3, None),
    0x26: ('LOADIDENTITY', 0, None), 0x27: ('TRANSLATE', 2, None), 0x28: ('SCALE', 2, None),
    0x29: ('ROTATE', 1, None), 0x2a: ('SETMATRIX', 0, None), 0x2b: ('SETFONT', 2, None),
    0x2c: ('TRACK', 3, None), 0x2d: ('DIAL', 3, None), 0x2e: ('NUMBER', 3, None),
    0x2f: ('SCREENSAVER', 0, None), 0x30: ('SKETCH', 4, None), 0x31: ('LOGO', 0, None),
    0x32: ('COLDSTART', 0, None), 0x33: ('GETMATRIX', 6, None), 0x34: ('GRADCOLOR', 1, None),
    0x36: ('SETROTATE', 1, None), 0x37: ('SNAPSHOT2', 4, None), 0x38: ('SETBASE', 1, None),
    0x39: ('MEDIAFIFO', 2, None), 0x3a: ('PLAYVIDEO', 1, None), 0x3b: ('SETFONT2', 3, None),
    0x3c: ('SETSCRATCH', 1, None), 0x3f: ('ROMFONT', 2, None), 0x40: ('VIDEOSTART', 0, None),
    0x41: ('VIDEOFRAME', 2, None), 0x43: ('SETBITMAP', 3, None),
}

# bitmap formats -> bits per pixel
BPP = {0: 16, 1: 1, 2: 4, 3: 8, 4: 8, 5: 8, 6: 16, 7: 16, 9: 8, 10: 8, 11: 8, 14: 8, 15: 8,
       16: 8, 17: 2}


def s16(v):
    v &= 0xffff
    return v - 0x10000 if v & 0x8000 else v


class Eve:
    """SPI side: call select(True/False) on chip-select edges and xfer(byte) for each byte."""

    def __init__(self, log=print):
        self.log = log
        self.mem = bytearray(0x400000)
        self.mem[ROM_CHIPID:ROM_CHIPID + 4] = bytes([0x08, 0x12, 0x01, 0x00])
        self.reg_init()
        self.sel = False
        self.hdr = bytearray()
        self.mode = None
        self.addr = 0
        self.frames = []            # callbacks(frame ndarray)
        self.sounds = []            # callbacks(event dict)
        self.cp = Coprocessor(self)
        self.frame = None
        self.frame_no = 0
        self.unknown = set()
        self.on_frame = []
        self.on_sound = []

    # ---- registers
    def reg_init(self):
        self.wr32(RAM_REG + REG['ID'], 0x7c)
        self.wr32(RAM_REG + REG['HSIZE'], 480)
        self.wr32(RAM_REG + REG['VSIZE'], 272)
        self.wr32(RAM_REG + REG['FREQUENCY'], 60_000_000)
        self.wr32(RAM_REG + REG['CMDB_SPACE'], RAM_CMD_SIZE - 4)

    def rd32(self, a):
        return struct.unpack_from('<I', self.mem, a)[0]

    def wr32(self, a, v):
        struct.pack_into('<I', self.mem, a, v & 0xffffffff)

    def reg(self, name):
        return self.rd32(RAM_REG + REG[name])

    def set_reg(self, name, v):
        self.wr32(RAM_REG + REG[name], v)

    def submit(self, data):
        """Write a command into RAM_CMD and publish the word-aligned write pointer."""
        wp = self.reg('CMD_WRITE')
        first = min(len(data), RAM_CMD_SIZE - wp)
        self.mem[RAM_CMD + wp:RAM_CMD + wp + first] = data[:first]
        self.mem[RAM_CMD:RAM_CMD + len(data) - first] = data[first:]
        self.set_reg('CMD_WRITE', (wp + len(data) + 3) & 0xffc)
        self.cp.run()

    # ---- SPI
    def select(self, active):
        if not active and self.sel:
            self._end()
        if active and not self.sel:
            self.hdr.clear()
            self.mode = None
        self.sel = active

    def _end(self):
        if self.mode == 'host' or (self.mode is None and len(self.hdr) >= 3):
            self.host_command(bytes(self.hdr[:3]))
        elif self.mode == 'write':
            self._write_done()
        self.mode = None
        self.hdr.clear()

    def xfer(self, b):
        if not self.sel:
            return 0
        if self.mode is None:
            self.hdr.append(b)
            if len(self.hdr) == 1:
                top = b & 0xc0
                if top == 0x40:
                    self.mode = 'host'
                return 0
            if len(self.hdr) == 3 and self.hdr[0] & 0x80:
                self.addr = ((self.hdr[0] & 0x3f) << 16) | (self.hdr[1] << 8) | self.hdr[2]
                self.mode = 'write'
                self.wstart = self.addr
                return 0
            if len(self.hdr) == 4 and not (self.hdr[0] & 0xc0):
                self.addr = ((self.hdr[0] & 0x3f) << 16) | (self.hdr[1] << 8) | self.hdr[2]
                self.mode = 'read'
                self.read_cmd = RAM_CMD <= self.addr < RAM_CMD + RAM_CMD_SIZE
                self._before_read(self.addr)
            return 0
        if self.mode == 'host':
            self.hdr.append(b)
            return 0
        if self.mode == 'write':
            a = self.addr & 0x3fffff
            if RAM_REG + REG['CMDB_WRITE'] <= a < RAM_REG + REG['CMDB_WRITE'] + 4:
                self.cp.bulk_byte(b)
                self.addr += 1
                if self.addr == RAM_REG + REG['CMDB_WRITE'] + 4:
                    self.addr -= 4                   # REG_CMDB_WRITE does not auto-increment
                return 0
            if a >= RAM_CMD + RAM_CMD_SIZE and self.wstart >= RAM_CMD and self.wstart < RAM_CMD + RAM_CMD_SIZE:
                a = RAM_CMD + ((a - RAM_CMD) & 0xfff)  # RAM_CMD writes wrap within the ring
            self.mem[a] = b
            self.addr += 1
            if (self.addr - self.wstart) % 4 == 0:
                self._reg_written(self.addr - 4)
            return 0
        if self.mode == 'read':
            a = self.addr & 0x3fffff
            self.addr += 1
            # The controller reads CMD_GETPTR and its result in one burst.
            # A command at offset 4092 has its result at offset zero.
            if self.read_cmd:
                a = RAM_CMD + ((a - RAM_CMD) % RAM_CMD_SIZE)
            return self.mem[a]
        return 0

    def host_command(self, h):
        if h[0] == 0x00 and len(h) >= 3 and h[1] == 0:
            return              # ACTIVE
        if h[0] in (0x68, 0x62):
            self.log(f'[eve] host command {h[0]:#04x} (reset)')

    def _before_read(self, a):
        if a == RAM_REG + REG['FRAMES']:
            self.set_reg('FRAMES', self.reg('FRAMES') + 1)
        elif a == RAM_REG + REG['CLOCK']:
            self.set_reg('CLOCK', self.reg('CLOCK') + 600_000)

    def _reg_written(self, a):
        if not (RAM_REG <= a < RAM_REG + 0x1000):
            return
        off = a - RAM_REG
        name = R.get(off)
        v = self.rd32(a)
        if name == 'CMD_WRITE':
            self.set_reg('CMD_WRITE', v & 0xfff)      # a 12-bit register
            self.cp.run()
        elif name == 'DLSWAP' and v:
            self.render_ram_dl()
            self.set_reg('DLSWAP', 0)
        elif name == 'CPURESET':
            if v & 1 == 0:
                self.set_reg('CMD_READ', 0)
        elif name == 'PLAY' and v:
            self._sound({'kind': 'tone', 'sound': self.reg('SOUND'), 'volume': self.reg('VOL_SOUND')})
            self.set_reg('PLAY', 0)
        elif name == 'PLAYBACK_PLAY' and v:
            self._sound({'kind': 'sample', 'start': self.reg('PLAYBACK_START'),
                         'length': self.reg('PLAYBACK_LENGTH'), 'freq': self.reg('PLAYBACK_FREQ'),
                         'format': self.reg('PLAYBACK_FORMAT'), 'volume': self.reg('VOL_PB')})
            self.set_reg('PLAYBACK_PLAY', 0)
        elif name == 'PWM_DUTY':
            pass

    def _write_done(self):
        pass

    def _sound(self, ev):
        for fn in self.on_sound:
            fn(ev)

    # ---- rendering
    def render_ram_dl(self):
        words = struct.unpack_from('<2048I', self.mem, RAM_DL)
        self.present(Renderer(self).run(words))

    def present(self, img):
        self.frame = img
        self.frame_no += 1
        for fn in self.on_frame:
            fn(img)


class Coprocessor:
    def __init__(self, eve):
        self.e = eve
        self.fonts = {}             # handle -> (metric address, first char)
        self.dl = []                # display list being built (words), with text pseudo-ops
        self.bg = 0x002040
        self.fg = 0x003870
        self.bulk = bytearray()

    def bulk_byte(self, b):
        """REG_CMDB_WRITE: data goes straight into RAM_CMD at the write pointer."""
        e = self.e
        w = e.reg('CMD_WRITE')
        e.mem[RAM_CMD + (w & 0xfff)] = b
        w = (w + 1) & 0xfff
        e.set_reg('CMD_WRITE', w)
        if w % 4 == 0:
            self.run()

    def _rd(self, ptr, n):
        out = bytearray()
        for i in range(n):
            out.append(self.e.mem[RAM_CMD + ((ptr + i) & 0xfff)])
        return bytes(out)

    def run(self):
        e = self.e
        rp, wp = e.reg('CMD_READ') & 0xfff, e.reg('CMD_WRITE') & 0xfff
        avail = (wp - rp) & 0xfff
        while avail > 0:
            if self.pad:
                # padding after a byte stream (INFLATE data of odd length) may arrive later
                k = min(self.pad, avail)
                self.pad -= k
                consumed = k
            elif self.stream and avail >= 4:
                # the co-processor reads whole words, so REG_CMD_READ stays 4-aligned
                consumed = self.stream(rp, avail & ~3)
            elif avail >= 4:
                consumed = self.step(rp, avail)
            else:
                break
            if consumed is None:        # command incomplete; wait for more data
                break
            rp = (rp + consumed) & 0xfff
            avail = (wp - rp) & 0xfff
        e.set_reg('CMD_READ', rp)
        e.set_reg('CMDB_SPACE', (RAM_CMD_SIZE - 4) - avail)

    stream = None
    pad = 0
    debug = False

    def _start_inflate(self, dst):
        d = zlib.decompressobj()
        state = {'out': dst, 'fed': 0}

        def feed(rp, avail):
            chunk = self._rd(rp, avail)
            try:
                out = d.decompress(chunk)
            except zlib.error as ex:
                self.e.log(f'[eve] INFLATE error {ex}')
                self.stream = None
                return avail
            self.e.mem[state['out']:state['out'] + len(out)] = out
            state['out'] += len(out)
            self.last_ptr = state['out']
            if not d.eof:
                state['fed'] += avail
                return avail
            used = state['fed'] + avail - len(d.unused_data)
            final = (used + 3) & ~3
            if self.debug:
                self.e.log(f'[eve] inflate done: {used} bytes in, {state["out"] - dst} out, '
                           f'{len(d.unused_data)} left over in this write')
            self.stream = None
            take = min(final, state['fed'] + avail) - state['fed']
            self.pad = final - (state['fed'] + take)
            return take
        self.stream = feed

    def _start_memwrite(self, dst, n):
        state = {'done': 0}
        total = (n + 3) & ~3

        def feed(rp, avail):
            k = min(avail, total - state['done'])
            data = self._rd(rp, k)
            keep = max(0, min(k, n - state['done']))
            self.e.mem[dst + state['done']:dst + state['done'] + keep] = data[:keep]
            state['done'] += k
            if state['done'] >= total:
                self.stream = None
                self.e._reg_written(dst)
            return k
        self.stream = feed

    def step(self, rp, avail):
        w = struct.unpack('<I', self._rd(rp, 4))[0]
        if (w & 0xffffff00) != 0xffffff00:
            self.dl.append(w)
            return 4
        code = w & 0xff
        spec = CMDS.get(code)
        if spec is None:
            if code not in self.e.unknown:
                self.e.unknown.add(code)
                self.e.log(f'[eve] unknown co-processor command {w:#010x}')
            return 4
        name, nargs, trail = spec
        if self.debug:
            self.e.log(f'[eve] @{rp} {name} avail {avail}')
        need = 4 + 4 * nargs
        if avail < need:
            return None
        args = struct.unpack(f'<{nargs}I', self._rd(rp + 4, 4 * nargs))
        self._result_at = rp
        data = b''
        if trail == 'str':
            buf = self._rd(rp + need, avail - need)
            z = buf.find(b'\0')
            if z < 0:
                return None
            data = buf[:z]
            self.do(name, args, data)
            return need + ((z + 4) & ~3)
        if trail == 'mem':
            self._start_memwrite(args[0], args[1])
            return need
        if trail == 'inflate':
            self._start_inflate(args[0])
            return need
        if trail == 'image':
            self.e.log('[eve] LOADIMAGE not supported')
            return avail
        self.do(name, args, data)
        return need

    last_ptr = 0

    def _result(self, index, value):
        """Write a result back over argument word `index` in RAM_CMD, as the chip does."""
        off = (self._result_at + 4 + 4 * index) & 0xfff
        struct.pack_into('<I', self.e.mem, RAM_CMD + off, value & 0xffffffff)

    def do(self, name, a, data):
        e = self.e
        if name == 'GETPTR':
            self._result(0, self.last_ptr)
            return
        if name == 'REGREAD':
            self._result(1, e.rd32(a[0]))
            return
        if name == 'MEMCRC':
            self._result(2, zlib.crc32(bytes(e.mem[a[0]:a[0] + a[1]])))
            return
        if name == 'DLSTART':
            self.dl = []
        elif name == 'SWAP':
            words = list(self.dl)
            e.present(Renderer(e).run(words))
            self.dl = []
        elif name == 'BGCOLOR':
            self.bg = a[0] & 0xffffff
        elif name == 'FGCOLOR':
            self.fg = a[0] & 0xffffff
        elif name == 'MEMSET':
            e.mem[a[0]:a[0] + a[2]] = bytes([a[1] & 0xff]) * a[2]
        elif name == 'MEMZERO':
            e.mem[a[0]:a[0] + a[1]] = bytes(a[1])
        elif name == 'MEMCPY':
            e.mem[a[0]:a[0] + a[2]] = e.mem[a[1]:a[1] + a[2]]
        elif name == 'APPEND':
            words = struct.unpack_from(f'<{a[1] // 4}I', e.mem, a[0])
            self.dl.extend(words)
        elif name == 'SETFONT':
            self.fonts[a[0]] = (a[1], 0)
        elif name == 'SETFONT2':
            self.fonts[a[0]] = (a[1], a[2])
            # SETFONT2 also sets up the bitmap handle
            self.dl.extend(font_handle_dl(e, a[0], a[1], a[2]))
        elif name == 'ROMFONT':
            self.fonts[a[0]] = ('rom', a[1])
        elif name in ('TEXT', 'BUTTON', 'NUMBER', 'TOGGLE'):
            if name == 'TEXT':
                x, y = s16(a[0]), s16(a[0] >> 16)
                font, opts = a[1] & 0xffff, a[1] >> 16
                text = data.decode('latin-1')
            elif name == 'NUMBER':
                x, y = s16(a[0]), s16(a[0] >> 16)
                font, opts = a[1] & 0xffff, a[1] >> 16
                text = str(a[2] if not (opts & 0x2000) else struct.unpack('<i', struct.pack('<I', a[2]))[0])
            elif name == 'BUTTON':
                x, y, w, h = s16(a[0]), s16(a[0] >> 16), s16(a[1]), s16(a[1] >> 16)
                font, opts = a[2] & 0xffff, a[2] >> 16
                self.dl.append(('rect', x, y, w, h, self.fg))
                text = data.decode('latin-1')
                x, y, opts = x + w // 2, y + h // 2, 0x0600
            else:
                return
            self.dl.append(('text', x, y, font, opts, text, self.fonts.get(font)))
        elif name == 'GRADIENT':
            self.dl.append(('gradient', s16(a[0]), s16(a[0] >> 16), a[1] & 0xffffff,
                            s16(a[2]), s16(a[2] >> 16), a[3] & 0xffffff))
        elif name == 'SPINNER':
            self.dl.append(('spinner', s16(a[0]), s16(a[0] >> 16)))
        elif name in ('LOADIDENTITY', 'TRANSLATE', 'SCALE', 'ROTATE', 'SETMATRIX', 'STOP',
                      'SETROTATE', 'COLDSTART', 'INTERRUPT', 'GETPTR', 'GETPROPS', 'REGREAD',
                      'MEMCRC', 'SETBASE', 'SETSCRATCH', 'SETBITMAP', 'GRADCOLOR', 'PROGRESS',
                      'SLIDER', 'SCROLLBAR', 'GAUGE', 'CLOCK', 'DIAL', 'TRACK', 'SCREENSAVER',
                      'LOGO', 'CALIBRATE', 'KEYS', 'SNAPSHOT', 'SNAPSHOT2', 'MEDIAFIFO',
                      'BITMAP_TRANSFORM', 'TOUCH_TRANSFORM', 'GETMATRIX', 'SKETCH'):
            if name not in e.unknown:
                e.unknown.add(name)
                e.log(f'[eve] co-processor {name} ignored')


def font_handle_dl(e, handle, metric, first):
    """Display-list words that bind a bitmap handle to a font (as CMD_SETFONT2 does)."""
    fmt, stride, w, h, ptr = struct.unpack_from('<5I', e.mem, metric + 128)
    return [0x05000000 | (handle & 0x1f),                                    # BITMAP_HANDLE
            0x01000000 | (ptr & 0x3fffff),                                   # BITMAP_SOURCE
            0x07000000 | ((fmt & 0x1f) << 19) | ((stride & 0x3ff) << 9) | (h & 0x1ff),
            0x08000000 | ((w & 0x1ff) << 9) | (h & 0x1ff)]


class Renderer:
    """Executes a display list into an RGB image."""

    def __init__(self, eve):
        self.e = eve
        self.W = max(1, min(1280, eve.reg('HSIZE') or 480))
        self.H = max(1, min(800, eve.reg('VSIZE') or 272))
        self.img = np.zeros((self.H, self.W, 3), np.float32)
        self.handles = {}
        self.ctx = self._ctx()
        self.stack = []

    def _ctx(self):
        return dict(color=np.array([1, 1, 1], np.float32), alpha=1.0, handle=0, cell=0,
                    point=16, line=16, sx=0, sy=0, sw=4096, sh=4096, vfmt=4, tx=0, ty=0,
                    clear_color=np.zeros(3, np.float32), clear_alpha=0, blend=(2, 4))

    def handle(self, h):
        return self.handles.setdefault(h, dict(src=0, fmt=3, stride=0, lh=0, w=0, h=0))

    def run(self, words):
        prim = None
        verts = []
        for w in words:
            if isinstance(w, tuple):
                self.pseudo(w)
                continue
            op = w >> 24
            c = self.ctx
            if op == 0x00:              # DISPLAY
                break
            elif op == 0x02:            # CLEAR_COLOR_RGB
                c['clear_color'] = np.array([(w >> 16) & 255, (w >> 8) & 255, w & 255], np.float32) / 255
            elif op == 0x26:            # CLEAR
                if w & 4:
                    x0, y0 = max(0, c['sx']), max(0, c['sy'])
                    self.img[y0:y0 + c['sh'], x0:x0 + c['sw']] = c['clear_color']
            elif op == 0x04:            # COLOR_RGB
                c['color'] = np.array([(w >> 16) & 255, (w >> 8) & 255, w & 255], np.float32) / 255
            elif op == 0x10:            # COLOR_A
                c['alpha'] = (w & 255) / 255
            elif op == 0x1f:            # BEGIN
                prim, verts = w & 0xf, []
            elif op == 0x21:            # END
                prim = None
            elif op == 0x05:
                c['handle'] = w & 0x1f
            elif op == 0x06:
                c['cell'] = w & 0x7f
            elif op == 0x01:            # BITMAP_SOURCE
                self.handle(c['handle'])['src'] = w & 0x3fffff
            elif op == 0x07:            # BITMAP_LAYOUT
                hd = self.handle(c['handle'])
                hd['fmt'] = (w >> 19) & 0x1f
                hd['stride'] = (hd['stride'] & ~0x3ff) | ((w >> 9) & 0x3ff)
                hd['lh'] = (hd['lh'] & ~0x1ff) | (w & 0x1ff)
            elif op == 0x28:            # BITMAP_LAYOUT_H
                hd = self.handle(c['handle'])
                hd['stride'] = (hd['stride'] & 0x3ff) | (((w >> 2) & 3) << 10)
                hd['lh'] = (hd['lh'] & 0x1ff) | ((w & 3) << 9)
            elif op == 0x08:            # BITMAP_SIZE
                hd = self.handle(c['handle'])
                hd['w'] = (hd['w'] & ~0x1ff) | ((w >> 9) & 0x1ff)
                hd['h'] = (hd['h'] & ~0x1ff) | (w & 0x1ff)
            elif op == 0x29:            # BITMAP_SIZE_H
                hd = self.handle(c['handle'])
                hd['w'] = (hd['w'] & 0x1ff) | (((w >> 2) & 3) << 9)
                hd['h'] = (hd['h'] & 0x1ff) | ((w & 3) << 9)
            elif op == 0x0d:
                c['point'] = w & 0x1fff
            elif op == 0x0e:
                c['line'] = w & 0xfff
            elif op == 0x1b:            # SCISSOR_XY
                c['sx'], c['sy'] = (w >> 11) & 0x7ff, w & 0x7ff
            elif op == 0x1c:            # SCISSOR_SIZE
                c['sw'], c['sh'] = (w >> 12) & 0xfff, w & 0xfff
            elif op == 0x27:
                c['vfmt'] = w & 7
            elif op == 0x2b:
                c['tx'] = s16(w & 0x1ffff if not w & 0x10000 else (w & 0x1ffff) - 0x20000)
            elif op == 0x2c:
                c['ty'] = s16(w & 0x1ffff if not w & 0x10000 else (w & 0x1ffff) - 0x20000)
            elif op == 0x22:            # SAVE_CONTEXT
                self.stack.append({k: (v.copy() if isinstance(v, np.ndarray) else v) for k, v in c.items()})
            elif op == 0x23:
                if self.stack:
                    self.ctx = self.stack.pop()
            elif op == 0x0b:
                c['blend'] = ((w >> 3) & 7, w & 7)
            elif op >> 6 == 1:          # VERTEX2F
                x = (w >> 15) & 0x7fff
                y = w & 0x7fff
                x = x - 0x8000 if x & 0x4000 else x
                y = y - 0x8000 if y & 0x4000 else y
                div = 1 << c['vfmt']
                self.vertex(prim, verts, (x + c['tx']) / div, (y + c['ty']) / div, c['handle'], c['cell'])
            elif op >> 6 == 2:          # VERTEX2II
                x, y = (w >> 21) & 0x1ff, (w >> 12) & 0x1ff
                self.vertex(prim, verts, x, y, (w >> 7) & 0x1f, w & 0x7f)
        return (np.clip(self.img, 0, 1) * 255).astype(np.uint8)

    # ---- primitives
    def blend(self, y0, x0, alpha, color):
        """alpha: 2-D array of coverage*alpha, placed at (y0, x0), clipped to scissor and screen."""
        c = self.ctx
        h, w = alpha.shape[:2]
        X0, Y0 = max(x0, c['sx'], 0), max(y0, c['sy'], 0)
        X1 = min(x0 + w, c['sx'] + c['sw'], self.W)
        Y1 = min(y0 + h, c['sy'] + c['sh'], self.H)
        if X0 >= X1 or Y0 >= Y1:
            return
        a = alpha[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0]
        if a.ndim == 2:
            a = a[..., None]
        col = color if color.ndim == 1 else color[Y0 - y0:Y1 - y0, X0 - x0:X1 - x0]
        dst = self.img[Y0:Y1, X0:X1]
        src_f, dst_f = c['blend']
        if src_f == 2 and dst_f == 1:          # SRC_ALPHA, ONE (additive)
            dst += col * a
        else:
            dst *= (1 - a)
            dst += col * a

    def vertex(self, prim, verts, x, y, handle, cell):
        c = self.ctx
        if prim == 1:
            self.bitmap(int(round(x)), int(round(y)), handle, cell)
        elif prim == 2:
            r = c['point'] / 16
            yy, xx = np.mgrid[int(y - r):int(y + r) + 1, int(x - r):int(x + r) + 1]
            d = np.sqrt((xx - x) ** 2 + (yy - y) ** 2)
            cov = np.clip(r - d + 0.5, 0, 1) * c['alpha']
            self.blend(int(y - r), int(x - r), cov, c['color'])
        elif prim == 9:
            verts.append((x, y))
            if len(verts) == 2:
                (x0, y0), (x1, y1) = verts
                verts.clear()
                r = c['line'] / 16 - 0.5
                xa, xb = int(min(x0, x1) - r), int(max(x0, x1) + r)
                ya, yb = int(min(y0, y1) - r), int(max(y0, y1) + r)
                if xb > xa and yb > ya:
                    self.blend(ya, xa, np.full((yb - ya, xb - xa), c['alpha'], np.float32), c['color'])
        elif prim in (3, 4):
            verts.append((x, y))
            if len(verts) == 2:
                self.line(*verts[0], *verts[1])
                if prim == 3:
                    verts.clear()
                else:
                    verts.pop(0)
        elif prim in (5, 6, 7, 8):
            verts.append((x, y))
            if len(verts) == 2:
                self.edge(prim, verts[0], verts[1])
                verts.pop(0)

    def line(self, x0, y0, x1, y1):
        c = self.ctx
        r = max(c['line'] / 16, 0.5)
        xa, xb = int(min(x0, x1) - r - 1), int(max(x0, x1) + r + 2)
        ya, yb = int(min(y0, y1) - r - 1), int(max(y0, y1) + r + 2)
        yy, xx = np.mgrid[ya:yb, xa:xb].astype(np.float32)
        dx, dy = x1 - x0, y1 - y0
        L = dx * dx + dy * dy or 1
        t = np.clip(((xx - x0) * dx + (yy - y0) * dy) / L, 0, 1)
        d = np.sqrt((xx - (x0 + t * dx)) ** 2 + (yy - (y0 + t * dy)) ** 2)
        self.blend(ya, xa, np.clip(r - d + 0.5, 0, 1) * c['alpha'], c['color'])

    def edge(self, prim, p0, p1):
        c = self.ctx
        (x0, y0), (x1, y1) = p0, p1
        if prim in (5, 6):                     # EDGE_STRIP_R / L: fill right/left of the edge
            ya, yb = int(min(y0, y1)), int(max(y0, y1))
            for y in range(max(ya, 0), min(yb, self.H)):
                t = (y + 0.5 - y0) / ((y1 - y0) or 1)
                x = x0 + t * (x1 - x0)
                xs, xe = (int(x), self.W) if prim == 5 else (0, int(x))
                if xe > xs:
                    self.blend(y, xs, np.full((1, xe - xs), c['alpha'], np.float32), c['color'])
        else:                                  # EDGE_STRIP_A / B: above / below
            xa, xb = int(min(x0, x1)), int(max(x0, x1))
            for x in range(max(xa, 0), min(xb, self.W)):
                t = (x + 0.5 - x0) / ((x1 - x0) or 1)
                y = y0 + t * (y1 - y0)
                ys, ye = (0, int(y)) if prim == 7 else (int(y), self.H)
                if ye > ys:
                    self.blend(ys, x, np.full((ye - ys, 1), c['alpha'], np.float32), c['color'])

    def decode(self, hd, cell):
        w, h = hd['w'] or 512, hd['h'] or 512
        lh = hd['lh'] or h
        fmt, stride = hd['fmt'], hd['stride']
        if stride == 0:
            return None
        # Avenir-Med_64 starts at address zero and its source points one
        # glyph BEFORE the data (0xfffffb55). Wrap *after* indexing the cell.
        addr = (hd['src'] + cell * stride * lh) & 0x3fffff
        raw = np.frombuffer(bytes(self.e.mem[addr:addr + stride * lh]), np.uint8)
        if raw.size < stride * lh:
            return None
        raw = raw.reshape(lh, stride)
        if fmt == 3:                                        # L8
            a = raw.astype(np.float32) / 255
            rgb = None
        elif fmt == 2:                                      # L4
            a = np.stack([raw >> 4, raw & 15], -1).reshape(lh, -1).astype(np.float32) / 15
            rgb = None
        elif fmt == 1:                                      # L1
            a = np.unpackbits(raw, axis=1).astype(np.float32)
            rgb = None
        elif fmt == 17:                                     # L2
            a = np.stack([raw >> 6, (raw >> 4) & 3, (raw >> 2) & 3, raw & 3], -1)
            a = a.reshape(lh, -1).astype(np.float32) / 3
            rgb = None
        elif fmt == 7:                                      # RGB565
            v = raw.view('<u2').astype(np.uint32)
            rgb = np.stack([(v >> 11) & 31, (v >> 5) & 63, v & 31], -1).astype(np.float32)
            rgb /= np.array([31, 63, 31], np.float32)
            a = np.ones(v.shape, np.float32)
        elif fmt == 6:                                      # ARGB4
            v = raw.view('<u2').astype(np.uint32)
            rgb = np.stack([(v >> 8) & 15, (v >> 4) & 15, v & 15], -1).astype(np.float32) / 15
            a = ((v >> 12) & 15).astype(np.float32) / 15
        elif fmt == 0:                                      # ARGB1555
            v = raw.view('<u2').astype(np.uint32)
            rgb = np.stack([(v >> 10) & 31, (v >> 5) & 31, v & 31], -1).astype(np.float32) / 31
            a = ((v >> 15) & 1).astype(np.float32)
        elif fmt == 4:                                      # RGB332
            rgb = np.stack([raw >> 5, (raw >> 2) & 7, raw & 3], -1).astype(np.float32)
            rgb /= np.array([7, 7, 3], np.float32)
            a = np.ones(raw.shape, np.float32)
        else:
            a = raw.astype(np.float32) / 255
            rgb = None
        a = a[:h, :w]
        if rgb is not None:
            rgb = rgb[:h, :w]
        return a, rgb

    def bitmap(self, x, y, handle, cell):
        hd = self.handle(handle)
        got = self.decode(hd, cell)
        if got is None:
            return
        a, rgb = got
        c = self.ctx
        color = c['color'] if rgb is None else rgb * c['color']
        self.blend(y, x, a * c['alpha'], color)

    # ---- co-processor pseudo-ops
    def pseudo(self, op):
        kind = op[0]
        c = self.ctx
        if kind == 'text':
            _, x, y, font, opts, text, finfo = op
            self.text(x, y, font, opts, text, finfo)
        elif kind == 'rect':
            _, x, y, w, h, color = op
            col = np.array([(color >> 16) & 255, (color >> 8) & 255, color & 255], np.float32) / 255
            self.blend(y, x, np.full((max(h, 0), max(w, 0)), c['alpha'], np.float32), col)
        elif kind == 'gradient':
            _, x0, y0, c0, x1, y1, c1 = op
            yy, xx = np.mgrid[0:self.H, 0:self.W].astype(np.float32)
            dx, dy = x1 - x0, y1 - y0
            t = np.clip(((xx - x0) * dx + (yy - y0) * dy) / ((dx * dx + dy * dy) or 1), 0, 1)[..., None]
            a = np.array([(c0 >> 16) & 255, (c0 >> 8) & 255, c0 & 255], np.float32) / 255
            b = np.array([(c1 >> 16) & 255, (c1 >> 8) & 255, c1 & 255], np.float32) / 255
            self.blend(0, 0, np.ones((self.H, self.W), np.float32), a * (1 - t) + b * t)

    def text(self, x, y, font, opts, text, finfo):
        """CMD_TEXT with a RAM font (metric block in RAM_G) or a stand-in for ROM fonts."""
        c = self.ctx
        glyphs = []
        if finfo and finfo[0] != 'rom':
            metric, first = finfo
            widths = self.e.mem[metric:metric + 128]
            fmt, stride, fw, fh, ptr = struct.unpack_from('<5I', self.e.mem, metric + 128)
            hd = dict(src=ptr, fmt=fmt, stride=stride, lh=fh, w=fw, h=fh)
            for ch in text:
                code = ord(ch)
                idx = code - first if first else code
                glyphs.append((hd, idx, widths[code & 127]))
            total_w = sum(g[2] for g in glyphs)
            th = fh
        else:
            size = {16: 8, 17: 8, 18: 16, 19: 16, 20: 8, 21: 10, 22: 12, 23: 14, 24: 18, 25: 24,
                    26: 12, 27: 13, 28: 16, 29: 19, 30: 22, 31: 30, 32: 40, 33: 52, 34: 72}.get(font, 16)
            total_w, th = int(len(text) * size * 0.55), int(size * 1.2)
        if opts & 0x0200:                       # OPT_CENTERX
            x -= total_w // 2
        if opts & 0x0400:                       # OPT_CENTERY
            y -= th // 2
        if opts & 0x0800:                       # OPT_RIGHTX
            x -= total_w
        if glyphs:
            cx = x
            for hd, idx, adv in glyphs:
                got = self.decode(hd, idx)
                if got:
                    a, _ = got
                    self.blend(y, cx, a * c['alpha'], c['color'])
                cx += adv
        else:
            from PIL import Image, ImageDraw, ImageFont
            img = Image.new('L', (max(total_w + 8, 1), max(th + 4, 1)))
            try:
                f = ImageFont.truetype('arial.ttf', max(6, int(th / 1.2)))
            except OSError:
                f = ImageFont.load_default()
            ImageDraw.Draw(img).text((0, 0), text, fill=255, font=f)
            self.blend(y, x, np.asarray(img, np.float32) / 255 * c['alpha'], c['color'])
