"""LAN registration service for one simulated shower. No command channel or firmware.

Runs when the app option `mode` is `service`. Only the configured peer
address may connect, only the synthetic serial may register, and only
with the invitation whose SHA-256 the owner entered in the app options.
The issued credential is stored as a hash. Nothing secret is logged.
"""
import asyncio
from hashlib import sha256
import ipaddress
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from urllib.parse import parse_qsl

from aiohttp import web

DOMAIN = 'shower-sim.invalid'
SERIAL = '9990001'  # synthetic. Never a bench or production controller.
PORT = 8443


def digest(text):
    return sha256(text.encode()).hexdigest()


class Registrar:
    def __init__(self, store, peer, invitation_sha256):
        ipaddress.ip_address(peer)
        if len(invitation_sha256) != 64 or set(invitation_sha256) - set('0123456789abcdef'):
            raise ValueError('invitation_sha256 must be 64 lowercase hex characters')
        self.store, self.peer, self.invitation = Path(store), peer, invitation_sha256
        self.state = {'invitation': None, 'token': None, 'registrations': 0, 'returns': 0}
        if self.store.is_file():
            saved = json.loads(self.store.read_text())
            # A new invitation hash in the options starts a new test profile.
            if saved.get('invitation') == self.invitation:
                self.state.update({k: saved[k] for k in self.state if k in saved})
        self.rejected = 0

    def save(self):
        self.store.write_text(json.dumps(self.state))

    def status(self):
        return {'serial': SERIAL, 'registered': self.state['token'] is not None,
                'registrations': self.state['registrations'],
                'returns': self.state['returns'], 'rejected': self.rejected}

    def refuse(self, why):
        self.rejected += 1
        print('Refused:', why, flush=True)
        raise web.HTTPForbidden()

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
            return web.json_response({'shower_token': ticket}, status=201)
        if request.path == '/v3/credentials':
            token = self.state['token']
            if token is None or not secrets.compare_digest(
                    digest(request.headers.get('Shower-Token', '')), token):
                self.refuse('unknown shower credential')
            self.state['returns'] += 1
            self.save()
            print('Simulated shower returned with its saved credential', flush=True)
            # Registration only. There is no realtime command service here.
            raise web.HTTPServiceUnavailable()
        raise web.HTTPNotFound()


async def serve(options, store, host='0.0.0.0', port=PORT, ready=None):
    try:  # test certificate and the cipher the stock client negotiates
        from .run import tls
    except ImportError:
        from run import tls
    registrar = Registrar(store, options['peer'], options['invitation_sha256'])
    app = web.Application(client_max_size=2048)
    app.router.add_route('*', '/{path:.*}', registrar.handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    with TemporaryDirectory() as tmp:
        await web.TCPSite(runner, host, port, ssl_context=tls(Path(tmp))).start()
    print(f'Registration service for simulated shower {SERIAL} on port {port}. '
          f'Peer {registrar.peer}. Registered: {registrar.status()["registered"]}.', flush=True)
    try:
        if ready:
            ready.set()
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
