"""HA-side phone setup. The phone is only a browser on Home Assistant.

The owner types the controller's PIN and the Wi-Fi details into the app
page. This module computes the `Auth-Hash`, seals the fields with the
controller's session key and issues the invitation. A carrier near the
controller relays two prepared HTTP requests and returns the replies.
The carrier never sees the PIN, the Wi-Fi password or the invitation in
plain text. Nothing here is logged or written to disk.
"""
import base64
import json
import secrets
import time
from urllib.parse import urlencode

from emulator import phone

EXPIRY = 300  # seconds the carrier has for each step
APP_EXPIRY = 900  # seconds an app link stays usable


class SetupFlow:
    def __init__(self, registrar, serial, api_server, digest):
        self.registrar, self.serial, self.api_server, self.digest = registrar, serial, api_server, digest
        self.reset()

    def reset(self, stage='idle', message=''):
        self.stage, self.message = stage, message
        self.job = None       # the request waiting for, or held by, the carrier
        self.fields = None    # Wi-Fi details and invitation, memory only, until sealed
        self.auth = None
        self.deadline = 0
        self.counter = getattr(self, 'counter', 0)

    def fail(self, message):
        self.reset('failed', message)

    def _issue(self, method, path, body=None):
        self.counter += 1
        headers = {'Auth-Hash': self.auth}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        self.job = {'id': self.counter, 'method': method, 'path': path, 'headers': headers}
        if body is not None:
            self.job['body'] = body
        self.deadline = time.monotonic() + EXPIRY

    def start(self, pin, ssid, password, name):
        if self.registrar.status()['registered']:
            raise phone.SetupError('A shower is already set up. Remove it first.')
        if self.stage in ('session', 'send'):
            raise phone.SetupError('Setup is already running.')
        self.auth = phone.auth_hash(pin.strip(), self.serial)  # validates the PIN's shape
        invitation = secrets.token_hex(32)
        # Fail on unusable values before anything reaches the controller.
        fields = dict(ssid=ssid, password=password, user_token=invitation,
                      shower_name=name.strip() or 'Shower', api_server=self.api_server)
        for key in ('ssid', 'password', 'shower_name'):
            if not fields[key] or len(fields[key].encode()) > phone.LIMITS[key] \
                    or (':' in fields[key] and key != 'shower_name'):
                raise phone.SetupError({'ssid': 'Unsupported Wi-Fi name',
                                        'password': 'Unsupported Wi-Fi password',
                                        'shower_name': 'Unsupported shower name'}[key])
        self.registrar.invite(self.digest(invitation))
        self.fields = fields
        self.stage, self.message = 'session', ''
        self._issue('GET', phone.SESSION)

    def app_link(self):
        """A one-use link for the phone app, which talks to the controller itself.

        The link carries the invitation and this service's address. The PIN and
        the Wi-Fi details are typed into the app and never pass through here.
        """
        if self.registrar.status()['registered']:
            raise phone.SetupError('A shower is already set up. Remove it first.')
        if self.stage in ('session', 'send'):
            raise phone.SetupError('Setup is already running.')
        invitation = secrets.token_hex(32)
        self.registrar.invite(self.digest(invitation))
        self.reset('sent')
        self.deadline = time.monotonic() + APP_EXPIRY
        return 'showersetup://setup?' + urlencode({'v': 1, 'server': self.api_server, 'invite': invitation})

    def next_job(self):
        """The pending request for the carrier, or None."""
        self._expire()
        return self.job if self.stage in ('session', 'send') else None

    def result(self, job_id, status, body):
        self._expire()
        if self.stage not in ('session', 'send') or not self.job or job_id != self.job['id']:
            return False
        if self.stage == 'session':
            if status != 200:
                self.fail('The controller did not accept the PIN. Check the four characters and try again.')
                return True
            try:
                pem = base64.b64decode(json.loads(body)['session_key'], validate=True)
                sealed = phone.registration(pem, **self.fields).decode()
            except (ValueError, KeyError, TypeError, phone.SetupError):
                self.fail('The controller sent an unexpected reply.')
                return True
            self.fields = None  # plain values are no longer needed
            self.stage = 'send'
            self._issue('POST', phone.REGISTRATION, sealed)
        else:
            self.job = None
            if status != 200:
                self.fail('The controller refused the setup details and left setup mode. '
                          'Start setup mode on the controller again.')
            else:
                self.stage, self.deadline = 'sent', time.monotonic() + EXPIRY
        return True

    def _expire(self):
        if self.stage in ('session', 'send', 'sent') and time.monotonic() > self.deadline:
            if self.stage == 'sent':
                self.fail('The shower did not register. Check the Wi-Fi name and password.')
            else:
                self.fail('No carrier picked up the request in time.')

    def view(self):
        """What the page shows. No secrets."""
        status = self.registrar.status()
        if status['registered']:
            stage = 'connected' if status['subscribed'] else 'registered'
            if self.stage == 'sent':
                self.reset()
            return {'stage': stage, 'message': '', 'firmware': status['firmware'],
                    'entities': status['entities']}
        self._expire()
        return {'stage': self.stage, 'message': self.message}
