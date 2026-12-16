"""Phone side of stock 3.3.0 Wi-Fi setup, as read from the firmware.

The controller shows four characters. Its HTTP handlers accept requests
carrying `Auth-Hash`, return an RSA public key from `/v1/prov/session`
and decrypt three sealed fields posted to `/v2/prov/registration`.
See knowledge/local-server.md#stock-phone-setup-exchange-2026-12-16.

Nothing here logs or stores a PIN, key, token or request body.
"""
import base64
from hashlib import sha256, sha512
import json

ALPHABET = '23456789ABCDEFGHJKLMNPQRSTUVWXYZ'
SESSION = '/v1/prov/session'
REGISTRATION = '/v2/prov/registration'
# Longest value each stock buffer keeps, excluding its terminator.
LIMITS = {'ssid': 32, 'password': 64, 'user_token': 64, 'shower_name': 30, 'api_server': 64}


class SetupError(Exception):
    pass


def pad_pin(pin, length=None):
    """The controller's secret: the shown characters followed by ASCII zeros to sixteen.

    Stock 3.3.0 shows four characters and 1.0.6 shows six.
    """
    pin = pin.strip().upper()
    if len(pin) not in ((length,) if length else (4, 6)) or any(c not in ALPHABET for c in pin):
        raise SetupError('Enter the PIN exactly as the controller shows it')
    return pin.ljust(16, '0')


def auth_hash(pin, serial, length=4):
    """Header value for every setup request. `serial` is the mDNS `sn` field."""
    secret = pad_pin(pin, length)
    return sha256(f'{secret}:{serial}:{secret}'.encode()).hexdigest()


def seal(public_pem, value):
    """One encrypted field. RSA PKCS#1 v1.5 over `value:hex(sha512(value))`."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_public_key(public_pem)
    plain = value.encode() + b':' + sha512(value.encode()).hexdigest().encode()
    if len(plain) > key.key_size // 8 - 11:
        raise SetupError('Value too long for the session key')
    return base64.b64encode(key.encrypt(plain, padding.PKCS1v15())).decode()


def registration(public_pem, *, ssid, password, user_token, shower_name, api_server=None):
    fields = dict(ssid=ssid, password=password, user_token=user_token,
                  shower_name=shower_name, api_server=api_server)
    for name, value in fields.items():
        if value is None and name == 'api_server':
            continue
        if not value or len(value.encode()) > LIMITS[name] or ':' in value and name == 'ssid':
            # The firmware splits each decrypted field at its first colon.
            raise SetupError('Unsupported ' + name)
    if ':' in password or ':' in user_token:
        raise SetupError('Sealed fields cannot contain a colon')
    doc = {name: seal(public_pem, fields[name]) for name in ('ssid', 'password', 'user_token')}
    doc['shower_name'] = shower_name
    if api_server is not None:
        doc['api_server'] = api_server
    return json.dumps(doc).encode()


def legacy_registration(*, ssid, password, user_token, shower_name, api_server=None):
    """Setup body for stock 1.0.6, which reads plain JSON strings."""
    doc = dict(user_token=user_token, shower_name=shower_name, ssid=ssid, password=password)
    if api_server is not None:
        doc['api_server'] = api_server
    for name, value in doc.items():
        if not value or len(value.encode()) > min(LIMITS[name], 63 if name == 'api_server' else 64):
            raise SetupError('Unsupported ' + name)
    return json.dumps(doc, separators=(',', ':')).encode()


def legacy_crypt(pin, timestamp, body):
    """1.0.6 body under AES-128-CTR when a Timestamp header is sent. Its own inverse.

    Key: the padded PIN. Counter block: the first sixteen hex characters of
    SHA-256 of the header value, as ASCII. Read from the code, never run on hardware.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    iv = sha256(timestamp.encode()).hexdigest()[:16].encode()
    worker = Cipher(algorithms.AES(pad_pin(pin, 6).encode()), modes.CTR(iv)).encryptor()
    return worker.update(body) + worker.finalize()


def request(method, path, digest=None, body=None, host='192.168.10.1'):
    lines = [f'{method} {path} HTTP/1.1', 'Host: ' + host]
    if digest:
        lines.append('Auth-Hash: ' + digest)
    if body is not None:
        lines += ['Content-Type: application/json', f'Content-Length: {len(body)}']
    lines.append('Connection: close')
    return '\r\n'.join(lines).encode() + b'\r\n\r\n' + (body or b'')


def parse(response):
    head, _, body = response.partition(b'\r\n\r\n')
    status = head.split(b' ', 2)[1:2]
    if not head.startswith(b'HTTP/1.1 ') or not status or not status[0].isdigit():
        raise SetupError('Malformed controller response')
    if b'transfer-encoding: chunked' in head.lower():
        data, rest = b'', body
        while rest:
            size, _, rest = rest.partition(b'\r\n')
            size = int(size or b'0', 16)
            if not size:
                break
            data, rest = data + rest[:size], rest[size + 2:]
        body = data
    return int(status[0]), body


def session_key(response):
    status, body = parse(response)
    if status != 200:
        raise SetupError(f'Session refused with HTTP {status}')
    try:
        pem = base64.b64decode(json.loads(body)['session_key'], validate=True)
    except (ValueError, KeyError, TypeError):
        raise SetupError('Malformed session response') from None
    if not pem.startswith(b'-----BEGIN PUBLIC KEY-----'):
        raise SetupError('Malformed session key')
    return pem


class Screen:
    """Text the guest sent to its display for the most recent frame."""

    def __init__(self, m):
        self.shown = []
        self._frame = []
        cp = m.eve.cp
        original = cp.do

        def do(name, a, data):
            before = len(cp.dl)
            if name == 'SWAP':
                self.shown, self._frame = self._frame, []
            elif name == 'DLSTART':
                self._frame = []
            result = original(name, a, data)
            self._frame.extend(op[1:6] for op in cp.dl[before:]
                               if isinstance(op, tuple) and op[0] == 'text')
            return result
        cp.do = do

    def pin(self):
        """The four separately drawn PIN characters, left to right."""
        row = sorted((x, text) for x, y, font, opts, text in self.shown
                     if len(text) == 1 and text in ALPHABET)
        if len(row) != 4:
            raise SetupError('No setup PIN on the display')
        return ''.join(text for _, text in row)


class Phone:
    """Drives the stock handlers through an in-memory GuestHTTP transport."""

    def __init__(self, m, http, serial):
        self.m, self.http, self.serial = m, http, serial
        self.digest = None

    def exchange(self, wire, seconds=15):
        return self.http.exchange(self.m, wire, seconds)

    def session(self, pin):
        self.digest = auth_hash(pin, self.serial)
        return session_key(self.exchange(request('GET', SESSION, self.digest)))

    def provision(self, public_pem, **fields):
        body = registration(public_pem, **fields)
        # Three 2048-bit private key operations run on the emulated CPU.
        status, _ = parse(self.exchange(request('POST', REGISTRATION, self.digest, body), 40))
        return status
