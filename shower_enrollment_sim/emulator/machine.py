"""Cortex-M4 machine for running the controller firmware (Marvell 88MW30x) under Unicorn.

Unicorn has no NVIC, so exceptions are taken by hand here: entry pushes the hardware frame and
jumps to the vector; Unicorn reports an EXC_RETURN branch as interrupt 8, and the frame is popped
by hand. FreeRTOS's PendSV/SVC handlers run unmodified on top of that.

Two clocks:
- clock='exact': the CPU runs in slices of a fixed number of instructions, each counting 1/ips
  seconds. Runs are repeatable, but Unicorn's instruction counting is slow (about 4 MIPS).
- clock='wall' (default): follow host time, slowing down when the host cannot service
  interrupts often enough. Timing differs from run to run.
Interrupts are delivered between slices and at the preemption points described below.
"""
import math
import struct
import time
from collections import defaultdict

from unicorn import Uc, UcError, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_INTR, \
    UC_HOOK_MEM_UNMAPPED, UC_HOOK_CODE, UC_HOOK_MEM_WRITE, UC_HOOK_MEM_READ
from unicorn.arm_const import *

EXC_SVC, EXC_PENDSV, EXC_SYSTICK = 11, 14, 15
INTR_SWI, INTR_HLT, INTR_EXC_EXIT, INTR_BKPT = 2, 5, 8, 7

SRAM0 = (0x00100000, 384 * 1024)
SRAM1 = (0x20000000, 160 * 1024)          # 128K SRAM1 + 32K flash-controller cache window
XIP = (0x1f000000, 0x01000000)


def u32(b, o=0):
    return struct.unpack_from('<I', b, o)[0]


class Device:
    """A block of memory-mapped registers. Unhandled registers behave as plain storage."""
    name = 'device'

    def __init__(self, machine, base, size):
        self.m, self.base, self.size = machine, base, size
        self.regs = {}

    def read(self, off, size):
        return self.regs.get(off, 0)

    def write(self, off, size, value):
        self.regs[off] = value

    # Unicorn re-executes an MMIO access when the CPU is stopped while the access is in progress
    # (measured: the stop lands on the access, PC is rolled back, the callback has already run).
    # Accesses in progress when a stop is issued are noted, keyed by PC and SP, and their repeat
    # in the same context is answered from the note without side effects.
    def _read(self, uc, off, size, ud):
        m = self.m
        if m._replays:
            key = (uc.reg_read(UC_ARM_REG_PC), uc.reg_read(UC_ARM_REG_SP), self, off, 'r')
            if key in m._replays:
                return m._replays.pop(key)
        try:
            v = self.read(off, size)
        except Exception as e:  # never let a Python error unwind through Unicorn
            m.log(f'[{self.name}] read {off:#x} failed: {e!r}')
            v = 0
        v &= (1 << (8 * size)) - 1
        m.mmio_trace(self, 'r', off, size, v)
        if m._stop_issued:
            m._note = ((uc.reg_read(UC_ARM_REG_PC), uc.reg_read(UC_ARM_REG_SP), self, off, 'r'), v)
        return v

    def _write(self, uc, off, size, value, ud):
        m = self.m
        if m._replays:
            key = (uc.reg_read(UC_ARM_REG_PC), uc.reg_read(UC_ARM_REG_SP), self, off, 'w')
            if key in m._replays:
                m._replays.pop(key)
                return
        m.mmio_trace(self, 'w', off, size, value)
        try:
            self.write(off, size, value)
        except Exception as e:
            m.log(f'[{self.name}] write {off:#x}={value:#x} failed: {e!r}')
        if m._stop_issued:
            m._note = ((uc.reg_read(UC_ARM_REG_PC), uc.reg_read(UC_ARM_REG_SP), self, off, 'w'), None)


class SystemControl(Device):
    """NVIC, SCB and SysTick (0xE000E000)."""
    name = 'scs'

    def __init__(self, machine):
        super().__init__(machine, 0xE000E000, 0x1000)
        self.enabled = set()
        self.pending = set()
        self.prio = defaultdict(int)       # exception number -> priority byte
        self.vtor = 0
        self.systick_ctrl = 0
        self.systick_load = 0

    def read(self, off, size):
        if off == 0x010:
            return self.systick_ctrl | (0x10000 if self.m.systick_flag else 0)
        if off == 0x014:
            return self.systick_load
        if off == 0x018:
            # count down within the current tick
            frac = (self.m.now() - self.m.last_tick) / self.m.tick_s
            return int(self.systick_load * max(0.0, 1.0 - frac))
        if 0x100 <= off < 0x140:
            n = (off - 0x100) * 8
            return sum(1 << i for i in range(32) if (n + i + 16) in self.enabled)
        if 0x200 <= off < 0x240:
            n = (off - 0x200) * 8
            return sum(1 << i for i in range(32) if (n + i + 16) in self.pending)
        if 0x400 <= off < 0x4f0:
            irq = off - 0x400
            return sum(self.prio[irq + 16 + i] << (8 * i) for i in range(size))
        if off == 0xd00:
            return 0x410FC241                    # CPUID: Cortex-M4 r0p1
        if off == 0xd04:
            v = self.m.active[-1] if self.m.active else 0
            if EXC_PENDSV in self.pending:
                v |= 1 << 28
            if EXC_SYSTICK in self.pending:
                v |= 1 << 26
            return v
        if off == 0xd08:
            return self.vtor
        if 0xd18 <= off < 0xd24:
            exc = off - 0xd18 + 4
            return sum(self.prio[exc + i] << (8 * i) for i in range(size))
        return super().read(off, size)

    def write(self, off, size, v):
        if off == 0x010:
            self.systick_ctrl = v & 7
            self.m.systick_flag = False
        elif off == 0x014:
            self.systick_load = v & 0xffffff
        elif off == 0x018:
            pass
        elif 0x100 <= off < 0x140:
            n = (off - 0x100) * 8
            self.enabled |= {n + i + 16 for i in range(32) if v >> i & 1}
        elif 0x180 <= off < 0x1c0:
            n = (off - 0x180) * 8
            self.enabled -= {n + i + 16 for i in range(32) if v >> i & 1}
        elif 0x200 <= off < 0x240:
            n = (off - 0x200) * 8
            self.pending |= {n + i + 16 for i in range(32) if v >> i & 1}
        elif 0x280 <= off < 0x2c0:
            n = (off - 0x280) * 8
            self.pending -= {n + i + 16 for i in range(32) if v >> i & 1}
        elif 0x400 <= off < 0x4f0:
            for i in range(size):
                self.prio[off - 0x400 + 16 + i] = (v >> (8 * i)) & 0xff
        elif off == 0xd04:
            if v & (1 << 28):
                self.pending.add(EXC_PENDSV)
                self.m.stop_after_store()
            if v & (1 << 27):
                self.pending.discard(EXC_PENDSV)
            if v & (1 << 26):
                self.pending.add(EXC_SYSTICK)
            if v & (1 << 25):
                self.pending.discard(EXC_SYSTICK)
        elif off == 0xd08:
            self.vtor = v
        elif off == 0xd0c:
            if (v >> 16) == 0x05FA and v & 4:
                self.m.request_reset('SYSRESETREQ')
        elif 0xd18 <= off < 0xd24:
            for i in range(size):
                self.prio[off - 0xd18 + 4 + i] = (v >> (8 * i)) & 0xff
        else:
            super().write(off, size, v)

    def set_pending(self, irq):
        """Raise a peripheral interrupt (IRQ number, not exception number)."""
        self.pending.add(irq + 16)
        if (irq + 16) in self.enabled and self.m._in_slice:
            self.m.stop_after_store()   # raised by a register write: take it before the next insn


def _timer_resolution_1ms():
    """Windows timers default to 15.6 ms, which would make every CPU slice that long."""
    try:
        import ctypes
        ctypes.WinDLL('winmm').timeBeginPeriod(1)
    except (OSError, AttributeError):
        pass


class Machine:
    def __init__(self, image, trace_mmio=False, slice_instr=20000, ips=50e6, tick_hz=1000,
                 clock='wall', slice_us=1000, log=print):
        self.log = log
        self.trace_all = trace_mmio
        self.slice_instr = slice_instr
        self.ips = ips
        self.clock = clock
        if clock == 'wall' and slice_instr == 20000:
            self.slice_instr = 100000        # bigger slices: less Python overhead per instruction
        self.slice_us = slice_us
        self.vtime = 0.0
        self.timers = []                 # (due, fn) one-shot events in virtual time
        self.tick_s = 1.0 / tick_hz
        self.devices = []
        self.mmio_seen = defaultdict(int)
        self.active = []                  # stack of active exception numbers
        self.systick_flag = False
        self.reset_reason = None
        self.halted = False
        self.wfi = False
        self.stats = defaultdict(int)
        self._poll_key, self._poll_n = None, 0
        self._stop_issued = False
        self._note = None
        self._replays = {}
        self._last_access = None
        self.opt_it = True
        self._desync_logged = False
        from collections import deque
        self.trace = deque(maxlen=40)
        self._in_slice = False
        self._exit_kind = {}
        self._exits = set()
        self._exits_dirty = True
        self._preempt_points = set()
        self._tramp = {}
        self._it_cache = {}
        self._dev_tick = -1.0
        self._tramp_frozen = False
        self._last_flush = 0.0
        self._event = None
        self.tick_backlog = 0
        import queue
        self._inbox = queue.Queue()
        from capstone import CS_ARCH_ARM, CS_MODE_THUMB, CS_MODE_MCLASS, Cs
        self._cs = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)

        uc = self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(UC_CPU_ARM_CORTEX_M4)
        for base, size in (SRAM0, SRAM1, XIP):
            uc.mem_map(base, size)
        uc.mem_map(0xFFFFF000, 0x1000)
        uc.mem_map(self.TRAMP, 0x10000)
        self.scs = SystemControl(self)
        self.add_device(self.scs)
        uc.hook_add(UC_HOOK_INTR, self._on_intr)
        # keeps PC exact in MMIO callbacks (see stop_after_store)
        for lo, hi in ((0x40000000, 0x4fffffff), (0xE0000000, 0xE00FFFFF)):
            uc.hook_add(UC_HOOK_MEM_WRITE | UC_HOOK_MEM_READ, lambda *a: None, begin=lo, end=hi)
        uc.hook_add(UC_HOOK_MEM_UNMAPPED, self._on_unmapped)
        uc.ctl_exits_enabled(True)
        self.load_image(image)
        self.last_tick = 0.0

    # ---- setup
    def add_device(self, dev):
        self.devices.append(dev)
        self.uc.mmio_map(dev.base, dev.size, dev._read, None, dev._write, None)
        return dev

    def load_image(self, path):
        with open(path, 'rb') as image:
            d = image.read()
        if d[:4] != b'MRVL':
            raise ValueError('not an MRVL image')
        n, entry = u32(d, 12), u32(d, 16)
        self.segments = []
        for i in range(n):
            _t, fo, ln, la, _crc = struct.unpack_from('<IIIII', d, 20 + 20 * i)
            self.segments.append((fo, ln, la))
        # The flash controller maps the image so that file offset 0 is at 0x1f000000.
        self.uc.mem_write(XIP[0], d)
        self.image_size = len(d)
        for fo, ln, la in self.segments:
            if not (XIP[0] <= la < XIP[0] + XIP[1]):
                self.uc.mem_write(la, d[fo:fo + ln])
        self.entry = entry
        vt = SRAM0[0]
        self.scs.vtor = vt
        self.uc.reg_write(UC_ARM_REG_MSP, u32(self.uc.mem_read(vt, 4)))
        self.uc.reg_write(UC_ARM_REG_SP, u32(self.uc.mem_read(vt, 4)))
        self.uc.reg_write(UC_ARM_REG_PC, entry | 1)

    # Code addresses where the emulator must act are Unicorn "exits": execution stops before
    # the instruction, with no per-instruction hook (code hooks make Unicorn several times slower).
    def hle(self, addr, fn):
        """Replace the function at addr with fn(machine); fn returns r0, None, or NOT_HANDLED to
        let the real function run this time."""
        self._exit_kind[addr & ~1] = ('hle', fn)
        self._exits_dirty = True

    def watch(self, addr, fn):
        """Call fn(machine) whenever execution reaches addr; the instruction then runs as usual."""
        self._exit_kind[addr & ~1] = ('watch', fn)
        self._exits_dirty = True
        self._make_tramp(addr & ~1)

    NOT_HANDLED = object()

    def _apply_exits(self):
        """Exits = the fixed points plus the interrupt-unmask points. Changing the list makes
        Unicorn drop its translated code, so it is set once."""
        if not self._exits_dirty:
            return
        want = set(self._exit_kind) | self._preempt_points
        if want != self._exits or self._exits_dirty:
            self._exits = want
            self._exits_dirty = False
            self.uc.ctl_set_exits(sorted(want) or [0xFFFFFFFE])

    TRAMP = 0x0ff00000            # trampoline slots (own mapping, written before running)

    def _step_past(self, pc):
        """Continue from an exit address. Unicorn will not start at an exit, so the instruction
        runs from a trampoline copy followed by a jump back; instructions that use PC (or that
        sit in an IT block) are stepped by briefly removing the exit instead (slower)."""
        uc = self.uc
        slot = self._tramp.get(pc)
        if slot is None:
            slot = self._make_tramp(pc)
        if slot:
            uc.reg_write(UC_ARM_REG_PC, slot | 1)
            return
        uc.ctl_set_exits(sorted(self._exits - {pc}) or [0xFFFFFFFE])
        self._in_slice = True
        try:
            uc.emu_start(pc | 1, 0, count=1)
        finally:
            self._in_slice = False
            uc.ctl_set_exits(sorted(self._exits) or [0xFFFFFFFE])

    def _make_tramp(self, pc):
        # A second watch replaces the callback, but must keep the same slot.
        # Allocating again without growing the dict aliases the next new PC.
        if pc in self._tramp:
            return self._tramp[pc]
        if self._tramp_frozen:
            self._tramp[pc] = 0          # no code writes once running (Unicorn mishandles them)
            return 0
        code = bytes(self.uc.mem_read(pc, 4))
        insn = next(self._cs.disasm(code, pc, 1), None)
        if insn is None or 'pc' in insn.op_str or insn.mnemonic.split('.')[0] in (
                'b', 'bl', 'blx', 'cbz', 'cbnz', 'adr', 'tbb', 'tbh', 'it', 'ite', 'itt', 'itte',
                'ittt', 'iteee', 'itet', 'itee', 'ittee', 'ittte', 'itett') \
                or insn.mnemonic.startswith('it') or self._in_it_block(pc):
            self._tramp[pc] = 0
            return 0
        slot = self.TRAMP + 16 * len(self._tramp)
        body = bytes(insn.bytes)
        if len(body) == 2:
            body += b'\x00\xbf'                              # nop: align the jump to 4
        body += bytes.fromhex('dff800f0')                     # ldr.w pc, [pc, #0]
        body += struct.pack('<I', (pc + insn.size) | 1)      # literal: back to the next insn
        self.uc.mem_write(slot, body)
        self._tramp[pc] = slot
        return slot

    def _at_exit(self, pc):
        """Handle an exit hit. Returns True if the CPU must step past pc before continuing."""
        kind = self._exit_kind.get(pc)
        if kind is not None and kind[0] == 'hle':
            r = kind[1](self)
            if r is self.NOT_HANDLED:
                return True
            uc = self.uc
            if r is not None:
                uc.reg_write(UC_ARM_REG_R0, r & 0xffffffff)
            uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR) | 1)
            return False
        if kind is not None and kind[0] == 'watch':
            kind[1](self)
            return not self.take_pending() if pc in self._preempt_points else True
        if kind is not None and kind[0] == 'idle':
            if self.take_pending():
                return False
            self.wfi = True
            self.stats['idle'] += 1
            return True
        if pc in self._preempt_points:
            return not self.take_pending()
        return True

    def arg(self, i):
        return self.uc.reg_read((UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3)[i])

    def cstr(self, addr, limit=200):
        try:
            b = bytes(self.uc.mem_read(addr, limit))
        except UcError:
            return f'<{addr:#x}>'
        return b.split(b'\0', 1)[0].decode('latin-1')

    # ---- precise interrupt entry
    def stop_after_store(self):
        """Called from an MMIO callback: stop the CPU so a newly pended exception is taken before
        the next instruction. Unicorn then executes the access again; Device swallows the replay."""
        if self.active or not self._in_slice:
            return                  # in a handler: taken by tail-chaining on exception return
        self.uc.emu_stop()
        self._stop_issued = True

    def _in_it_block(self, pc):
        """Is the instruction at pc inside a Thumb IT block? Unicorn keeps IT state internally
        (it is not in XPSR): an exception entered there runs the handler's first instructions
        under the block's condition (a skipped push, then a bad pop), and the interrupted code
        loses its condition on return. So exceptions are never entered inside a block."""
        try:
            code = bytes(self.uc.mem_read(pc - 8, 20))   # up to 8 bytes back, 12 ahead
        except UcError:
            return False
        for back in (2, 4, 6, 8):
            start = pc - back
            insns = list(self._cs.disasm(code[8 - back:], start, 6))
            if not insns or not insns[0].mnemonic.startswith('it'):
                continue
            n = len(insns[0].mnemonic) - 1            # it=1, itt/ite=2 ...
            a, k = start + insns[0].size, 0
            for i in insns[1:]:
                k += 1
                if i.address == pc:
                    return k <= n
                if k >= n:
                    break
        return False

    def _leave_it_block(self):
        uc = self.uc
        for _ in range(4):
            pc = uc.reg_read(UC_ARM_REG_PC)
            it = self._it_cache.get(pc)
            if it is None:
                it = self._it_cache[pc] = self._in_it_block(pc)
            if not it:
                return
            self._in_slice = True
            uc.emu_start(pc | 1, 0xFFFFFFFE, count=1)
            self._in_slice = False
            self._last_access = None

    def _check_mode(self):
        """Our list of active exceptions must agree with the CPU's IPSR and stack selection."""
        ipsr = self.uc.reg_read(UC_ARM_REG_IPSR)
        want = self.active[-1] if self.active else 0
        if ipsr != want and not self._desync_logged:
            self._desync_logged = True
            self.log(f'!! mode desync: IPSR {ipsr} but active {self.active} at pc '
                     f'{self.uc.reg_read(UC_ARM_REG_PC):#x}; recent: {list(self.trace)[-6:]}')

    def install_preempt_points(self):
        """The instruction after every 'msr basepri' / 'msr primask' / 'cpsie': when code lowers
        its interrupt mask, a pending exception must be taken right there."""
        from capstone import CS_ARCH_ARM, CS_MODE_THUMB, CS_MODE_MCLASS, Cs
        md = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)
        md.skipdata = True
        points = set()
        for base, size in ((SRAM0[0], 0x10000), (XIP[0], self.image_size)):
            code = bytes(self.uc.mem_read(base, size))
            for i in md.disasm(code, base):
                if (i.mnemonic == 'msr' and ('basepri' in i.op_str or 'primask' in i.op_str)) or \
                        i.mnemonic.startswith('cpsie'):
                    points.add(i.address + i.size)
        self._preempt_points = points
        self._exits_dirty = True
        for a in sorted(points):
            self._make_tramp(a)
        self.log(f'[cpu] {len(points)} interrupt-unmask points')

    def set_idle(self, addr):
        """addr: an instruction that only the idle task runs, once per idle loop. When it runs
        with nothing to do, the CPU sleeps until the next timer event instead of spinning."""
        self._exit_kind[addr & ~1] = ('idle', None)
        self._exits_dirty = True
        self._make_tramp(addr & ~1)

    def can_take(self):
        cands = [e for e in self.scs.pending if e < 16 or e in self.scs.enabled]
        if not cands:
            return False
        exc = min(cands, key=lambda e: (self._exc_prio(e), e))
        return self._exc_prio(exc) < self.current_priority()

    # ---- tracing
    def mmio_trace(self, dev, kind, off, size, value):
        key = (dev.name, kind, off)
        self.mmio_seen[key] += 1
        if kind == 'r':
            if key == self._poll_key:
                self._poll_n += 1
                if self._poll_n == 100000:
                    self.log(f'?? polling {dev.name}+{off:#x} (value {value:#x}) '
                             f'pc {self.uc.reg_read(UC_ARM_REG_PC):#010x}')
            else:
                self._poll_key, self._poll_n = key, 0
        if self.trace_all or self.mmio_seen[key] == 1:
            pc = self.uc.reg_read(UC_ARM_REG_PC)
            self.log(f'  mmio {kind} {dev.name}+{off:#05x} ({dev.base + off:#010x}) '
                     f'size {size} = {value:#x}  pc {pc:#010x}')

    def _on_unmapped(self, uc, access, addr, size, value, ud):
        pc = uc.reg_read(UC_ARM_REG_PC)
        self.log(f'!! unmapped access {access} at {addr:#010x} size {size} pc {pc:#010x}')
        self.halted = True
        return False

    # ---- exceptions
    def request_reset(self, why):
        self.log(f'** reset requested: {why}')
        self.reset_reason = why
        self.halted = True
        self.uc.emu_stop()

    def _rd(self, a):
        return u32(self.uc.mem_read(a, 4))

    def _exc_prio(self, exc):
        if exc < 4:
            return -1
        return self.scs.prio[exc]

    def current_priority(self):
        p = 256
        if self.active:
            p = min(self._exc_prio(e) for e in self.active)
        if self.uc.reg_read(UC_ARM_REG_PRIMASK) & 1:
            p = min(p, 0)
        bp = self.uc.reg_read(UC_ARM_REG_BASEPRI) & 0xff
        if bp:
            p = min(p, bp)
        return p

    def take_pending(self):
        """Enter the most urgent pending exception that is allowed to run now."""
        cands = [e for e in self.scs.pending
                 if e < 16 or e in self.scs.enabled]
        if not cands:
            return False
        exc = min(cands, key=lambda e: (self._exc_prio(e), e))
        if self._exc_prio(exc) >= self.current_priority():
            return False
        self.scs.pending.discard(exc)
        self.enter(exc)
        return True

    # Every exception uses the Cortex-M4F extended frame (S0-S15 and FPSCR saved), as hardware
    # does when the interrupted code has used the FPU. GCC keeps integer values in S registers,
    # so they must survive task switches; FreeRTOS's PendSV then saves S16-S31 too.
    FP_REGS = [globals()[f'UC_ARM_REG_S{i}'] for i in range(16)]
    BASIC = (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2, UC_ARM_REG_R3, UC_ARM_REG_R12,
             UC_ARM_REG_LR)

    def enter(self, exc, return_pc=None):
        uc = self.uc
        in_thread = not self.active
        control = uc.reg_read(UC_ARM_REG_CONTROL)
        use_psp = in_thread and (control & 2)
        # As on hardware: the extended frame (S0-S15, FPSCR) only if the interrupted code has
        # used the FPU since its context began (CONTROL.FPCA, which Unicorn maintains).
        fp = bool(control & 4)
        sp = uc.reg_read(UC_ARM_REG_PSP if use_psp else UC_ARM_REG_MSP)
        basic = [uc.reg_read(r) for r in self.BASIC + (UC_ARM_REG_PC, UC_ARM_REG_XPSR)]
        pc = basic[6] if return_pc is None else return_pc
        xpsr = basic[7] | (1 << 24)
        n = 26 if fp else 8
        pad = (sp - 4 * n) & 4
        sp = (sp - 4 * n - pad) & 0xffffffff
        xpsr = (xpsr | (1 << 9)) if pad else (xpsr & ~(1 << 9))
        words = list(basic[:6]) + [pc & ~1, xpsr & 0xffffffff]
        if fp:
            words += [uc.reg_read(r) for r in self.FP_REGS + [UC_ARM_REG_FPSCR]] + [0]
        uc.mem_write(sp, struct.pack(f'<{n}I', *[w & 0xffffffff for w in words]))
        if use_psp:
            uc.reg_write(UC_ARM_REG_PSP, sp)
            uc.reg_write(UC_ARM_REG_CONTROL, control & ~2 & ~4)
            exc_return = 0xFFFFFFED if fp else 0xFFFFFFFD
        else:
            uc.reg_write(UC_ARM_REG_MSP, sp)
            uc.reg_write(UC_ARM_REG_SP, sp)
            uc.reg_write(UC_ARM_REG_CONTROL, control & ~4)
            exc_return = (0xFFFFFFE9 if in_thread else 0xFFFFFFE1) | (0 if fp else 0x10)
        self.active.append(exc)
        self.trace.append(('enter', round(self.vtime, 5), exc, hex(sp), hex(pc), exc_return & 0xff))
        uc.reg_write(UC_ARM_REG_IPSR, exc)
        uc.reg_write(UC_ARM_REG_LR, exc_return)
        uc.reg_write(UC_ARM_REG_PC, self._rd(self.scs.vtor + 4 * exc) | 1)
        self.stats[f'exc{exc}'] += 1

    def exit(self, exc_return):
        uc = self.uc
        to_psp = bool(exc_return & 4)
        extended = not (exc_return & 0x10)
        # still in handler mode here, so PSP reads the banked task stack pointer
        sp = uc.reg_read(UC_ARM_REG_PSP if to_psp else UC_ARM_REG_MSP)
        n = 26 if extended else 8
        r = struct.unpack(f'<{n}I', bytes(uc.mem_read(sp, 4 * n)))
        sp += 4 * n
        if r[7] & (1 << 9):
            sp += 4
        if self.active:
            self.active.pop()
        self.trace.append(('exit', round(self.vtime, 5), exc_return & 0xff, hex(sp), hex(r[6])))
        ipsr = self.active[-1] if self.active else 0
        # Order matters: Unicorn (QEMU) only swaps the banked stack pointers on a CONTROL.SPSEL
        # write in thread mode, so leave handler mode first.
        uc.reg_write(UC_ARM_REG_IPSR, ipsr)
        control = uc.reg_read(UC_ARM_REG_CONTROL) & ~4
        if extended:
            control |= 4
        if to_psp:
            uc.reg_write(UC_ARM_REG_CONTROL, control | 2)
            uc.reg_write(UC_ARM_REG_PSP, sp)
        else:
            uc.reg_write(UC_ARM_REG_CONTROL, control)
            uc.reg_write(UC_ARM_REG_MSP, sp)
            uc.reg_write(UC_ARM_REG_SP, sp)
        regs = list(zip(self.BASIC, r[:6]))
        if extended:
            regs += list(zip(self.FP_REGS, r[8:24])) + [(UC_ARM_REG_FPSCR, r[24])]
        regs += [(UC_ARM_REG_XPSR, (r[7] & ~0x3ff) | ipsr), (UC_ARM_REG_PC, r[6] | 1)]
        for reg, v in regs:
            uc.reg_write(reg, v)

    def _on_intr(self, uc, intno, ud):
        """CPU exceptions Unicorn reports. Nothing is changed here: the hook records the event
        and stops the CPU, and run() handles it between slices. (Changing registers inside a hook
        while Unicorn's timeout thread may stop the CPU corrupts state.)"""
        pc = uc.reg_read(UC_ARM_REG_PC)
        if intno == INTR_EXC_EXIT:
            self._event = ('exit', pc | 1)
        elif intno == INTR_SWI:
            self._event = ('svc', pc)        # PC already points after the SVC instruction
        elif intno == INTR_HLT:
            self._event = ('wfi', pc)
        elif intno == INTR_BKPT:
            self.log(f'** breakpoint at {pc:#010x}')
            self.halted = True
        else:
            self.log(f'!! unexpected cpu exception {intno} at {pc:#010x}')
            self.halted = True
        uc.emu_stop()

    def handle_event(self):
        ev, self._event = self._event, None
        if ev is None:
            return
        kind, arg = ev
        if kind == 'exit':
            done = self.active[-1] if self.active else None
            self.exit(arg)
            if done == EXC_SYSTICK and self.tick_backlog:
                self.tick_backlog -= 1
                self.scs.pending.add(EXC_SYSTICK)
            self.take_pending()                  # tail-chaining
        elif kind == 'svc':
            self.enter(EXC_SVC, return_pc=arg)
        elif kind == 'wfi':
            self.wfi = True

    # ---- time
    def now(self):
        return self.vtime

    def post(self, fn):
        """Run fn(machine) on the emulator thread at the next slice boundary (thread-safe)."""
        self._inbox.put(fn)

    def after(self, seconds, fn):
        """Run fn(machine) once, `seconds` of virtual time from now."""
        self.timers.append((self.vtime + seconds, fn))

    def advance_time(self):
        now = self.vtime
        while not self._inbox.empty():
            self._inbox.get_nowait()(self)
        st = self.scs.systick_ctrl
        if st & 1 and now - self.last_tick >= self.tick_s:
            n = int((now - self.last_tick) / self.tick_s)
            self.last_tick += self.tick_s * n
            self.systick_flag = True
            if st & 2:
                # FreeRTOS counts one tick per interrupt: deliver missed ticks back to back
                self.tick_backlog = min(self.tick_backlog + n, 200)
                if EXC_SYSTICK not in self.scs.pending:
                    self.tick_backlog -= 1
                    self.scs.pending.add(EXC_SYSTICK)
        if self.timers:
            due = [x for x in self.timers if x[0] <= now]
            if due:
                self.timers = [x for x in self.timers if x[0] > now]
                for _, fn in sorted(due, key=lambda x: x[0]):
                    fn(self)
        if now - self._dev_tick >= 0.0005 or self.clock != 'wall':
            self._dev_tick = now
            for dev in self.devices:
                tick = getattr(dev, 'tick', None)
                if tick:
                    tick(now)

    def _device_due_soon(self):
        for dev in self.devices:
            ne = getattr(dev, 'next_event', None)
            if ne:
                v = ne()
                if v is not None and v - self.vtime < 0.004:
                    return True
        return False

    def next_event(self):
        cands = [self.last_tick + self.tick_s] if self.scs.systick_ctrl & 1 else []
        cands += [x[0] for x in self.timers]
        for dev in self.devices:
            ne = getattr(dev, 'next_event', None)
            if ne:
                v = ne()
                if v is not None:
                    cands.append(v)
        return min(cands) if cands else self.vtime + 0.001

    # ---- running
    def run(self, seconds=None, until=None):
        """Run for `seconds` of virtual time (or until until(machine) is true).

        Every slice is bounded by an instruction count, so the CPU only ever stops at an
        instruction boundary, at an exit address, or where a hook asked it to (and then exactly
        on the access that asked). An earlier version ended slices from a timer thread; those
        stops landed in the middle of register accesses at unpredictable points."""
        t_end = None if seconds is None else self.vtime + seconds
        uc = self.uc
        self._tramp_frozen = True
        wall = self.clock == 'wall'
        if wall:
            _timer_resolution_1ms()
            wall_last = time.perf_counter()
            last_flush = wall_last
        step = None
        while not self.halted:
            if wall:
                # A busy slice can include many driver exits, a screen render or
                # a host scheduling pause. Charging all that time at once lets a burst
                # of SysTicks time out a transaction before its UART ISR gets to run.
                # Allow several dispatches per tick. Never repay lost time as a burst.
                now = time.perf_counter()
                limit = self.tick_s if self.wfi else self.tick_s / 4
                self.vtime += min(now - wall_last, limit)
                wall_last = now
            if t_end is not None and self.vtime >= t_end:
                break
            if until and until(self):
                break
            self.advance_time()
            if self.vtime - self._last_flush > 5.0 or (wall and now - last_flush > 5.0):
                # Unicorn on Windows overruns its translated-code buffer after a few minutes of
                # many short runs (native access violation); flushing it regularly avoids that.
                self._last_flush = self.vtime
                if wall:
                    last_flush = now
                uc.ctl_flush_tb()
            if self.wfi:
                if not any(e < 16 or e in self.scs.enabled for e in self.scs.pending):
                    if wall:
                        time.sleep(max(0.0, min(0.002, self.next_event() - self.vtime)))
                    else:
                        # Rounding can leave (deadline - last_tick) just shy of
                        # one tick. Move past the deadline instead of sleeping
                        # forever at the same representable instant.
                        self.vtime = math.nextafter(max(self.vtime, self.next_event()), math.inf)
                    continue
                self.wfi = False
            if self.take_pending():
                step = None                  # left that instruction for a handler
            self._apply_exits()
            try:
                pc = uc.reg_read(UC_ARM_REG_PC)
                if step == pc:
                    self._step_past(pc)
                    pc = uc.reg_read(UC_ARM_REG_PC)
                step = None
                if self._event is None:
                    self._in_slice = True
                    # short slices while a device (a UART sending) has something due soon, so
                    # its interrupts are not held up behind a long stretch of busy code
                    count = self.slice_instr
                    if wall and self._device_due_soon():
                        count = 3000
                    uc.emu_start(pc | 1, 0, count=count)
                    # Limit batches of driver and arithmetic exits so the clock,
                    # buttons and pending interrupts get serviced during long runs.
                    for _ in range(32):
                        if self._event is not None or self._note is not None:
                            break
                        pc = uc.reg_read(UC_ARM_REG_PC)
                        kind = self._exit_kind.get(pc)
                        if kind is not None and kind[0] == 'hle':
                            r = kind[1](self)
                            if r is self.NOT_HANDLED:
                                break
                            if r is not None:
                                uc.reg_write(UC_ARM_REG_R0, r & 0xffffffff)
                            nxt = uc.reg_read(UC_ARM_REG_LR) | 1
                        elif kind is None and pc in self._preempt_points and \
                                not (self.scs.pending and self.can_take()):
                            slot = self._tramp.get(pc)
                            if slot is None:
                                slot = self._make_tramp(pc)
                            if not slot:
                                break
                            nxt = slot | 1
                        else:
                            break
                        uc.emu_start(nxt, 0, count=self.slice_instr)
                    self._in_slice = False
                self._stop_issued = False
                note, self._note = self._note, None
                if note is not None and uc.reg_read(UC_ARM_REG_PC) == note[0][0]:
                    if len(self._replays) > 64:
                        self._replays.clear()
                    self._replays[note[0]] = note[1]
                if self._event is None:
                    pc = uc.reg_read(UC_ARM_REG_PC)
                    self._leave_it_block()
                    pc = uc.reg_read(UC_ARM_REG_PC)
                    if pc in self._exits and self._at_exit(pc):
                        step = pc
                else:
                    self.handle_event()
                self._check_mode()
            except UcError as e:
                self._in_slice = False
                self.log(f'!! cpu stopped: {e} at pc {uc.reg_read(UC_ARM_REG_PC):#010x} '
                         f'lr {uc.reg_read(UC_ARM_REG_LR):#010x}')
                self.halted = True
            if not wall:
                self.vtime += self.slice_instr / self.ips
            self.stats['slices'] += 1

    def regs(self):
        uc = self.uc
        names = ['R0', 'R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'R8', 'R9', 'R10', 'R11', 'R12',
                 'SP', 'LR', 'PC', 'MSP', 'PSP', 'CONTROL', 'XPSR', 'PRIMASK', 'BASEPRI']
        return {n: uc.reg_read(globals()['UC_ARM_REG_' + n]) for n in names}
