"""LAN registration and session service for one shower, simulated by default.

Options `serial`, `api_host` and `cluster` name one bench controller in place of the
simulated one. A real controller sends its firmware keys when it registers. They
are neither stored nor logged. Only a short fingerprint of each is printed so
the owner can compare them with keys captured earlier.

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
import re
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
from urllib.parse import parse_qsl
import uuid

from aiohttp import web

try:
    from . import entities, setup_flow
except ImportError:
    import entities
    import setup_flow

DOMAIN = 'shower-sim.invalid'
SERIAL = '9990001'  # synthetic. Never a bench or production controller.
PORT = 8443
REALTIME_PORT = 8444
PAGE_PORT = 8099
INGRESS_PROXY = '172.30.32.2'  # the only address HA ingress connects from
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


IDLE_SECONDS = 180  # the client is told 120 and pings when idle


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
                 serial=SERIAL, api_host=DOMAIN, cluster=CLUSTER):
        ipaddress.ip_address(peer)
        if not re.fullmatch(r'[0-9]{6,10}', serial) or not re.fullmatch(r'[a-z0-9]{2,12}', cluster) \
                or not re.fullmatch(r'[a-z0-9.-]{4,56}', api_host):
            raise ValueError('serial, cluster or api_host is malformed')
        self.serial, self.api_host, self.cluster = serial, api_host, cluster
        self.simulated = serial == SERIAL
        self.label = ('Simulated shower ' if self.simulated else 'Shower ') + serial
        # Empty means invitations come only from the setup page.
        if invitation_sha256 and (len(invitation_sha256) != 64
                                  or set(invitation_sha256) - set('0123456789abcdef')):
            raise ValueError('invitation_sha256 must be 64 lowercase hex characters')
        self.store, self.peer, self.invitation = Path(store), peer, invitation_sha256 or None
        self.state = {'invitation': None, 'token': None, 'channel': None,
                      'registrations': 0, 'returns': 0, 'auth_checks': 0}
        if self.store.is_file():
            saved = json.loads(self.store.read_text())
            # A new invitation hash in the options starts a new test profile.
            # A registration belongs to one controller. Another serial starts clean.
            if saved.get('serial', SERIAL) == self.serial and (
                    self.invitation is None or saved.get('invitation') == self.invitation):
                self.state.update({k: saved[k] for k in self.state if k in saved})
                self.invitation = self.invitation or self.state['invitation']
        self.rejected = 0
        self.live = dict(connected=False, subscribed=False, sessions=0, reports=0,
                         firmware=None, ping_sent=False, pong=False)
        self._ping = None
        # Read-only HA entities. Without a broker the snapshot is still kept for status.
        self.publisher = publisher or entities.Publisher(serial, lambda *_: None)
        self._authorized = False  # a credential-checked channel request since the last subscribe
        self._writer = None
        self._owner = None        # the session that owns the live state
        self._challenger = False  # one more connection may wait to replace a dead session
        self.flow = setup_flow.SetupFlow(self, serial, 'https://' + api_host, digest)

    def save(self):
        self.store.write_text(json.dumps(dict(self.state, serial=self.serial)))

    def invite(self, invitation_sha256):
        """A one-use invitation issued by the setup page."""
        if self.state['token'] is None:
            self.invitation = invitation_sha256

    def remove(self):
        """Forget the registered shower. It must go through setup again."""
        self.invitation = None
        self.state.update(invitation=None, token=None, channel=None,
                          registrations=0, returns=0, auth_checks=0)
        self.save()
        if self._writer:
            self._writer.close()
        print('Removed', self.label, flush=True)

    def status(self):
        return {'serial': self.serial, 'simulated': self.simulated, 'api_host': self.api_host,
                'realtime_host': f'ws-{self.cluster}.pusher.com', 'registered': self.state['token'] is not None,
                'registrations': self.state['registrations'],
                'returns': self.state['returns'], 'auth_checks': self.state['auth_checks'],
                'rejected': self.rejected, **self.live, 'entities': self.publisher.sent,
                'setup': self.flow.stage}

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
        if request.path == '/carrier/next' and request.method == 'GET':
            return web.json_response({'job': self.flow.next_job()})
        if request.path == '/carrier/result' and request.method == 'POST':
            try:
                reply = await request.json()
                accepted = self.flow.result(int(reply['id']), int(reply['status']), str(reply.get('body', '')))
            except (ValueError, KeyError, TypeError):
                raise web.HTTPBadRequest() from None
            return web.json_response({'accepted': accepted})
        if request.host.split(':')[0] != self.api_host:
            self.refuse('unexpected host name')
        if request.method == 'POST' and request.path == '/v7/showers':
            pairs = parse_qsl(await request.text(), keep_blank_values=True, max_num_fields=32)
            form = dict(pairs)
            invited = self.invitation is not None and secrets.compare_digest(
                digest(form.get('shower[user_token]', '')), self.invitation)
            keys = [(name, value) for name, value in pairs if name.endswith('_key]')]
            # The simulated shower has no signing identity and must not present one.
            unsigned = not self.simulated or all(value in ('', '0' * 64) for _, value in keys)
            if self.state['token'] is not None:
                self.refuse('already registered')
            if not (invited and unsigned and len(pairs) == len(form)
                    and form.get('shower[serial_number]') == self.serial
                    and form.get('shower[current_firmware_version]') == '3.3.0'):
                self.refuse('registration fields')
            ticket = secrets.token_hex(32)
            self.state.update(invitation=self.invitation, token=digest(ticket), registrations=1)
            self.save()
            print('Registered', self.label, flush=True)
            if not self.simulated:
                # Fingerprints only: sha256(name + value), first twelve hex characters.
                for name, value in keys:
                    print('Key fingerprint', name, digest(name + ':' + value)[:12], 'length', len(value), flush=True)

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
                self._authorized = True
                self.save()
                print(self.label, 'authorized a channel with its saved credential', flush=True)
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
        me = object()
        # A controller that lost power leaves its old connection open here. Its next
        # connection waits as a challenger and takes over once its subscription is
        # authorized with the saved credential.
        challenger = False
        try:
            if writer.get_extra_info('peername')[0] != self.peer or (live['connected'] and self._challenger):
                self.rejected += 1
                return
            if live['connected']:
                challenger = self._challenger = True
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
                live.update(connected=True, subscribed=False, ping_sent=False, pong=False)
                live['sessions'] += 1

            if not challenger:
                own()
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
                fin, op, payload = await asyncio.wait_for(ws_read(reader), IDLE_SECONDS)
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
                    if not mine:
                        stale = self._writer
                        own()
                        if stale:
                            stale.close()
                        print('Replaced a realtime session that had gone quiet', flush=True)
                    await send(compact({'event': 'pusher_internal:subscription_succeeded',
                                        'data': '{}', 'channel': channel}))
                    live['subscribed'] = True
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
            if challenger:
                self._challenger = False
            if mine and self._owner is me:
                live.update(connected=False, subscribed=False)
                self._writer = self._owner = None
                self.publisher.update(False)
                print('Realtime session closed', flush=True)
            writer.close()


def page_app(registrar, allowed):
    """The setup page. Reached only through HA ingress, which authenticates the user."""
    html = Path(__file__).with_name('setup.html').read_text(encoding='utf-8')
    if not registrar.simulated:
        html = html.replace('Simulated shower only. Nothing on this page reaches a real controller or valve.',
                            f'Bench controller {registrar.serial}. This service can only send it a ping.')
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

    async def state(request):
        return web.json_response(flow.view())

    async def start(request):
        try:
            form = await request.json()
            flow.start(*(str(form[key]) for key in ('pin', 'ssid', 'password', 'name')))
        except setup_flow.phone.SetupError as error:
            return web.json_response({'stage': 'failed', 'message': str(error)})
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        print('Setup started from the page', flush=True)
        return web.json_response(flow.view())

    async def app_link(request):
        try:
            link = flow.app_link()
        except setup_flow.phone.SetupError as error:
            return web.json_response({'stage': 'failed', 'message': str(error)})
        print('Issued a setup link for the phone app', flush=True)
        return web.json_response(dict(flow.view(), link=link))

    async def remove(request):
        registrar.remove()
        flow.reset()
        return web.json_response(flow.view())

    app = web.Application(client_max_size=2048, middlewares=[only_ingress])
    app.router.add_get('/', index)
    app.router.add_get('/state', state)
    app.router.add_post('/start', start)
    app.router.add_post('/remove', remove)
    app.router.add_post('/app-link', app_link)
    return app


async def serve(options, store, host='0.0.0.0', port=PORT, realtime_port=REALTIME_PORT,
                page_host='0.0.0.0', page_from=(INGRESS_PROXY,)):
    try:  # test certificate and the cipher the stock client negotiates
        from .run import tls
    except ImportError:
        from run import tls
    publisher = None
    if options.get('publish_entities'):
        settings = await entities.broker()
        if settings:
            publisher = entities.connect(options.get('serial') or SERIAL, settings)
        else:
            print('No MQTT service from Supervisor. Entities are not published.', flush=True)
    registrar = Registrar(store, options['peer'], options.get('invitation_sha256') or '', publisher,
                          serial=options.get('serial') or SERIAL, api_host=options.get('api_host') or DOMAIN,
                          cluster=options.get('cluster') or CLUSTER)
    app = web.Application(client_max_size=4096)
    app.router.add_route('*', '/{path:.*}', registrar.handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    with TemporaryDirectory() as tmp:
        context = tls(Path(tmp))
    await web.TCPSite(runner, host, port, ssl_context=context).start()
    realtime = await asyncio.start_server(registrar.realtime, host, realtime_port, ssl=context)
    pages = web.AppRunner(page_app(registrar, page_from), access_log=None)
    await pages.setup()
    await web.TCPSite(pages, page_host, PAGE_PORT).start()
    print(f'Service for {registrar.label}: host {registrar.api_host}, registration on port {port}, '
          f'realtime on port {realtime_port}. Peer {registrar.peer}. '
          f'Registered: {registrar.status()["registered"]}.', flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        realtime.close()
        if publisher:
            publisher.close()
        await pages.cleanup()
        await runner.cleanup()
