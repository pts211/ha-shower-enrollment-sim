"""Local Control for U by Moen: the converter service.

Unofficial. Not affiliated with or endorsed by Moen.

A stock controller only talks to a Moen-style service. This one runs on the
owner's Home Assistant and plays that part for as long as it takes to move a
shower to local control:

1. The phone app sets the controller up with this service's address and a
   one-use invitation issued by the setup page.
2. The controller registers here. Its firmware keys arrive with the
   registration and go into the key archive (`keystore.py`), per serial.
3. It opens its realtime channel here, on a second port, and reports state.
4. When the owner confirms on the page, the service sends the stock `upgrade`
   command for an image on the allowed list in `updates.py`.

One shower passes through at a time. The archive keeps keys for every shower
that has. The service sends `ping` and, under the limits above, `upgrade`.
It has no water, settings or reboot command and no relay to Moen. Credentials
are stored as hashes. Keys and credentials are never logged.
"""
import asyncio
import base64
import hashlib
from hashlib import sha256
import ipaddress
import json
import re
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qsl
import uuid

from aiohttp import web

try:
    from . import entities, keystore, setup_flow, updates
except ImportError:
    import entities
    import keystore
    import setup_flow
    import updates

DOMAIN = 'shower-sim.invalid'  # the PC test harness's name for this service
SERIAL = '9990001'  # the PC test harness's synthetic serial. Never a real controller.
PORT = 8443
REALTIME_PORT = 8444
PAGE_PORT = 8099
INGRESS_PROXY = '172.30.32.2'  # the only address HA ingress connects from
# The stock client derives its realtime host from this cluster name.
# The default names no real Pusher cluster, so a home without a matching
# local DNS entry reaches nothing.
CLUSTER = 'local'
REALTIME_HOST = f'ws-{CLUSTER}.pusher.com'
# A home network has nothing that answers for that name. The stock client accepts a cluster of
# up to 20 characters and reads a host and a port from it, ended by a slash, so the service can
# name a public wildcard DNS entry for its own address instead: ws-c0a8010a.nip.io:844 for
# 192.168.1.10. Twenty characters leave a three-digit port, hence the extra listener.
HOME_DNS = 'nip.io'
HOME_REALTIME_PORT = 844
CLUSTER_LIMIT = 20
APP_KEY = '51a0000000000000051a'  # synthetic, only shapes the WebSocket path
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


# Where a household's own devices live. Nothing else may connect when no peer is set.
HOME_NETWORKS = [ipaddress.ip_network(block) for block in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16', '127.0.0.0/8',
    'fc00::/7', 'fe80::/10', '::1/128')]


def home_names(address, port=PORT, realtime_port=HOME_REALTIME_PORT, dns=HOME_DNS):
    """The api_host and cluster for a home network, from this service's own IPv4 address."""
    ip = ipaddress.ip_address(address)
    if ip.version != 4 or not any(ip in block for block in HOME_NETWORKS):
        raise ValueError('home_address must be a private IPv4 address')
    cluster = f'{ip.packed.hex()}.{dns}:{realtime_port}/'
    if len(cluster) > CLUSTER_LIMIT or not re.fullmatch(r'[a-z0-9.-]+', dns):
        raise ValueError(f'the realtime name {cluster!r} is longer than the stock firmware accepts '
                         f'({CLUSTER_LIMIT} characters): use a shorter DNS name or port')
    return f'{ip}:{port}', cluster


def realtime_of(cluster):
    """The host and port a stock controller connects to for this cluster value."""
    host, _, rest = f'ws-{cluster}.pusher.com:443'.partition('/')
    host, _, port = host.partition(':')
    return host, int(port) if port else (80 if rest else 443)


def digest(text):
    return sha256(text.encode()).hexdigest()


def tls(root, name):
    """A throwaway certificate and the cipher the stock client negotiates. It checks neither."""
    from datetime import datetime, timezone
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(65537, 2048)
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    cert = (x509.CertificateBuilder().issuer_name(subject).subject_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime(2010, 1, 1, tzinfo=timezone.utc))
            .not_valid_after(datetime(2040, 1, 1, tzinfo=timezone.utc))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = serialization.Encoding.PEM
    path = Path(root) / 'listener.pem'
    path.write_bytes(cert.public_bytes(pem) + key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.set_ciphers('AES128-SHA256')
    ctx.load_cert_chain(path)
    path.unlink()
    return ctx


def compact(obj):
    """No spaces, as the stock JSON reader expects from the realtime service."""
    return json.dumps(obj, separators=(',', ':'))


def ws_frame(text):
    payload = text.encode()
    n = len(payload)
    if n < 126:
        return bytes([0x81, n]) + payload
    return bytes([0x81, 126]) + n.to_bytes(2, 'big') + payload


IDLE_SECONDS = 180  # the client is told 120 and pings when idle
# A connection is nobody's until its subscription is authorized. Until then it may not stay
# long, and only a few may wait at once, so a controller that is not this service's shower
# cannot hold the place of the one that is.
PENDING_SECONDS = 30
# The outlet icons in the controller's own order, as its vendor's app offers them.
ICONS = ('Rain head', 'Shower head', 'Angled shower head', 'Hand shower', 'Body spray, left',
         'Body spray, right', 'Tub spout')
PENDING_LIMIT = 4
AUTHORIZED_SECONDS = 60
REPORT_WAIT = 8      # seconds a requested report may take before the shower is asked to reconnect


async def ws_read(reader, limit=16384):
    b0, b1 = await reader.readexactly(2)
    n = b1 & 0x7f
    if n == 126:
        n = int.from_bytes(await reader.readexactly(2), 'big')
    elif n == 127:
        n = int.from_bytes(await reader.readexactly(8), 'big')
    if n > limit:
        raise ConnectionError('frame too large')
    mask = await reader.readexactly(4) if b1 & 0x80 else None
    payload = await reader.readexactly(n)
    if mask:
        payload = bytes(c ^ mask[i & 3] for i, c in enumerate(payload))
    return bool(b0 & 0x80), b0 & 0x0f, payload


class Registrar:
    def __init__(self, store, peer, invitation_sha256, publisher=None, *,
                 serial=None, api_host=DOMAIN, cluster=CLUSTER, config=None, allow_updates=False,
                 publishers=None, allow_unpaired=False):
        """`peer` limits clients to one address. Empty allows any private address.

        `serial` pins the one serial that may register. Without it the first
        invited controller's serial is adopted until the shower is removed.
        """
        if peer:
            ipaddress.ip_address(peer)
        if (serial is not None and not re.fullmatch(r'[0-9]{6,10}', serial)) \
                or not re.fullmatch(r'[a-z0-9]{2,12}|[a-z0-9.-]{4,18}:[0-9]{2,4}/', cluster) \
                or len(cluster) > CLUSTER_LIMIT or not re.fullmatch(r'[a-z0-9.-]{4,56}(:[0-9]{2,5})?', api_host):
            raise ValueError('serial, cluster or api_host is malformed')
        self.pinned, self.api_host, self.cluster = serial, api_host, cluster
        # Empty means invitations come only from the setup page.
        if invitation_sha256 and (len(invitation_sha256) != 64
                                  or set(invitation_sha256) - set('0123456789abcdef')):
            raise ValueError('invitation_sha256 must be 64 lowercase hex characters')
        self.store, self.peer, self.invitation = Path(store), peer or None, invitation_sha256 or None
        self.state = {'invitation': None, 'token': None, 'channel': None, 'serial': serial,
                      'registrations': 0, 'returns': 0, 'auth_checks': 0}
        self.allow_updates = bool(allow_updates)
        self.allow_unpaired = bool(allow_unpaired)   # test harness only: the emulator has no HomeKit to pair
        # Firmware keys live apart from the registration and outlast it.
        self.archive = keystore.Archive(Path(store).with_name('keys.json'))
        if self.store.is_file():
            saved = json.loads(self.store.read_text())
            # A new invitation hash in the options starts a new test profile.
            # A registration belongs to one controller. Another pinned serial starts clean.
            if (serial is None or saved.get('serial') == serial) and (
                    self.invitation is None or saved.get('invitation') == self.invitation):
                self.state.update({k: saved[k] for k in self.state if k in saved})
                self.invitation = self.invitation or self.state['invitation']
            if saved.get('keys') and saved.get('serial'):  # 0.8.0 kept them with the registration
                self.archive.put(saved['serial'], saved['keys'])
                if saved.get('serial') == self.state['serial']:
                    self.save()  # rewrite without them
        # Read-only HA entities. Without a broker the snapshot is still kept for status.
        self._publishers = publishers or (lambda number: entities.Publisher(number, lambda *_: None))
        self._fixed_publisher = publisher is not None
        self.publisher = publisher or (self._publishers(self.serial) if self.serial
                                       else entities.Publisher('none', lambda *_: None))
        self.updater = updates.Updater(config, self.serial)
        self.rejected = 0
        self.live = dict(connected=False, subscribed=False, sessions=0, reports=0,
                         firmware=None, ping_sent=False, pong=False)
        self._ping = None
        self._authorized = {}     # socket id -> expiry, from credential-checked channel requests
        self._pending = 0         # connections not yet subscribed
        self.named_authorizations = 0  # channel requests that named their connection, since start
        self._writer = None
        self._owner = None        # the session that owns the live state
        self._refresh = None      # a task that makes the shower reconnect if a requested report does not come
        self._send = None         # sends one event to the live session
        self._channel = None
        self.flow = setup_flow.SetupFlow(self, self.serial, 'https://' + api_host, digest)

    @property
    def serial(self):
        return self.state['serial']

    @property
    def label(self):
        return f'Shower {self.serial}' if self.serial else 'No shower'

    def adopt(self, serial):
        """Bind the service to the controller that is registering."""
        self.state['serial'] = serial
        self.updater.serial = serial
        if not self._fixed_publisher and self.publisher.serial != serial:
            if getattr(self.publisher, 'close', None):
                self.publisher.close()
            self.publisher = self._publishers(serial)

    def allowed(self, remote):
        """The configured peer, or any private address when none is configured."""
        if self.peer:
            return remote == self.peer
        try:
            address = ipaddress.ip_address(remote)
        except ValueError:
            return False
        return any(address in network for network in HOME_NETWORKS)

    def save(self):
        # Credential hashes only. Owner-only where the platform allows.
        self.store.touch(mode=0o600)
        try:
            self.store.chmod(0o600)
        except OSError:
            pass
        self.store.write_text(json.dumps(self.state))

    def invite(self, invitation_sha256):
        """A one-use invitation issued by the setup page."""
        if self.state['token'] is None:
            self.invitation = invitation_sha256

    def remove(self):
        """Forget the registered shower. It must go through setup again. Its keys are kept."""
        print('Removed', self.label, flush=True)
        self.invitation = None
        self.state.update(invitation=None, token=None, channel=None, serial=self.pinned,
                          registrations=0, returns=0, auth_checks=0)
        self.updater.reset()
        self.updater.serial = self.pinned
        self.save()
        if self._writer:
            self._writer.close()

    def status(self):
        return {'serial': self.serial, 'api_host': self.api_host,
                'realtime_host': realtime_of(self.cluster)[0], 'realtime_port': realtime_of(self.cluster)[1],
                'api_port': int(self.api_host.partition(':')[2] or 443), 'registered': self.state['token'] is not None,
                'registrations': self.state['registrations'],
                'returns': self.state['returns'], 'auth_checks': self.state['auth_checks'],
                'rejected': self.rejected, 'named_authorizations': self.named_authorizations, **self.live, 'entities': self.publisher.sent,
                'setup': self.flow.stage, 'keys_held': self.archive.get(self.serial) is not None,
                'allow_updates': self.allow_updates, 'update': self.updater.view()}

    async def start_update(self, image_id):
        """Send the stock `upgrade` command for one allowed image. Raises UpdateError."""
        live, shown = self.live, self.publisher.sent or {}
        if not self.allow_updates:
            raise updates.UpdateError('Firmware delivery is turned off in the app options.')
        if self.state['token'] is None or not (live['subscribed'] and live['pong']) or self._send is None:
            raise updates.UpdateError('The shower is not connected.')
        if shown.get('mode') != 'off' or any(shown.get(f'outlet_{i}') != 'OFF' for i in range(1, 5)):
            raise updates.UpdateError('The shower must be off with every outlet closed.')
        if (updates.IMAGES.get(image_id) or {}).get('local') and not self.allow_unpaired \
                and not (shown.get('homekit_enabled') and shown.get('homekit_paired')):
            raise updates.UpdateError('This firmware runs without this service, and afterwards the shower can only '
                                      'be reached through its HomeKit pairing. Turn HomeKit on, pair the shower '
                                      'with Home Assistant, press Check again, and then send it.')
        version = self.updater.prepare(image_id, self.archive.get(self.serial), live['firmware'], live['sessions'])
        rpc = {'jsonrpc': '2.0', 'method': 'upgrade', 'id': secrets.randbelow(9000) + 1000,
               'params': {'type': 'cfw', 'version': version, 'url': 'https://' + self.api_host}}
        try:
            await self._send(compact({'event': 'client-command', 'channel': self._channel, 'data': compact(rpc)}))
        except (ConnectionError, RuntimeError):
            self.updater.reset('failed', 'The command could not be sent.')
            raise updates.UpdateError('The shower is not connected.') from None
        print(self.label, 'was sent an upgrade command for', self.updater.image['label'], flush=True)

    async def _command(self, method):
        rpc = {'jsonrpc': '2.0', 'method': method, 'id': secrets.randbelow(9000) + 1000}
        await self._send(compact({'event': 'client-command', 'channel': self._channel, 'data': compact(rpc)}))

    async def homekit(self, enable):
        """Ask for fresh reports, and with `enable` first turn the HomeKit setting on. Raises UpdateError.

        One way only. Turning the setting off can erase pairings, so this service never does.
        """
        live, shown = self.live, self.publisher.sent or {}
        if self.state['token'] is None or not (live['subscribed'] and live['pong']) or self._send is None:
            raise updates.UpdateError('The shower is not connected.')
        if self.updater.busy():
            raise updates.UpdateError('An update is in progress.')
        try:
            if enable:
                if live['firmware'] != '3.3.0':
                    raise updates.UpdateError('Only for a shower on firmware 3.3.0.')
                if shown.get('mode') != 'off' or any(shown.get(f'outlet_{i}') != 'OFF' for i in range(1, 5)):
                    raise updates.UpdateError('The shower must be off with every outlet closed.')
                if shown.get('homekit_capable') is False:
                    raise updates.UpdateError('This controller reports that it has no HomeKit.')
                await self._send(compact({'event': 'client-state-desired', 'channel': self._channel,
                                          'data': compact({'type': 'settings', 'data': {'homekit_enable': True}})}))
                print(self.label, 'was sent the setting that turns HomeKit on', flush=True)
            await self._command('do_settings_report')
            await self._command('do_shower_report')
        except (ConnectionError, RuntimeError):
            raise updates.UpdateError('The shower is not connected.') from None
        if not enable:
            # On controller A (2026-12-18) these requests brought no report, and the pairing was
            # learned only when it reconnected. So if none comes, make it reconnect: a stock
            # controller is back within seconds and reports everything when it subscribes.
            if self._refresh and not self._refresh.done():
                self._refresh.cancel()
            self._refresh = asyncio.ensure_future(self._reconnect_unless_reported(live['reports'], self._owner))

    async def configure(self, form):
        """Send presets and outlet icons to a stock controller, as its vendor's app would.

        `form`: {"presets": [{"position", "title", "target_temperature", "outlets": [positions]}],
                 "outlet_icon": [{"position", "icon"}]}. Either part may be left out.
        A preset is sent whole: the controller starts each one from its power-button settings, so
        what is not being changed is taken from the preset the controller last reported.
        Raises UpdateError."""
        live, shown = self.live, self.publisher.sent or {}
        if self.state['token'] is None or not (live['subscribed'] and live['pong']) or self._send is None:
            raise updates.UpdateError('The shower is not connected.')
        if self.updater.busy():
            raise updates.UpdateError('An update is in progress.')
        if live['firmware'] != '3.3.0':
            raise updates.UpdateError('Only for a shower on firmware 3.3.0.')
        if shown.get('mode') != 'off' or any(shown.get(f'outlet_{i}') != 'OFF' for i in range(1, 5)):
            raise updates.UpdateError('The shower must be off with every outlet closed.')
        if not isinstance(form, dict):
            raise updates.UpdateError('Nothing to send.')
        icons, presets = form.get('outlet_icon') or [], form.get('presets') or []
        if not isinstance(icons, list) or not isinstance(presets, list) or not (icons or presets):
            raise updates.UpdateError('Nothing to send.')
        seen = set()
        for row in icons:
            if (not isinstance(row, dict) or set(row) != {'position', 'icon'} or row['position'] not in range(1, 5)
                    or row['position'] in seen or type(row['icon']) is not int or not 0 <= row['icon'] < len(ICONS)):
                raise updates.UpdateError('Choose an icon for outlets 1 to 4.')
            seen.add(row['position'])
        maximum = shown.get('max_temperature') or 120
        records, seen = [], set()
        for wanted in presets:
            known = {preset['position']: preset for preset in shown.get('presets') or []}
            if not isinstance(wanted, dict) or wanted.get('position') not in (1, 2) or wanted['position'] in seen:
                raise updates.UpdateError('Presets are numbered 1 and 2.')
            seen.add(wanted['position'])
            if wanted['position'] not in known:
                raise updates.UpdateError('The shower has not reported its presets yet. Press Check again, then send.')
            title, target, on = wanted.get('title'), wanted.get('target_temperature'), wanted.get('outlets')
            if (not isinstance(title, str) or not title.strip() or not title.isprintable()
                    or len(title.encode()) > 30 or any(c in title for c in '"\\')):
                raise updates.UpdateError('A preset name is 1 to 30 characters, without double quotes or backslashes.')
            if type(target) is not int or not 60 <= target <= maximum:
                raise updates.UpdateError(f'A preset temperature is from 60 to {maximum} degrees Fahrenheit.')
            if (not isinstance(on, list) or not on or len(set(on)) != len(on)
                    or any(position not in range(1, 5) for position in on)):
                raise updates.UpdateError('Choose at least one outlet for each preset.')
            record = dict(known[wanted['position']], title=title.strip(), greeting=title.strip(),
                          target_temperature=target,
                          outlets=[{'position': i, 'active': i in on} for i in range(1, 5)])
            records.append(record)
        try:
            if icons:
                await self._send(compact({'event': 'client-state-desired', 'channel': self._channel,
                                          'data': compact({'type': 'settings', 'data': {'outlet_icon': icons}})}))
            for record in records:
                await self._send(compact({'event': 'client-state-desired', 'channel': self._channel,
                                          'data': compact({'type': 'preset', 'data': [record]})}))
            print(self.label, 'was sent', len(records), 'preset(s) and', len(icons), 'outlet icon(s)', flush=True)
            await self._command('do_settings_report')
            await self._command('do_shower_report')
        except (ConnectionError, RuntimeError):
            raise updates.UpdateError('The shower is not connected.') from None

    async def _reconnect_unless_reported(self, reports, owner):
        await asyncio.sleep(REPORT_WAIT)
        if self._owner is owner and self._writer and self.live['reports'] == reports and not self.updater.busy():
            print(self.label, 'sent no report when asked. Closing its session so that it reconnects', flush=True)
            self._writer.close()

    def refuse(self, why):
        self.rejected += 1
        print('Refused:', why, flush=True)
        raise web.HTTPForbidden()

    def known(self, request):
        token = self.state['token']
        return token is not None and secrets.compare_digest(
            digest(request.headers.get('Shower-Token', '')), token)

    async def handle(self, request):
        if not self.allowed(request.remote):
            self.refuse('unexpected source address')
        if request.method == 'GET' and request.path == '/status':
            return web.json_response(self.status())
        if request.host.split(':')[0] != self.api_host.split(':')[0]:
            self.refuse('unexpected host name')
        if request.method == 'POST' and request.path == '/v7/showers':
            pairs = parse_qsl(await request.text(), keep_blank_values=True, max_num_fields=32)
            form = dict(pairs)
            invited = self.invitation is not None and secrets.compare_digest(
                digest(form.get('shower[user_token]', '')), self.invitation)
            keys = [(name, value) for name, value in pairs if name.endswith('_key]')]
            if self.state['token'] is not None:
                self.refuse('already registered')
            try:
                held = updates.read_keys(form)
            except updates.UpdateError:
                self.refuse('registration fields')
            number = form.get('shower[serial_number]', '')
            if not (invited and len(pairs) == len(form)
                    and (number == self.pinned if self.pinned else re.fullmatch(r'[0-9]{6,10}', number))
                    and form.get('shower[current_firmware_version]') == '3.3.0'):
                self.refuse('registration fields')
            self.adopt(number)
            ticket = secrets.token_hex(32)
            self.state.update(invitation=self.invitation, token=digest(ticket), registrations=1)
            self.save()
            kept = self.archive.put(self.serial, held, form.get('shower[current_firmware_version]')) if held else None
            print('Registered', self.label, {None: 'without firmware keys', 'new': 'and archived its firmware keys',
                                             'same': 'with the firmware keys already archived',
                                             'changed': 'with DIFFERENT firmware keys. Both sets are kept'}[kept],
                  flush=True)
            if held:
                for name, mark in keystore.fingerprints(held).items():
                    print('Key fingerprint', name, mark, flush=True)

            return web.json_response({'shower_token': ticket}, status=201, dumps=compact)
        if request.path in ('/v3/credentials', '/v3/pusher-auth', '/v2/capabilities'):
            if not self.known(request):
                self.refuse('unknown shower credential')
            if request.path == '/v3/credentials':
                # The stock client keeps this name across reboots, so keep its hash.
                channel = str(uuid.uuid4())
                self.state['returns'] += 1
                self.state['channel'] = digest(channel)
                self.save()
                print(self.label, 'fetched realtime credentials', flush=True)
                return web.json_response({'app_key': APP_KEY, 'cluster': self.cluster,
                                          'channel': channel}, dumps=compact)
            if request.path == '/v3/pusher-auth':
                self.state['auth_checks'] += 1
                # The stock client names the connection it is authorizing. Only that connection may
                # then subscribe. A request that names none authorizes the next subscription.
                # Stock 3.3.0 sends JSON: {"channel_name": ..., "socket_id": ...}.
                try:
                    form = json.loads(await request.text())
                except (ValueError, TypeError, AttributeError):
                    form = {}
                self.authorize(form.get('socket_id') if isinstance(form, dict) else None)
                self.save()
                print(self.label, 'authorized a channel with its saved credential', flush=True)
                return web.json_response({'auth': APP_KEY + ':' + secrets.token_hex(32)}, dumps=compact)
            return web.Response(status=200, text='', content_type='text/html')
        if request.method == 'GET' and request.path.startswith('/v3/firmware_versions/'):
            # The controller names its credential in the query. Never log the query.
            token = self.state['token']
            if token is None or not secrets.compare_digest(digest(request.query.get('shower_token', '')), token):
                self.refuse('unknown shower credential')
            package = self.updater.fetch(request.path)
            if package is None:
                print(self.label, 'asked for a firmware package that is not on offer', flush=True)
                raise web.HTTPNotFound()
            print(self.label, 'fetched its firmware package,', len(package), 'bytes', flush=True)
            return web.Response(body=package, content_type='application/octet-stream')
        if request.method == 'GET' and request.path == '/v2/ping':
            return web.json_response({'timestamp': int(time.time())}, dumps=compact)
        raise web.HTTPNotFound()  # includes diagnostics uploads, which are not kept

    # ---- realtime channel
    def authorize(self, socket_id=None):
        now = time.monotonic()
        self._authorized = {key: expiry for key, expiry in self._authorized.items() if expiry > now}
        named = isinstance(socket_id, str) and 0 < len(socket_id) <= 40
        self.named_authorizations += named
        if len(self._authorized) < 16:
            self._authorized[socket_id if named else None] = now + AUTHORIZED_SECONDS

    def _take(self, socket_id):
        """Use up the authorization for this connection, or the one that named no connection."""
        now = time.monotonic()
        for key in (socket_id, None):
            if self._authorized.pop(key, 0) > now:
                return True
        return False

    async def realtime(self, reader, writer):
        """One Pusher-style session. The upgrade reply must end with the accept header."""
        live = self.live
        mine = False
        me = object()
        # A connection owns nothing until its subscription is authorized with the saved credential.
        # That covers a controller that lost power and left its old connection open here, and a
        # controller that is not this service's shower at all: neither can displace or block.
        pending = False
        try:
            if not self.allowed(writer.get_extra_info('peername')[0]) or self._pending >= PENDING_LIMIT:
                self.rejected += 1
                return
            self._pending += 1
            pending = True
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 15)
            lines = head.decode('latin1').split('\r\n')
            headers = {k.strip().lower(): v.strip()
                       for k, v in (line.split(':', 1) for line in lines[1:] if ':' in line)}
            key = headers.get('sec-websocket-key')
            if not key or 'websocket' not in headers.get('upgrade', '').lower() or self.state['channel'] is None:
                writer.write(b'HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n')
                await writer.drain()
                return
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            date = time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime())
            writer.write((f'HTTP/1.1 101 Switching Protocols\r\nDate: {date}\r\nConnection: upgrade\r\n'
                          f'Upgrade: websocket\r\nSec-WebSocket-Accept: {accept}\r\n\r\n').encode())
            def own():
                nonlocal mine
                mine, self._owner, self._writer = True, me, writer
                self._send, self._channel = send, None
                live.update(connected=True, subscribed=False, ping_sent=False, pong=False)
                live['sessions'] += 1

            lock = asyncio.Lock()

            async def send(text):
                async with lock:
                    writer.write(ws_frame(text))
                    await writer.drain()

            socket_id = f'{secrets.randbelow(900000) + 100000}.{secrets.randbelow(9000000) + 1000000}'
            await send(compact({'event': 'pusher:connection_established',
                                'data': compact({'socket_id': socket_id, 'activity_timeout': 120})}))
            buffer = b''
            subscribed = None
            while True:
                # The stock client pings when idle. Silence means the connection is dead.
                fin, op, payload = await asyncio.wait_for(
                    ws_read(reader), IDLE_SECONDS if subscribed else PENDING_SECONDS)
                if op == 8:
                    break
                if op == 9:
                    async with lock:
                        writer.write(bytes([0x8a, len(payload)]) + payload)
                        await writer.drain()
                    continue
                if op not in (0, 1):
                    continue
                buffer += payload
                if len(buffer) > 16384:
                    break
                if not fin:
                    continue
                try:
                    event = json.loads(buffer.decode('utf-8', 'replace'))
                except ValueError:
                    event = {}
                buffer = b''
                name = event.get('event')
                if name == 'pusher:ping':
                    await send('{"event":"pusher:pong","data":"{}"}')
                elif name == 'pusher:subscribe':
                    channel = (event.get('data') or {}).get('channel')
                    # The stock client may prefix the issued name, as Pusher private channels do.
                    # The channel is checked first, so that a connection naming another channel
                    # cannot use up an authorization that was not made for it.
                    if subscribed is not None or not isinstance(channel, str) or len(channel) > 64 \
                            or not secrets.compare_digest(
                            digest(channel.removeprefix('private-')), self.state['channel']) \
                            or not self._take(socket_id):
                        self.rejected += 1
                        print('Refused: channel not authorized', flush=True)
                        break
                    subscribed = channel
                    stale = self._writer
                    own()
                    self._pending -= 1
                    pending = False
                    if stale:
                        stale.close()
                        print('Replaced a realtime session that had gone quiet', flush=True)
                    await send(compact({'event': 'pusher_internal:subscription_succeeded',
                                        'data': '{}', 'channel': channel}))
                    live['subscribed'] = True
                    self._channel = channel
                    self.publisher.update(True)
                    print(self.label, 'subscribed to its channel', flush=True)
                elif subscribed is not None and isinstance(name, str) and name.startswith('client-'):
                    data = event.get('data')
                    if isinstance(data, str):
                        try:
                            data = json.loads(data)
                        except ValueError:
                            data = None
                    if not isinstance(data, dict):
                        continue
                    if name == 'client-state-reported':
                        if str(data.get('serial_number')) != self.serial:
                            self.rejected += 1
                            break
                        live['reports'] += 1
                        version = data.get('current_firmware_version')
                        live['firmware'] = version if isinstance(version, str) and len(version) < 16 else None
                        self.publisher.update(True, data)
                        self.updater.reported(live['firmware'], live['sessions'])
                    if name == 'client-debug' and isinstance(data.get('data'), dict):
                        before = self.updater.stage
                        self.updater.narrated(data['data'].get('message'))
                        if self.updater.stage != before:
                            print(self.label, 'reported its install as', self.updater.stage, flush=True)
                    if name == 'client-command-resp' and self._ping is not None \
                            and data.get('id') == self._ping and 'error' not in data:
                        live['pong'] = True
                        print(self.label, 'answered ping', flush=True)
                    # The stock client binds its command handler after its first event.
                    if not live['ping_sent']:
                        self._ping = secrets.randbelow(9000) + 1000
                        rpc = {'jsonrpc': '2.0', 'method': 'ping', 'id': self._ping}
                        await send(compact({'event': 'client-command', 'channel': subscribed,
                                            'data': compact(rpc)}))
                        live['ping_sent'] = True
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError,
                asyncio.TimeoutError, ValueError):
            pass
        finally:
            if pending:
                self._pending -= 1
            if mine and self._owner is me:
                live.update(connected=False, subscribed=False)
                self._writer = self._owner = self._send = self._channel = None
                self.publisher.update(False)
                before = self.updater.stage
                self.updater.closed()
                if self.updater.stage != before:
                    print(self.label, 'closed its session after the download: install', self.updater.stage, flush=True)
                print('Realtime session closed', flush=True)
            writer.close()


def page_app(registrar, allowed):
    """The setup page. Reached only through HA ingress, which authenticates the user."""
    html = Path(__file__).with_name('setup.html').read_text(encoding='utf-8')
    flow = registrar.flow

    @web.middleware
    async def only_ingress(request, handler):
        if request.remote not in allowed:
            raise web.HTTPForbidden()
        response = await handler(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    async def index(request):
        return web.Response(text=html, content_type='text/html')

    def view():
        sent = registrar.publisher.sent or {}
        shown = dict(flow.view(), update=registrar.updater.view(), images=[], keys=registrar.archive.listing(),
                     serial=registrar.serial, delivery=registrar.allow_updates,
                     homekit={name: sent.get('homekit_' + name) for name in ('capable', 'enabled', 'paired')},
                     settings={'icons': list(ICONS), 'outlet_icon': sent.get('outlet_icon'),
                               'presets': sent.get('presets'), 'max_temperature': sent.get('max_temperature') or 120})
        if registrar.allow_updates and shown['stage'] in ('registered', 'connected'):
            shown['images'] = registrar.updater.available()
        return shown

    async def state(request):
        return web.json_response(view())

    async def update(request):
        """Owner confirmation: the image id and this shower's serial, typed on the page."""
        try:
            form = await request.json()
            image, typed = str(form['image']), str(form['serial'])
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        try:
            if typed.strip() != registrar.serial:
                raise updates.UpdateError('The serial number typed does not match this shower.')
            await registrar.start_update(image)
        except updates.UpdateError as error:
            return web.json_response(dict(view(), update={'stage': 'refused', 'message': str(error), 'image': None}))
        return web.json_response(view())

    async def homekit(request):
        """Turn the HomeKit setting on, or only ask the shower for fresh reports."""
        try:
            enable = bool((await request.json()).get('enable'))
        except (ValueError, AttributeError):
            raise web.HTTPBadRequest() from None
        try:
            await registrar.homekit(enable)
        except updates.UpdateError as error:
            return web.json_response(dict(view(), homekit_message=str(error)))
        return web.json_response(view())

    async def configure(request):
        """Presets and outlet icons, typed on the page."""
        try:
            form = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        try:
            await registrar.configure(form)
        except updates.UpdateError as error:
            return web.json_response(dict(view(), settings_message=str(error)))
        return web.json_response(dict(view(), settings_message='Sent. The values below are what the shower reports.'))

    async def app_link(request):
        try:
            link = flow.app_link()
        except setup_flow.phone.SetupError as error:
            return web.json_response({'stage': 'failed', 'message': str(error)})
        print('Issued a setup link for the phone app', flush=True)
        return web.json_response(dict(view(), link=link))

    async def remove(request):
        registrar.remove()
        flow.reset()
        return web.json_response(view())

    async def keys_export(request):
        """The key archive, encrypted with the passphrase typed on the page."""
        try:
            document = keystore.export(registrar.archive, (await request.json())['passphrase'])
        except keystore.KeyError_ as error:
            return web.json_response({'message': str(error)}, status=400)
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        print('Key backup downloaded from the page', flush=True)
        return web.Response(body=document, content_type='application/json')

    async def keys_import(request):
        try:
            form = await request.json()
            merged = keystore.restore(registrar.archive, str(form['backup']), str(form['passphrase']))
        except keystore.KeyError_ as error:
            return web.json_response({'message': str(error)}, status=400)
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        print('Key backup restored from the page:',
              ', '.join(f'{serial} {result}' for serial, result in sorted(merged.items())), flush=True)
        return web.json_response({'restored': merged, 'view': view()})

    app = web.Application(client_max_size=262144, middlewares=[only_ingress])
    app.router.add_get('/', index)
    app.router.add_get('/state', state)
    app.router.add_post('/remove', remove)
    app.router.add_post('/app-link', app_link)
    app.router.add_post('/update', update)
    app.router.add_post('/homekit', homekit)
    app.router.add_post('/configure', configure)
    app.router.add_post('/keys/export', keys_export)
    app.router.add_post('/keys/import', keys_import)
    return app


async def serve(options, store, host='0.0.0.0', port=PORT, realtime_port=REALTIME_PORT,
                page_host='0.0.0.0', page_from=(INGRESS_PROXY,), config='/config'):
    api_host, cluster, home = options.get('api_host') or '', options.get('cluster') or CLUSTER, None
    if options.get('home_address'):
        # An ordinary home network: no DNS entries and no port forwarding. The shower is given
        # this service's address and ports outright.
        try:
            api_host, cluster = home_names(options['home_address'], port, dns=options.get('home_dns') or HOME_DNS)
        except ValueError as error:
            raise SystemExit(f'Option home_address: {error}') from None
        home = realtime_of(cluster)
    if not api_host:
        raise SystemExit('Set the option home_address to this Home Assistant\'s address on the home network, '
                         'or api_host to the name showers use to reach this service.')
    publishers = None
    if options.get('publish_entities'):
        settings = await entities.broker()
        if settings:
            publishers = lambda serial: entities.connect(serial, settings)  # noqa: E731
        else:
            print('No MQTT service from Supervisor. Entities are not published.', flush=True)
    registrar = Registrar(store, options.get('peer') or '', options.get('invitation_sha256') or '',
                          serial=options.get('serial') or None, api_host=api_host,
                          cluster=cluster, config=config,
                          allow_updates=options.get('allow_updates'), publishers=publishers,
                          allow_unpaired=options.get('allow_unpaired'))
    app = web.Application(client_max_size=4096)
    app.router.add_route('*', '/{path:.*}', registrar.handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    with TemporaryDirectory() as tmp:
        context = tls(tmp, api_host.split(':')[0])
    await web.TCPSite(runner, host, port, ssl_context=context).start()
    realtime = await asyncio.start_server(registrar.realtime, host, realtime_port, ssl=context)
    short = await asyncio.start_server(registrar.realtime, host, home[1], ssl=context) if home else None
    pages = web.AppRunner(page_app(registrar, page_from), access_log=None)
    await pages.setup()
    await web.TCPSite(pages, page_host, PAGE_PORT).start()
    print(f'Converter service: showers reach it as {registrar.api_host} and {registrar.status()["realtime_host"]}, '
          f'ports {port} and {home[1] if home else realtime_port}. '
          f'{"Only " + registrar.peer + " may connect" if registrar.peer else "Any private address may connect"}. '
          f'{registrar.label}{" is registered" if registrar.status()["registered"] else ""}. '
          f'Keys held for {len(registrar.archive.records)} controller(s). '
          f'Firmware delivery {"on" if registrar.allow_updates else "off"}.', flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        realtime.close()
        if short:
            short.close()
        if getattr(registrar.publisher, 'close', None):
            registrar.publisher.close()
        await pages.cleanup()
        await runner.cleanup()
