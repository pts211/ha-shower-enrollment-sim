"""Controller firmware delivery for the one registered shower.

A stock controller installs only a package signed with its own key and
encrypted with its own public key. It sends those keys when it registers.
This module packs an owner-supplied image for that controller and hands
it out once.

Limits built in:
- Only images whose SHA-256 is in `IMAGES` are ever packed. Nothing is downloaded.
  The stock image comes from the app's configuration folder, where the owner puts it.
  This project's own firmware is not an image file: it is made at the moment of
  delivery by applying a patch that ships with the app to that stock image, and is
  sent only if the result has the SHA-256 the list names.
- One package at a time, served once, to a request that carries the
  shower's own credential. It expires if it is not fetched.
- Controller firmware only. There is no valve, Wi-Fi or resource image here.
Keys and packages never appear in logs or status.
"""
import hashlib
import secrets
import struct
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:
    from . import patching
except ImportError:
    import patching

KEY_FIELDS = ('signing_key', 'verification_key', 'encrypt_decrypt_key')
EXPIRY = 600       # seconds an offered package waits for its download
SETTLE = 900       # seconds allowed from download to the controller's return
# Local firmware does not come back here. If the controller closes its session after the
# download and stays away this long, it restarted on what it was sent: a stock controller that
# rejected a package stays connected and asks again within seconds.
AWAY = 240

# Plaintext controller images this service may deliver, by SHA-256.
#   reports     the version the image reports once it runs
#   request_as  the version named in the command. The controller ignores a
#               target equal to its running version, so a repacked stock image
#               is requested under the next number.
#   runs_on     running versions the image may be sent to
#   local       the image starts in local mode: it does not come back to this service, and the
#               only way to reach it afterwards is its HomeKit pairing. It is sent only to a
#               controller that reports HomeKit on and paired.
IMAGES = {
    'c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235': dict(
        file='cfw-3.3.0.decrypted.bin', label='Stock 3.3.0, repacked for this controller',
        reports='3.3.0', request_as='3.3.1', runs_on=('3.3.0',)),
    # Made from the stock image above and a patch. There is no image file for it.
    '03cfb43a545c69f0b58c20928a390d805fa5d1b8161acce032990827a78b3970': dict(
        patch='cfw-3.5.6.ulpatch', base='c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235',
        label='Local firmware 3.5.6', reports='3.5.6', request_as='3.5.6', runs_on=('3.3.0',), local=True),
}
# Patches ship with the app. Run from the project's own repository they are beside their builds.
def patch_dirs(here):
    """Where patches are looked for: beside the app, and in the project's repository when run from it.

    In the container the app is /app, which has no repository above it."""
    here = Path(here)
    above = here.parents[2] if len(here.parents) > 2 else None
    return (here / 'patches', *(sorted(above.glob('images/cfw-*')) if above else ()))


PATCH_DIRS = patch_dirs(Path(__file__).resolve().parent)


class UpdateError(Exception):
    """A refusal with a message that is safe to show."""


def read_keys(fields):
    """The three registration key fields as a consistent set, or None when absent.

    Raises UpdateError when they are present but malformed or do not agree.
    """
    values = [fields.get(f'shower[{name}]', '') for name in KEY_FIELDS]
    if all(value in ('', '0' * 64) for value in values):
        return None
    try:
        raw = [bytes.fromhex(value) for value in values]
        if any(len(value) != 32 for value in raw):
            raise ValueError
        public = Ed25519PrivateKey.from_private_bytes(raw[0]).public_key().public_bytes_raw()
    except ValueError:
        raise UpdateError('malformed firmware keys') from None
    if public != raw[1] or public != raw[2]:
        raise UpdateError('firmware keys do not agree')
    return dict(zip(KEY_FIELDS, (value.lower() for value in values)))


def pack(image, keys, nonce=None):
    """The stock container: header, nonce, ChaCha20(signature + image)."""
    signer = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(keys['signing_key']))
    public = signer.public_key().public_bytes_raw()
    if public.hex() != keys['verification_key']:
        raise UpdateError('firmware keys do not agree')
    nonce = nonce or secrets.token_bytes(8)
    signature = signer.sign(hashlib.sha512(image).digest())
    stream = Cipher(algorithms.ChaCha20(public, struct.pack('<Q', 0) + nonce), mode=None).encryptor()
    return struct.pack('<III', 2, 12, len(image)) + nonce + stream.update(signature + image)


class Updater:
    """One delivery at a time: offered, downloaded, succeeded, installed or failed."""

    def __init__(self, config, serial, clock=time.monotonic, patches=PATCH_DIRS):
        self.config = Path(config) if config else None
        self.patches = [Path(folder) for folder in patches]
        self.serial, self.clock = serial, clock
        self.reset()

    def reset(self, stage='idle', message=''):
        self.stage, self.message = stage, message
        self.image = None      # the IMAGES entry being delivered
        self.package = None
        self.path = None
        self.deadline = 0
        self.session = None    # the session count when the command went out

    def _file(self, digest):
        """An allowed image file from the configuration folder, or None when absent or not the one listed."""
        image = IMAGES.get(digest)
        if image is None or 'file' not in image or self.config is None:
            return None
        path = self.config / image['file']
        if not path.is_file():
            return None
        data = path.read_bytes()
        return data if hashlib.sha256(data).hexdigest() == digest else None

    def _patch(self, image):
        for folder in self.patches:
            path = folder / image['patch']
            if path.is_file():
                return path.read_bytes()
        return None

    def plain(self, digest):
        """The plain image for one allowed entry, from its file or made from the stock image and a patch."""
        image = IMAGES.get(digest)
        if image is None or self.config is None:
            raise UpdateError('That image is not on the allowed list.')
        if 'patch' not in image:
            data = self._file(digest)
            if data is None:
                raise UpdateError('The image file is not in the configuration folder, or is not the expected one.')
            return data
        stock, patch = self._file(image['base']), self._patch(image)
        if stock is None:
            raise UpdateError(f"The stock image {IMAGES[image['base']]['file']} is not in the configuration "
                              'folder, or is not the expected one.')
        if patch is None:
            raise UpdateError('The firmware patch is missing from this app.')
        try:
            made = patching.apply(stock, patch)
        except patching.PatchError as error:
            raise UpdateError(str(error)) from None
        if hashlib.sha256(made).hexdigest() != digest:
            raise UpdateError('The patched firmware is not the one on the allowed list. Nothing was sent.')
        return made

    def available(self):
        """Allowed images that can be delivered now: the file is present, or the stock image and the patch are."""
        found = []
        if self.config is None:
            return found
        for digest, image in IMAGES.items():
            ready = self._file(image['base']) is not None and self._patch(image) is not None \
                if 'patch' in image else self._file(digest) is not None
            if ready:
                found.append(dict(id=digest, label=image['label'], reports=image['reports'],
                                  runs_on=list(image['runs_on']), local=bool(image.get('local'))))
        return found

    def busy(self):
        self._expire()
        return self.stage in ('offered', 'downloaded', 'succeeded', 'restarting')

    def prepare(self, image_id, keys, running, session):
        """Pack an allowed image for this controller. Returns the version to request."""
        if self.busy():
            raise UpdateError('An update is already in progress.')
        image = IMAGES.get(image_id)
        if image is None or self.config is None:
            raise UpdateError('That image is not on the allowed list.')
        if running not in image['runs_on']:
            raise UpdateError(f"That image is only for firmware {', '.join(image['runs_on'])}.")
        if keys is None:
            raise UpdateError("This shower's firmware keys are not in the key archive. Restore them from a "
                              'key backup, or remove the shower and set it up again.')
        plain = self.plain(image_id)
        self.reset('offered')
        self.image, self.session = image, session
        self.package = pack(plain, keys)
        self.path = f"/v3/firmware_versions/cfw/{image['request_as']}/{self.serial}.bin"
        self.deadline = self.clock() + EXPIRY
        return image['request_as']

    def fetch(self, path):
        """The package for this request path, once. None otherwise."""
        self._expire()
        if self.stage == 'downloaded' and path == self.path and self.image.get('local'):
            # The stock client asks again ten seconds after an install that failed. For local firmware
            # that is the only word of a failure there may be: see `closed`.
            self.reset('failed', 'The controller asked for the package a second time: its install failed. '
                                 'Nothing was installed.')
            return None
        if self.stage != 'offered' or path != self.path:
            return None
        package, self.package = self.package, None
        self.stage, self.deadline = 'downloaded', self.clock() + SETTLE
        return package

    def narrated(self, message):
        """The controller's own account of the install, from its debug event."""
        if self.stage != 'downloaded' or not isinstance(message, str):
            return
        if message.startswith('Upgrade succeeded'):
            if self.image.get('local'):
                # It will not be back: the controller's own success message is the last word here.
                self.reset('installed', f"The controller accepted firmware {self.image['reports']} and is "
                           'restarting in local mode. It does not return to this page. Look for it in '
                           'Home Assistant through its HomeKit pairing.')
            else:
                self.stage = 'succeeded'
        elif message.startswith('Upgrade failed'):
            self.reset('failed', 'The controller rejected the package. Nothing was installed.')

    def reported(self, version, session):
        """A state report. A return on a new session with the expected version ends the delivery."""
        if self.stage == 'succeeded' and session != self.session and version == self.image['reports']:
            self.reset('installed', f'The controller restarted on firmware {version}.')
        elif self.stage == 'restarting' and session != self.session:
            # It is back, so it is not on local firmware.
            self.reset('failed', f'The controller came back on firmware {version}. The new firmware did not start.')

    def closed(self):
        """The controller's session ended. After a download of local firmware that is the restart.

        Controller A installed 3.5.3 on 2026-12-18 and its success message never arrived here, so
        the message cannot be the only evidence."""
        if self.stage in ('downloaded', 'succeeded') and self.image and self.image.get('local'):
            self.stage, self.deadline = 'restarting', self.clock() + AWAY

    def _expire(self):
        if self.stage == 'restarting' and self.clock() > self.deadline:
            self.reset('installed', f"The controller restarted after the download and has not come back, which is "
                       f"what firmware {self.image['reports']} does: it runs in local mode. Confirm the version "
                       'in Home Assistant, through its HomeKit pairing.')
        if self.stage in ('offered', 'downloaded', 'succeeded') and self.clock() > self.deadline:
            self.reset('failed', {'offered': 'The controller did not fetch the package.',
                                  'downloaded': 'The controller fetched the package and did not report a result.',
                                  'succeeded': 'The controller reported success and did not come back.'}[self.stage])

    def view(self):
        self._expire()
        return {'stage': self.stage, 'message': self.message,
                'image': self.image['label'] if self.image else None}
