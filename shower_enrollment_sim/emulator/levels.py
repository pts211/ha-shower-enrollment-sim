"""Load an optional Thumb UI experiment in Unicorn only. No MRVL image is written."""
import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from .machine import XIP

NATIVE = Path(__file__).parent / 'native'
BASE = 0x1fe00000
SCRATCH = 0x21000000
STOCK = 'c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235'
BUILT_IMAGES = {
    'fd7e04b8b544183d566a14f16a5ab4db3308f1df17d9d762aedfa22d7e61e996': ('3.3.6', 3),
    '5b7a783622bb7dca7ea2dc3d4148fb9f7099d3437dc1ae003aa3eca0d98731ab': ('3.3.7', 4),
    '97c8f9b3d5d07ff65393ab0cd93c13c1a74db893a08ef6f4d2eb58595838b653': ('3.3.4', 3),
    '8181e539da577287ed106badb7733dff0458801584cdaf5dfa68cc66626a3b5b': ('3.3.5', 4),
}


def find_zig():
    for name in ('zig.exe', 'zig'):
        path = NATIVE.parents[1] / 'work' / 'levels-compiler' / 'ziglang' / name
        if path.is_file():
            return str(path)
    return shutil.which('zig')


def compile_ui(*, room=False, integrated=False):
    zig = find_zig()
    if not zig:
        raise RuntimeError('Install Zig for the native preview: python -m pip install '
                           '--target work/levels-compiler ziglang==0.14.1')
    with tempfile.TemporaryDirectory() as tmp:
        elf, binary = Path(tmp) / 'ui.elf', Path(tmp) / 'ui.bin'
        subprocess.run([zig, 'cc', '-target', 'thumb-freestanding-eabi', '-mcpu=cortex_m4',
                        '-Oz', '-ffreestanding', '-fno-stack-protector', '-nostdlib',
                        '-Wall', '-Werror', *(['-DROOM'] if room else []),
                        *(['-DSIMULATOR', '-DOUTLETS=3'] if integrated else []),
                        '-T', NATIVE / 'levels.ld', '-o', elf,
                        NATIVE / 'levels.c'], check=True)
        subprocess.run([zig, 'objcopy', '-O', 'binary', elf, binary], check=True)
        return binary.read_bytes()


def _bl(site, target):
    """Encode a Thumb-2 BL with a signed 25-bit PC-relative displacement."""
    offset = target - site - 4
    if offset & 1 or not -(1 << 24) <= offset < (1 << 24):
        raise ValueError('unaligned or unreachable Thumb call')
    sign = (offset >> 24) & 1
    j1 = 1 ^ sign ^ ((offset >> 23) & 1)
    j2 = 1 ^ sign ^ ((offset >> 22) & 1)
    return struct.pack('<HH', 0xf000 | sign << 10 | ((offset >> 12) & 0x3ff),
                       0xd000 | j1 << 13 | j2 << 11 | ((offset >> 1) & 0x7ff))


def redirects(code, count, *, flow, room, local_moen, integrated=False):
    """Thumb call sites shared by the preview and offline controller build."""
    normal, notice, button, hold, write, save, start = struct.unpack_from('<7I', code)
    remote, position, center = struct.unpack_from('<3I', code, 28)
    preheat, finish, background, snap, greeting = struct.unpack_from('<5I', code, 40)
    calls = [(0x1f00c6c8, 0x1f00ba88, preheat),
             (0x1f00c828, 0x1f00ba88, normal), (0x1f00c878, 0x1f00ba88, notice),
             (0x1f00c9f2, 0x1f017310, finish),
             (0x1f00c66e, 0x1f0089d0, greeting),
             (0x1f00c732, 0x1f00b7f8, background), (0x1f00b83a, 0x1f00b7f8, snap),
             (0x1f015602, 0x1f01556c, button), (0x1f015614, 0x1f01556c, button),
             (0x1f0155f4, 0x1f078048, hold)]
    # Only the shower screen's temperature, time and greeting use the narrower area.
    calls.extend((site, 0x1f017428, position) for site in (
        0x1f00b886, 0x1f00b8fc, 0x1f00b9a2, 0x1f00b9d8,
        0x1f00ba42, 0x1f00ba5e, 0x1f00ba7a))
    calls.extend((site, 0x1f00b1c8, center) for site in (
        0x1f00c89a, 0x1f00c966, 0x1f00c988, 0x1f00c99e, 0x1f00c9c8, 0x1f00c9dc))
    if flow:
        calls.extend([(0x1f006b0e, 0x1f006a7c, write),
                      (0x1f00563c, 0x1f008630, save),
                      (0x1f005a50, 0x1f004d34, start),
                      (0x1f005a64, 0x1f004d34, start),
                      (0x1f005a96, 0x1f004d34, start)])
    if local_moen:
        calls.append((0x1f0116d6, 0x1f005480, remote))
    if room:
        if count != 3:
            raise ValueError('ESPHome demo requires the three-outlet layout')
        tick, home, title = struct.unpack_from('<3I', code, 68 if integrated else 60)
        calls.extend([(0x1f0155be, 0x1f015480, tick), (0x1f00bfaa, 0x1f017310, home),
                      (0x1f00bdb8, 0x1f00b788, title)])
    return calls


def install_room(m, code, network):
    """Overlay only room-aware drawing and key handlers on a verified 3.3.6 guest."""
    from .room import RoomStream
    uc = m.uc
    digest = hashlib.sha256(uc.mem_read(XIP[0], m.image_size)).hexdigest()
    if (m.now() or BUILT_IMAGES.get(digest) != ('3.3.6', 3) or
            getattr(m, 'built_count', None) != 3 or not 80 < len(code) <= 0x10000):
        raise ValueError('combined room controls require the three-row 3.3.6 image before boot')
    # Recover the original targets from the standalone extension's entry table.
    # Keep its preset storage, report hooks, valve writes and flow state intact.
    entries = uc.mem_read(0x1f092a88, 76)
    old = {site: target & ~1 for site, _, target in
           redirects(entries, 3, flow=True, room=False, local_moen=True)}
    sites = {0x1f00c6c8, 0x1f00c9f2, 0x1f015602, 0x1f015614, 0x1f0155f4, 0x1f0155be,
             0x1f00bfaa, 0x1f00bdb8}
    updates = {}
    for site, stock, target in redirects(code, 3, flow=True, room=True, local_moen=True, integrated=True):
        if site not in sites:
            continue
        if (not target & 1 or not BASE + 80 <= target < BASE + len(code)
                or uc.mem_read(site, 4) != _bl(site, old.get(site, stock))):
            raise ValueError(f'incompatible room overlay at {site:#x}')
        updates[site] = _bl(site, target & ~1)
    if updates.keys() != sites:
        raise ValueError('incomplete room overlay')
    uc.mem_map(SCRATCH, 4096)
    uc.mem_write(BASE, code)
    for site, call in updates.items():
        uc.mem_write(site, call)
    m.room = RoomStream(m, network)


def install(m, code, count, *, flow=False, room=False, local_moen=False):
    """Redirect calls in the virtual CPU's private, pre-boot XIP copy."""
    if count not in (3, 4) or m.now() != 0:
        raise ValueError('select three or four outlets before boot')
    uc = m.uc
    if hashlib.sha256(uc.mem_read(XIP[0], m.image_size)).hexdigest() != STOCK:
        raise ValueError('native levels preview requires unmodified controller 3.3.0')
    if local_moen and (not flow or room):
        raise ValueError('local Moen integration requires the virtual flow controller')
    header = 72 if room else 60
    if not header < len(code) <= 0x10000:
        raise ValueError('unexpected native preview size')
    if flow:
        from .valve import Valve
        if type(m.valve) is not Valve or m.uart0.device is not m.valve:
            raise ValueError('flow mode requires the built-in virtual valve')
    calls = redirects(code, count, flow=flow, room=room, local_moen=local_moen)
    for site, original, ptr in calls:
        if (not ptr & 1 or not BASE + header <= ptr < BASE + len(code)
                or uc.mem_read(site, 4) != _bl(site, original)):
            raise ValueError(f'incompatible native preview at {site:#x}')
    uc.mem_map(SCRATCH, 4096)
    uc.mem_write(SCRATCH, bytes([count, 0, 1, 0, 100, 100, 100, 100, int(flow)]))
    uc.mem_write(BASE, code)
    for site, _, ptr in calls:
        uc.mem_write(site, _bl(site, ptr & ~1))
    if room:
        from .room import RoomStream
        m.room = RoomStream(m)
    _sample(m)


def observe_image(m):
    """Read the packed state of a standalone image. No guest hooks or writes."""
    digest = hashlib.sha256(m.uc.mem_read(XIP[0], m.image_size)).hexdigest()
    if digest in BUILT_IMAGES:
        _, m.built_count = BUILT_IMAGES[digest]
        _sample(m)


def _sample(m):
    """Read virtual RAM on the emulator thread, never from the HTTP threads."""
    if hasattr(m, 'built_count'):
        count = m.built_count
        digits, keys, flags = struct.unpack('<HBB', m.uc.mem_read(0x20001954, 4))
        selected, slot = keys & 7, keys >> 6
        screen, result = flags & 7, (flags >> 4) & 7
        values = [(digits >> (4*i)) & 15 for i in range(4)]
        values = [v * 10 if 1 <= v <= 9 else 100 for v in values]
        flow = True
    else:
        data = m.uc.mem_read(SCRATCH, 11)
        count, selected, _, screen = data[:4]
        flow, slot, result = data[8:]
        values = list(data[4:8])
    if m.uc.mem_read(0x2000017b, 1)[0]:  # Fourth port may be active from a stock preset.
        count = 4
    state = m.uc.mem_read(0x20000110, 1)[0]
    available = 1 <= screen <= 4 and 2 <= state <= 4
    m.levels = dict(count=count, selected=selected if available else 0, state=state, available=available,
                    screen=('inactive', 'warming', 'ready', 'running', 'paused')[screen if available else 0],
                    values=values[:count], flow=bool(flow), slot=slot,
                    result=('none', 'saved', 'loaded', 'defaults', 'save_error',
                            'queue_error')[result] if result <= 5 else 'unknown')
    if hasattr(m, 'room'):
        m.levels['room'] = m.room.status(m)
    m.after(0.05, _sample)


def describe(m):
    """Control hints only. All button interpretation and drawing run in Thumb code."""
    from .board import SHOWER_BUTTONS
    info = m.levels
    buttons = SHOWER_BUTTONS.copy()
    if info['available'] and info['selected']:
        for i in range(info['count']):
            buttons[i] = 'Done' if i + 1 == info['selected'] else f'Edit outlet {i + 1}'
        buttons.update({6: 'Increase level', 7: 'Decrease level'})
    if info['count'] == 3:
        buttons[3] = ('Done' if info['selected'] else 'Levels') if info['available'] else 'Unused'
    if ('room' in info and not info['selected'] and
            (info['room']['home'] or info['room']['page'] or (info['available'] and info['count'] == 3))):
        from .room import describe as describe_room
        describe_room(info['room'], buttons)
    return dict(native_levels=info, button_map=buttons)
