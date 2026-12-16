"""LAN registration and session service for one simulated shower.

Runs when the app option `mode` is `service`. Only the configured peer
address may connect, only the synthetic serial may register, and only
with the invitation whose SHA-256 the owner entered in the app options.
After registration the shower gets a private realtime channel on a
second port. The only command this service ever sends is `ping`.
There is no water, settings, reboot or firmware command and no relay
to Moen. Credentials are stored as hashes. Nothing secret is logged.
"""
import asyncio
import base64
import hashlib
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qsl
import uuid

from aiohttp import web

try:
    from . import entities
except ImportError:
    import entities

DOMAIN = 'shower-sim.invalid'
SERIAL = '9990001'  # synthetic. Never a bench or production controller.
PORT = 8443
REALTIME_PORT = 8444
# The stock client derives its realtime host from this cluster name.
CLUSTER = 'us2'
REALTIME_HOST = f'ws-{CLUSTER}.pusher.com'
APP_KEY = '51a0000000000000051a'  # synthetic, only shapes the WebSocket path
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def digest(text):
    return sha256(text.encode()).hexdigest()


def compact(obj):
    """No spaces, as the stock JSON reader expects from the realtime service."""
    return json.dumps(obj, separators=(',', ':'))


def ws_frame(text):
    payload = text.encode()
    n = len(payload)
    if n < 126:
        return bytes([0x81, n]) + payload
    return bytes([0x81, 126]) + n.to_bytes(2, 'big') + payload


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
    def __init__(self, store, peer, invitation_sha256, publisher=None):
        ipaddress.ip_address(peer)
        if len(invitation_sha256) != 64 or set(invitation_sha256) - set('0123456789abcdef'):
            raise ValueError('invitation_sha256 must be 64 lowercase hex characters')
        self.store, self.peer, self.invitation = Path(store), peer, invitation_sha256
        self.state = {'invitation': None, 'token': None, 'channel': None,
                      'registrations': 0, 'returns': 0, 'auth_checks': 0}
        if self.store.is_file():
            saved = json.loads(self.store.read_text())
            # A new invitation hash in the options starts a new test profile.
            if saved.get('invitation') == self.invitation:
                self.state.update({k: saved[k] for k in self.state if k in saved})
        self.rejected = 0
        self.live = dict(connected=False, subscribed=False, sessions=0, reports=0,
                         firmware=None, ping_sent=False, pong=False)
        self._ping = None
        # Read-only HA entities. Without a broker the snapshot is still kept for status.
        self.publisher = publisher or entities.Publisher(SERIAL, lambda *_: None)
        self._authorized = False  # a credential-checked channel request since the last subscribe

    def save(self):
        self.store.write_text(json.dumps(self.state))

    def status(self):
        return {'serial': SERIAL, 'registered': self.state['token'] is not None,
                'registrations': self.state['registrations'],
                'returns': self.state['returns'], 'auth_checks': self.state['auth_checks'],
                'rejected': self.rejected, **self.live, 'entities': self.publisher.sent}

    def refuse(self, why):
        self.rejected += 1
        print('Refused:', why, flush=True)
        raise web.HTTPForbidden()

    def known(self, request):
        token = self.state['token']
        return token is not None and secrets.compare_digest(
            digest(request.headers.get('Shower-Token', '')), token)

    async def handle(self, request):
        if request.remote != self.peer:
            self.refuse('unexpected source address')
        if request.method == 'GET' and request.path == '/sim/status':
            return web.json_response(self.status())
        if request.host.split(':')[0] != DOMAIN:
            self.refuse('unexpected host name')
        if request.method == 'POST' and request.path == '/v7/showers':
            pairs = parse_qsl(await request.text(), keep_blank_values=True, max_num_fields=32)
            form = dict(pairs)
            invited = secrets.compare_digest(digest(form.get('shower[user_token]', '')), self.invitation)
            unsigned = all(value in ('', '0' * 64) for name, value in pairs if name.endswith('_key]'))
            if self.state['token'] is not None:
                self.refuse('already registered')
            if not (invited and unsigned and len(pairs) == len(form)
                    and form.get('shower[serial_number]') == SERIAL
                    and form.get('shower[current_firmware_version]') == '3.3.0'):
                self.refuse('registration fields')
            ticket = secrets.token_hex(32)
            self.state.update(invitation=self.invitation, token=digest(ticket), registrations=1)
            self.save()
            print('Registered the simulated shower', SERIAL, flush=True)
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
                print('Simulated shower fetched realtime credentials', flush=True)
                return web.json_response({'app_key': APP_KEY, 'cluster': CLUSTER,
                                          'channel': channel}, dumps=compact)
            if request.path == '/v3/pusher-auth':
                self.state['auth_checks'] += 1
                self._authorized = True
                self.save()
                print('Simulated shower authorized a channel with its saved credential', flush=True)
                return web.json_response({'auth': APP_KEY + ':' + secrets.token_hex(32)}, dumps=compact)
            return web.Response(status=200, text='', content_type='text/html')
        if request.method == 'GET' and request.path == '/v2/ping':
            return web.json_response({'timestamp': int(time.time())}, dumps=compact)
        raise web.HTTPNotFound()  # includes diagnostics uploads, which are not kept

    # ---- realtime channel
    async def realtime(self, reader, writer):
        """One Pusher-style session. The upgrade reply must end with the accept header."""
        live = self.live
        mine = False
        try:
            if writer.get_extra_info('peername')[0] != self.peer or live['connected']:
                self.rejected += 1
                return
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
            mine = True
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
                fin, op, payload = await ws_read(reader)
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
                    authorized, self._authorized = self._authorized, False
                    if not authorized or not isinstance(channel, str) or len(channel) > 64 \
                            or not secrets.compare_digest(
                            digest(channel.removeprefix('private-')), self.state['channel']):
                        self.rejected += 1
                        print('Refused: channel not authorized', flush=True)
                        break
                    subscribed = channel
                    await send(compact({'event': 'pusher_internal:subscription_succeeded',
                                        'data': '{}', 'channel': channel}))
                    live['subscribed'] = True
                    self.publisher.update(True)
                    print('Simulated shower subscribed to its channel', flush=True)
                elif live['subscribed'] and isinstance(name, str) and name.startswith('client-'):
                    data = event.get('data')
                    if isinstance(data, str):
                        try:
                            data = json.loads(data)
                        except ValueError:
                            data = None
                    if not isinstance(data, dict):
                        continue
                    if name == 'client-state-reported':
                        if str(data.get('serial_number')) != SERIAL:
                            self.rejected += 1
                            break
                        live['reports'] += 1
                        version = data.get('current_firmware_version')
                        live['firmware'] = version if isinstance(version, str) and len(version) < 16 else None
                        self.publisher.update(True, data)
                    if name == 'client-command-resp' and self._ping is not None \
                            and data.get('id') == self._ping and 'error' not in data:
                        live['pong'] = True
                        print('Simulated shower answered ping', flush=True)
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
            if mine:
                live.update(connected=False, subscribed=False)
                self.publisher.update(False)
                print('Realtime session closed', flush=True)
            writer.close()


async def serve(options, store, host='0.0.0.0', port=PORT, realtime_port=REALTIME_PORT):
    try:  # test certificate and the cipher the stock client negotiates
        from .run import tls
    except ImportError:
        from run import tls
    publisher = None
    if options.get('publish_entities'):
        settings = await entities.broker()
        if settings:
            publisher = entities.connect(SERIAL, settings)
        else:
            print('No MQTT service from Supervisor. Entities are not published.', flush=True)
    registrar = Registrar(store, options['peer'], options['invitation_sha256'], publisher)
    app = web.Application(client_max_size=2048)
    app.router.add_route('*', '/{path:.*}', registrar.handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    with TemporaryDirectory() as tmp:
        context = tls(Path(tmp))
    await web.TCPSite(runner, host, port, ssl_context=context).start()
    realtime = await asyncio.start_server(registrar.realtime, host, realtime_port, ssl=context)
    print(f'Service for simulated shower {SERIAL}: registration on port {port}, '
          f'realtime on port {realtime_port}. Peer {registrar.peer}. '
          f'Registered: {registrar.status()["registered"]}.', flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        realtime.close()
        if publisher:
            publisher.close()
        await runner.cleanup()
