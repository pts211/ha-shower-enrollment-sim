"""Disconnected WMSDK radio for the stock 3.3.0 guest. No host networking."""
from collections import deque
from hashlib import sha256
import struct

from .levels import STOCK, _bl
from .machine import XIP

EVENT_COMPLETION = 0x1f02c368
MAC = bytes.fromhex('020000000001')  # locally administered, only in virtual RAM
VERSION = b'14.88.36.p135\0'
GUEST_TICKS = 0x20006c60
LAST_RADIO_ACTIVITY = 0x001028a0
EVENTS = {6: 'Framework initialized', 7: 'Wi-Fi initialized',
          8: 'Station starting', 9: 'Station connecting', 10: 'Virtual station connected',
          26: 'Virtual setup access point started', 27: 'Virtual client joined',
          28: 'Virtual client left', 29: 'Virtual setup access point stopped'}


def _heartbeat(cpu):
    # The stock health monitor subtracts this value from a FreeRTOS tick
    # sample. Simulator uptime starts earlier and can underflow that subtraction.
    cpu.uc.mem_write(LAST_RADIO_ACTIVITY, bytes(cpu.uc.mem_read(GUEST_TICKS, 4)))
    cpu.after(1, _heartbeat)


def install(m, *, station=False):
    """Model driver calls below wlan_init/wlan_start. Keep the guest RTOS queues."""
    if sha256(m.uc.mem_read(XIP[0], m.image_size)).hexdigest() != STOCK:
        raise ValueError('WLAN model requires the stock 3.3.0 image')
    if 0x1f008abc in m._exit_kind:
        raise ValueError('WLAN model requires board.build(..., offline=False)')

    m.wlan_events = deque(maxlen=32)

    def framework_event(cpu):
        # A preempted instruction may be observed twice. Record only transitions.
        event = cpu.arg(0)
        if event in EVENTS and (not cpu.wlan_events or cpu.wlan_events[-1] != event):
            cpu.wlan_events.append(event)

    def wifi_init(cpu):
        cpu.uc.mem_write(0x00103974, MAC)
        # The version check also reads the fourth field of the driver banner.
        cpu.uc.mem_write(0x0010397a, b'emu,emu,emu,' + VERSION)
        if not cpu.stats['wifi_init']:
            _heartbeat(cpu)
        cpu.stats['wifi_init'] += 1
        return 0

    def version(cpu):
        cpu.uc.mem_write(cpu.arg(0), VERSION)
        cpu.stats['wifi_version'] += 1
        return 0

    def max_clients(cpu):
        cpu.uc.mem_write(cpu.arg(0), (4).to_bytes(4, 'little'))
        return 0

    def transmit(cpu):
        # Acknowledge submission, discard the frame without reading its contents.
        cpu.stats['wifi_discarded'] += 1
        return 0

    def signal(cpu):
        # WMSDK wifi_rssi_info_t. Fixed data/beacon signal and noise floor
        # for guest heartbeat queries even when no display report is requested.
        cpu.uc.mem_write(cpu.arg(0), struct.pack('<12h', -55, -95, -55, -95,
                                                40, 40, 40, 40, -55, -95, -55, -95))
        cpu.stats['wifi_signal'] += 1
        return 0

    def ready(cpu):
        cpu.setup_complete = True
        cpu.log('[wlan] stock framework started, simulated radio disconnected')

    m.hle(0x1f02c5d4, wifi_init)
    m.hle(0x1f0336a0, max_clients)
    m.hle(0x1f030a9c, lambda _: 0)  # antenna selection
    m.hle(0x1f030bbc, lambda _: 0)  # multicast filter
    m.hle(0x1f030c30, version)
    m.hle(0x1f030894, signal)
    m.hle(0x1f02cd4c, transmit)
    # Security ioctls (request 0x60000) carry key material for a protected
    # station profile. Report success and drop the request without reading it.
    m.hle(0x1f030820, lambda _: 0)
    m.hle(0x1f0307d8, lambda _: 0)
    # The disconnected guest has no usable multicast discovery interface.
    # Accept service add/remove locally. There is no discovery or publication.
    m.hle(0x1f028e70, lambda _: 0)
    m.hle(0x1f028ea6, lambda _: 0)

    # Only in the CPU's virtual instruction mapping. The stock helper queues
    # (event, SUCCESS, NULL). The manager consumes it and issues its callbacks.
    # No network name, password or frame crosses the virtual radio boundary.
    for site, event in ((0x1f02e468, 9),   # WIFI_EVENT_GET_HW_SPEC
                        (0x1f033780, 0),   # WIFI_EVENT_UAP_STARTED
                        (0x1f0334cc, 6)):  # WIFI_EVENT_UAP_STOPPED
        code = (bytes.fromhex('10b5') + bytes([event, 0x20])  # push {r4,lr}, movs r0,event
                + bytes.fromhex('0021 0022')                  # clear r1, r2
                + _bl(site + 8, EVENT_COMPLETION)
                + bytes.fromhex('0020 10bd'))                 # return 0, pop {r4,pc}
        m.uc.mem_write(site, code)
    m.watch(0x1f008ac4, ready)  # stock uFrameworkStart success path
    m.watch(0x1f008c68, framework_event)
    if station:
        # Simulate association and a lease at wlan_connect. The real WMSDK
        # callback queues WLAN_REASON_SUCCESS. The application owns link state.
        connect = 0x1f035bd4
        m.uc.mem_write(connect, bytes.fromhex('10b5 0020 0021 00bf')
                       + _bl(connect + 8, 0x1f039930) + bytes.fromhex('0020 10bd'))
        m.hle(0x1f036124, _station_address)


def _station_address(m):
    from .moen_net import ram
    if 10 not in m.wlan_events or not ram(m.arg(0), 0x44):
        return -1
    m.uc.mem_write(m.arg(0) + 0x40, bytes([192, 0, 2, 10]))
    return 0
