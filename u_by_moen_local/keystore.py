"""Custody of controller firmware keys.

A controller's three firmware keys are what lets anyone make a package it
will install. Losing them can leave a controller that cannot be updated,
so they are kept apart from the registration:

- `Archive` holds them per serial in the app's private store. Removing a
  shower does not touch it.
- `export` and `restore` move the archive in a file encrypted with a
  passphrase the owner chooses (scrypt, ChaCha20-Poly1305).
- `seal` encrypts one record to a public key whose private half is held
  offline by the project. It defines the record a future opt-in
  safekeeping upload would carry. Nothing here sends anything anywhere.

Keys never appear in logs, status or the page. Fingerprints do.
"""
import base64
import hashlib
import json
import os
import time
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

try:
    from . import updates
except ImportError:
    import updates

FORMAT = 'shower-keys-backup'
SEALED = 'shower-keys-sealed'
MIN_PASSPHRASE = 10
SCRYPT = dict(n=2 ** 15, r=8, p=1)


class KeyError_(Exception):
    """A refusal with a message that is safe to show."""


def fingerprints(keys):
    """Twelve hex characters per key, the same form the service has always printed."""
    return {name: hashlib.sha256(f'shower[{name}]:{keys[name]}'.encode()).hexdigest()[:12]
            for name in updates.KEY_FIELDS}


def _check(serial, keys):
    """A well-formed serial and a consistent key set, or KeyError_."""
    if not isinstance(serial, str) or not serial.isdigit() or not 6 <= len(serial) <= 10 \
            or not isinstance(keys, dict):
        raise KeyError_('The backup holds a malformed record.')
    try:
        held = updates.read_keys({f'shower[{name}]': keys.get(name, '') for name in updates.KEY_FIELDS})
    except updates.UpdateError:
        held = None
    if held is None:
        raise KeyError_('The backup holds keys that do not agree with each other.')
    return held


class Archive:
    """Serial to keys, in one owner-only file."""

    def __init__(self, path):
        self.path = Path(path)
        self.records = {}
        if self.path.is_file():
            self.records = json.loads(self.path.read_text())

    def _save(self):
        self.path.touch(mode=0o600)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        scratch = self.path.with_suffix('.new')
        scratch.touch(mode=0o600)
        scratch.write_text(json.dumps(self.records))
        os.replace(scratch, self.path)

    def get(self, serial):
        record = self.records.get(serial)
        return dict(record['keys']) if record else None

    def put(self, serial, keys, firmware=None):
        """Keep a controller's keys. Returns 'new', 'same' or 'changed'."""
        held = _check(serial, keys)
        known = self.records.get(serial)
        if known and known['keys'] == held:
            return 'same'
        # A controller that presents different keys keeps both. Nothing is thrown away.
        earlier = (known.get('earlier', []) + [known['keys']]) if known else []
        self.records[serial] = dict(keys=held, firmware=firmware, earlier=earlier,
                                    saved=time.strftime('%Y-%m-%d', time.gmtime()))
        self._save()
        return 'changed' if known else 'new'

    def listing(self):
        """What the page may show. No keys."""
        return [dict(serial=serial, fingerprints=fingerprints(record['keys']), saved=record.get('saved'),
                     firmware=record.get('firmware'), earlier=len(record.get('earlier', [])))
                for serial, record in sorted(self.records.items())]


def _b64(data):
    return base64.b64encode(data).decode()


def _stretch(passphrase, salt):
    return Scrypt(salt=salt, length=32, **SCRYPT).derive(passphrase.encode())


def export(archive, passphrase):
    """The whole archive as a passphrase-encrypted JSON document (bytes)."""
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE:
        raise KeyError_(f'Choose a passphrase of at least {MIN_PASSPHRASE} characters.')
    if not archive.records:
        raise KeyError_('There are no keys to back up yet.')
    salt, nonce = os.urandom(16), os.urandom(12)
    index = [dict(serial=entry['serial'], fingerprints=entry['fingerprints']) for entry in archive.listing()]
    head = dict(format=FORMAT, version=1, kdf='scrypt', **SCRYPT, salt=_b64(salt), nonce=_b64(nonce),
                made=time.strftime('%Y-%m-%d', time.gmtime()), controllers=index)
    plain = json.dumps({serial: record['keys'] for serial, record in archive.records.items()}).encode()
    # The readable index is bound to the ciphertext, so it cannot be swapped.
    bound = json.dumps(index, sort_keys=True).encode()
    head['sealed'] = _b64(ChaCha20Poly1305(_stretch(passphrase, salt)).encrypt(nonce, plain, bound))
    return json.dumps(head, indent=1).encode()


def restore(archive, document, passphrase):
    """Merge a backup into the archive. Returns {serial: 'new' | 'same' | 'changed'}."""
    try:
        head = json.loads(document)
        if head.get('format') != FORMAT or head.get('version') != 1 or head.get('kdf') != 'scrypt' \
                or (head.get('n'), head.get('r'), head.get('p')) != (SCRYPT['n'], SCRYPT['r'], SCRYPT['p']):
            raise ValueError
        salt, nonce, sealed = (base64.b64decode(head[name], validate=True) for name in ('salt', 'nonce', 'sealed'))
        bound = json.dumps(head['controllers'], sort_keys=True).encode()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise KeyError_('That file is not a shower key backup.') from None
    try:
        plain = ChaCha20Poly1305(_stretch(str(passphrase), salt)).decrypt(nonce, sealed, bound)
    except InvalidTag:
        raise KeyError_('The passphrase is wrong or the file was changed.') from None
    records = json.loads(plain)
    checked = {serial: _check(serial, keys) for serial, keys in records.items()}  # all or nothing
    return {serial: archive.put(serial, keys) for serial, keys in checked.items()}


def seal(serial, keys, firmware, recipient):
    """One controller's record, readable only with the private half of `recipient` (32 raw bytes).

    X25519 with a fresh key, HKDF-SHA256, ChaCha20-Poly1305. The serial and
    fingerprints stay readable so a record can be found and removed on request.
    """
    held = _check(serial, keys)
    fresh = X25519PrivateKey.generate()
    shared = fresh.exchange(X25519PublicKey.from_public_bytes(recipient))
    public = fresh.public_key().public_bytes_raw()
    key = HKDF(hashes.SHA256(), 32, salt=public + recipient, info=SEALED.encode()).derive(shared)
    head = dict(format=SEALED, version=1, serial=serial, fingerprints=fingerprints(held), firmware=firmware,
                made=time.strftime('%Y-%m-%d', time.gmtime()))
    bound = json.dumps(head, sort_keys=True).encode()
    return dict(head, sender=_b64(public),
                sealed=_b64(ChaCha20Poly1305(key).encrypt(bytes(12), json.dumps(held).encode(), bound)))


def unseal(record, private):
    """The offline half: open a sealed record with the 32-byte private key."""
    head = {name: record[name] for name in ('format', 'version', 'serial', 'fingerprints', 'firmware', 'made')}
    owner = X25519PrivateKey.from_private_bytes(private)
    public = base64.b64decode(record['sender'])
    recipient = owner.public_key().public_bytes_raw()
    key = HKDF(hashes.SHA256(), 32, salt=public + recipient, info=SEALED.encode()).derive(
        owner.exchange(X25519PublicKey.from_public_bytes(public)))
    plain = ChaCha20Poly1305(key).decrypt(bytes(12), base64.b64decode(record['sealed']),
                                          json.dumps(head, sort_keys=True).encode())
    return _check(record['serial'], json.loads(plain))
