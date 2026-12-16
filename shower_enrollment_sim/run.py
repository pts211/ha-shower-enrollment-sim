"""One disposable guest and a localhost-only HA app. No LAN device support."""
import asyncio
import json
import os
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import secrets
import ssl
import struct
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from unicorn.arm_const import UC_ARM_REG_LR

from emulator import board, moen_net as net, wlan
from emulator.guest_http import GuestHTTP
from emulator.levels import STOCK, _bl
from emulator.phone import Phone, Screen

DOMAIN = 'shower-sim.invalid'
DOMAIN_URL = 'https://' + DOMAIN
FILES = {
    'cfw-3.3.0.decrypted.bin': STOCK,
    'rpkg-1.2.0.bin': 'a052f6842c4fb269e6a7a7e184bbcea98e641cedbfd7d9070e80664498d6f746',
    'wfw-14.88.36.p135.bin': 'b24a29ff5c45788b54fb3aaccc2c1b513d0d77a760784a143445816fdfc8fb8c',
}


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def tls(root):
    key = rsa.generate_private_key(65537, 2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, DOMAIN)])
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime(2010, 1, 1, tzinfo=timezone.utc))
            .not_valid_after(datetime(2040, 1, 1, tzinfo=timezone.utc))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(DOMAIN)]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    path = root / 'test.pem'
    path.write_bytes(cert.public_bytes(pem) + key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_ciphers('AES128-SHA256')
    ctx.load_cert_chain(path)
    path.unlink()
    return ctx


class Receiver:
    """No database, request logs, firmware, real credentials or command channel."""
    def __init__(self):
        self.count = 0
        self.invitation = secrets.token_hex(32)
        self.ticket = secrets.token_hex(32)
        self.resumed = False
        self.reboot = False
        self.rejected = False

    async def handle(self, request):
        if request.remote != net.HOST or request.host.split(':')[0] != DOMAIN:
            raise web.HTTPForbidden()
        if request.method == 'POST' and request.path == '/v7/showers':
            # The guest sends form-encoded bytes with no reliable form MIME type.
            pairs = parse_qsl(await request.text(), keep_blank_values=True, max_num_fields=32)
            form = dict(pairs)
            fresh = not self.count and not self.reboot
            serial_ok = form.get('shower[serial_number]') == net.SERIAL
            version_ok = form.get('shower[current_firmware_version]') == '3.3.0'
            invited = secrets.compare_digest(form.get('shower[user_token]', '').encode(),
                                             self.invitation.encode())
            empty = all(value in ('', '0' * 64) for name, value in pairs if name.endswith('_key]'))
            print('Synthetic request checks: fresh', fresh, 'serial', serial_ok, 'stock', version_ok,
                  'no signing identity', empty, 'invited', invited)
            if not (fresh and invited and serial_ok and version_ok and empty and len(pairs) == len(form)):
                self.rejected = True
                raise web.HTTPForbidden()
            self.count += 1
            return web.json_response({'shower_token': self.ticket}, status=201)
        if request.path == '/v3/credentials':
            if not self.count or not secrets.compare_digest(request.headers.get('Shower-Token', ''), self.ticket):
                raise web.HTTPForbidden()
            self.resumed = self.reboot
            # Registration only. No command server.
            raise web.HTTPServiceUnavailable()
        raise web.HTTPNotFound()


class FixtureNIC(net.Network):
    """Stock settings persistence in a synthetic CPU. No private manufacturing fields."""
    def __init__(self, m, port, invitation=None, *, client=False, signer=None):
        self.pending = None
        self.states = []
        self.lookups = 0
        # Supply inert, fixed-width placeholders so the table loader reaches
        # the synthetic serial. There is no signing identity in this fixture
        # unless a test passes a disposable one as `signer` (32 bytes).
        factory = dict.fromkeys(('fwupg_verify_key', 'fwupg_decrypt_key',
                                 'fwupg_signing_key'), bytes(32))
        if signer is not None:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            public = Ed25519PrivateKey.from_private_bytes(signer).public_key().public_bytes_raw()
            factory = {'fwupg_signing_key': signer, 'fwupg_verify_key': public, 'fwupg_decrypt_key': public}
        factory['serial_num'] = net.SERIAL.encode()
        super().__init__(m, {1: port}, factory)
        wlan.install(m, station=True)
        m.watch(0x1f00fe6c, self.provisioning)
        if client or invitation is not None:
            self._client_fixture(m)
        if invitation is not None:
            self._decoded_fixture(m, invitation)

    def provisioning(self, m):
        state = m.arg(0)
        if not self.states or state != self.states[-1]:
            self.states.append(state)

    def _client_fixture(self, m):
        # Synthetic client association only. Carries no setup values.
        self.join = net.START + 128
        mac = net.SCRATCH + 1024
        m.uc.mem_write(mac, bytes.fromhex('020000000002'))
        resume = bytes.fromhex('dff800f0') + struct.pack('<I', net.SCAN_RETURN)
        # r0 holds the virtual MAC. Pass (WLAN_REASON_UAP_CLIENT_ASSOC, MAC).
        m.uc.mem_write(self.join, bytes.fromhex('0146 0f20') + _bl(self.join + 4, 0x1f039930)
                       + _bl(self.join + 8, net.TICK) + resume)
        self.client_mac = mac

    def _decoded_fixture(self, m, invitation):
        # Comparison path. Already decoded setup values, bypassing the PIN,
        # session key and request parser. Never combine with a wire test.
        self.submit = net.START + 192
        resume = bytes.fromhex('dff800f0') + struct.pack('<I', net.SCAN_RETURN)
        profile = bytearray(0x15c)
        profile[:7] = b'default'
        profile[32:39] = b'Virtual'
        profile[0x114] = 1  # DHCP
        # Use the same guest setters and network submission as the parsed result.
        # Stock code persists the network and decides whether to register.
        calls = [(0x1f00fc28, invitation.encode() + b'\0'),
                 (0x1f00fd68, b'Simulator\0'),
                 (0x1f00fd88, DOMAIN_URL.encode() + b'\0'),
                 (0x1f039d5a, bytes(profile))]
        code = bytearray()
        literals = bytearray()
        pool_offset = len(calls) * 8 + 4 + len(resume)
        pos = net.SCRATCH + 1152
        for fn, data in calls:
            m.uc.mem_write(pos, data)
            # Load r0 from a literal pool following the return to the scan.
            delta = pool_offset + len(literals) - len(code) - 4
            literals.extend(struct.pack('<I', pos))
            pos += (len(data) + 3) & ~3
            code.extend(struct.pack('<HH', 0x4800 | (delta // 4), 0xbf00))
            code.extend(_bl(self.submit + len(code), fn))
        code.extend(_bl(self.submit + len(code), net.TICK) + resume)
        code.extend(literals)
        m.uc.mem_write(self.submit, bytes(code))

    def join_client(self, m):
        check(26 in m.wlan_events and not self.started, 'Setup access point unavailable')
        self.pending = (self.join, self.client_mac)
        m.run(8, until=lambda cpu: 27 in cpu.wlan_events)
        check(27 in m.wlan_events and self.lookups == 0, 'Virtual client failed to join')
        self.started = True

    def handoff(self, m):
        self.join_client(m)
        self.pending = (self.submit, 0)

    def start(self, m):
        # Never run Network.start's offline shortcut, including on reboot.
        if not self.pending or m.uc.reg_read(UC_ARM_REG_LR) != net.SCAN_RETURN:
            return m.NOT_HANDLED
        pc, arg = self.pending
        self.pending = None
        m.uc.reg_write(UC_ARM_REG_LR, pc | 1)
        return arg

    def lookup(self, m):
        if m.cstr(m.arg(0)) != DOMAIN or 10 not in m.wlan_events:
            return 0
        check(m.cstr(0x20001eca) == DOMAIN_URL, 'Guest API preference missing')
        self.lookups += 1
        return super().lookup(m)


def press(m, key, duration=.18):
    check(not m.halted and not any(m.valve.outlet_value),
          f"Guest stopped before key {key} at PC {m.regs()['PC']:#x}, reset {m.reset_reason}")
    m.iox.set_bit(key, 0)
    m.run(duration)
    m.iox.set_bit(key, 1)
    m.run(.55)
    check(not any(m.valve.outlet_value), 'Unexpected outlet state')


def first_run(m):
    check(not m.setup_complete, 'Expected initial setup')
    for screen in (9, 10, 11, 12, 13):
        check(m.uc.mem_read(0x20002278, 1)[0] == screen, 'Unexpected first-run screen')
        press(m, 3)
    m.run(5, until=lambda _: m.setup_complete)
    check(m.setup_complete and not m.halted, 'Setup incomplete')


def phone_setup(m, nic, http, screen, service):
    """The stock PIN, session key and encrypted request, over guest HTTP only."""
    nic.join_client(m)
    m.run(1.5)  # let the guest draw the PIN after the client joins
    # A phone learns the serial from the setup service announcement. The
    # virtual radio has no multicast, so read the same guest string directly.
    phone = Phone(m, http, m.cstr(0x20001c1e))
    key = phone.session(screen.pin())
    status = phone.provision(key, ssid='Virtual', password=secrets.token_urlsafe(12),
                             user_token=service.invitation, shower_name='Simulator',
                             api_server=DOMAIN_URL)
    check(status == 200 and http.requests == http.replies == 2, 'Stock setup request refused')


def exercise(images, root, port, service, decoded=False):
    flash = root / 'temporary.bin'
    for first in (True, False):
        service.reboot = not first
        m = board.build(*images, flash_file=flash, offline=False, console=None, log=lambda _: None)
        m.console.out = lambda _: None
        nic = FixtureNIC(m, port, service.invitation if first and decoded else None, client=first)
        http = screen = None
        if first and not decoded:
            http, screen = GuestHTTP(m, nic), Screen(m)
        try:
            m.run(8)
            if first:
                first_run(m)
                print('Stock first-run screens complete. Starting virtual access point.')
                press(m, 6, 5.6)
                m.run(5, until=lambda cpu: 26 in cpu.wlan_events)
                # AP startup can precede completion of the guest's setup key
                # generation. Wait on its ready byte without reading key data.
                def ready(cpu):
                    return cpu.uc.mem_read(0x20003b4c, 1)[0] == 1
                m.run(60, until=ready)
                check(ready(m) and not m.halted, 'Stock setup not ready')
                m.run(.6)  # allow the setup task to finish its 500 ms wait
                check(service.count == 0 and nic.lookups == 0, 'Premature registration')
                if decoded:
                    nic.handoff(m)
                    print('Virtual client joined. Supplying decoded comparison values.')
                else:
                    phone_setup(m, nic, http, screen, service)
                    print('Stock handlers accepted the PIN and the encrypted setup request.')
            check(m.setup_complete and not m.halted, 'Setup incomplete')
            def done(cpu):
                return service.rejected or (29 in cpu.wlan_events if first else service.resumed)
            m.run(55, until=done)
            print('New boot' if first else 'Restart', 'test lookups', nic.lookups,
                  'registrations', service.count, 'WLAN', list(m.wlan_events), 'setup', nic.states)
            check(not m.halted and not any(m.valve.outlet_value), 'Unexpected guest state')
            check(not service.rejected and service.count == 1 and nic.lookups, 'Enrollment failed')
            check(10 in m.wlan_events and done(m), 'Missing guest confirmation')
            if first:
                check(nic.states == [1, 2, 3, 4, 5, 6], 'Setup did not complete in order')
            else:
                check(26 not in m.wlan_events and 4 not in nic.states, 'Unexpected repeat setup')
                print('Authenticated return. Waiting through two radio health checks.')
                m.run(22)
                check(not m.halted and not any(m.valve.outlet_value), 'Guest stopped while idle')
                check(not service.rejected and service.count == 1, 'Repeat enrollment while idle')
                print('Still idle. Testing factory reset.')
                # Use the stock Technical Information menu on this disposable guest.
                press(m, 7, 6)
                for key in (3, 3, 7, 3):
                    press(m, key)
                if not m.halted:
                    m.run(4)
                check(m.reset_reason == 'SYSRESETREQ', 'No stock reset request')
            m.flash.save()
        finally:
            if http:
                http.shutdown()
            nic.shutdown()
    # Keep the radio but remove the phone and all host sockets after the reset.
    m = board.build(*images, flash_file=flash, offline=False, console=None, log=lambda _: None)
    wlan.install(m, station=True)
    m.console.out = lambda _: None
    m.run(8)
    first_run(m)
    m.run(2)
    check(not m.halted and list(m.wlan_events) == [6, 7], 'Reset retained network setup')
    check(not any(m.valve.outlet_value), 'Unexpected outlet state after reset')
    check(m.cstr(0x20001eca) != DOMAIN_URL, 'Reset retained test address')
    print('PASS: registered once, reused after reboot, reset restored setup with no station or test address.')


async def run(config, decoded=False):
    images = [config / name for name in FILES]
    for path in images:
        check(path.is_file() and sha256(path.read_bytes()).hexdigest() == FILES[path.name],
              'Missing or unexpected stock file: ' + path.name)
    check(net.HOST == '127.0.0.1' and net.SERIAL == '9990001', 'Simulation only')
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        receiver = Receiver()
        app = web.Application(client_max_size=2048)
        app.router.add_route('*', '/{path:.*}', receiver.handle)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        original_dns = net.DNS
        try:
            await web.TCPSite(runner, net.HOST, 0, ssl_context=tls(root)).start()
            net.DNS = {DOMAIN: 1}
            await asyncio.to_thread(exercise, images, root, runner.addresses[0][1], receiver, decoded)
        finally:
            net.DNS = original_dns
            await runner.cleanup()


if __name__ == '__main__':
    options_file = Path(os.environ.get('SHOWER_OPTIONS', '/data/options.json'))
    options = json.loads(options_file.read_text()) if options_file.is_file() else {}
    if options.get('mode') == 'service':
        # LAN listener for one named test peer. Off unless the owner selects it.
        import service
        asyncio.run(service.serve(options, options_file.with_name('registration.json'),
                                  config=os.environ.get('SHOWER_CONFIG', '/config')))
    else:
        # SHOWER_SETUP=decoded runs the earlier comparison that bypasses the phone exchange.
        asyncio.run(run(Path(os.environ.get('SHOWER_CONFIG', '/config')),
                        os.environ.get('SHOWER_SETUP') == 'decoded'))
