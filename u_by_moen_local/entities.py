"""Read-only Home Assistant entities for the simulated shower, over MQTT discovery.

Only validated scalar fields leave a report. There is no command topic:
nothing published here can be written back to the shower.
"""
import json
import os
import re
import time

PORTS = range(1, 5)
PREFIX = 'u_by_moen_local'


PRESET_FLAGS = ('timer_enabled', 'timer_ends_shower', 'timer_sounds_alert',
                'ready_pauses_water', 'ready_pushes_notification', 'ready_sounds_alert')


def _preset(record):
    """One reported preset with exactly the fields the controller takes back, or None."""
    if not isinstance(record, dict) or record.get('position') not in (1, 2):
        return None
    try:
        rows = record['outlets']
        kept = {'position': record['position'], 'title': str(record['title'])[:30],
                'greeting': str(record['greeting'])[:30], 'target_temperature': int(record['target_temperature']),
                'timer_length': int(record['timer_length']),
                'outlets': [{'position': i, 'active': bool(next(r['active'] for r in rows if r['position'] == i))}
                            for i in PORTS]}
        kept.update({flag: bool(record[flag]) for flag in PRESET_FLAGS})
    except (KeyError, TypeError, ValueError, StopIteration):
        return None
    return kept


def project(report, previous):
    """Keep known, well-formed fields of one `client-state-reported` event."""
    state = dict(previous)
    version = report.get('current_firmware_version')
    if isinstance(version, str) and re.fullmatch(r'\d+\.\d+\.\d+', version):
        state['firmware'] = version
    body = report.get('data')
    # HomeKit: the setting is in the settings report, capability and pairing in the shower report.
    if report.get('type') == 'settings' and isinstance(body, dict) and type(body.get('homekit_enable')) is bool:
        state['homekit_enabled'] = body['homekit_enable']
    for name in ('homekit_capable', 'homekit_paired'):
        if type(report.get(name)) is bool:
            state[name] = report[name]
    # What the converter's Shower settings card shows and builds on: the outlet icons and the
    # temperature limit from the settings report, the two presets from the shower report.
    if report.get('type') == 'settings' and isinstance(body, dict):
        icons = body.get('outlet_icon')
        if isinstance(icons, list) and all(isinstance(row, dict) and row.get('position') in PORTS
                                           and type(row.get('icon')) is int and 0 <= row['icon'] <= 6 for row in icons):
            state['outlet_icon'] = [{'position': row['position'], 'icon': row['icon']} for row in icons]
        if type(body.get('max_temperature')) is int and 60 <= body['max_temperature'] <= 120:
            state['max_temperature'] = body['max_temperature']
    if report.get('type') == 'shower_report' and isinstance(body, dict) and isinstance(body.get('presets'), list):
        presets = [preset for preset in map(_preset, body['presets']) if preset]
        if presets:
            state['presets'] = sorted(presets, key=lambda preset: preset['position'])
    if report.get('type') not in ('state_change', 'shower_report') or not isinstance(body, dict):
        return state
    mode = body.get('current_mode')
    if isinstance(mode, str) and re.fullmatch(r'[a-z-]{1,32}', mode):
        state['mode'] = mode
    for name, field in (('current', 'current_temperature'), ('target', 'target_temperature')):
        value = body.get(field)
        if type(value) is int and 0 <= value <= 255:
            state[name] = None if value == 255 else value  # 255 means no reading
    outlets = body.get('outlets')
    if isinstance(outlets, list):
        for item in outlets:
            if (isinstance(item, dict) and item.get('position') in PORTS
                    and type(item.get('active')) is bool):
                state[f"outlet_{item['position']}"] = 'ON' if item['active'] else 'OFF'
    state['reported'] = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime())
    return state


def discovery(serial):
    """Config topics and payloads for one device with read-only entities."""
    base = f'{PREFIX}/{serial}'
    device = {'identifiers': [f'{PREFIX}_{serial}'], 'name': 'Shower ' + serial,
              'manufacturer': 'Local Control for U by Moen (unofficial)',
              'model': 'U by Moen controller, stock firmware'}
    common = {'state_topic': base + '/state', 'device': device,
              'availability_topic': base + '/availability'}

    def entity(kind, key, name, template, **extra):
        payload = {**common, 'name': name, 'unique_id': f'{PREFIX}_{serial}_{key}',
                   'value_template': template, **extra}
        return f'homeassistant/{kind}/{PREFIX}_{serial}/{key}/config', payload

    items = [
        entity('binary_sensor', 'session', 'Local session', '{{ value_json.session }}',
               device_class='connectivity'),
        entity('sensor', 'firmware', 'Firmware', "{{ value_json.firmware | default('unknown') }}",
               entity_category='diagnostic'),
        entity('sensor', 'mode', 'Mode', "{{ value_json.mode | default('unknown') }}"),
        entity('sensor', 'current', 'Water temperature', "{{ value_json.current | default(none) }}",
               device_class='temperature', unit_of_measurement='°F'),
        entity('sensor', 'target', 'Target temperature', "{{ value_json.target | default(none) }}",
               device_class='temperature', unit_of_measurement='°F'),
        entity('sensor', 'reported', 'Last report', "{{ value_json.reported | default(none) }}",
               device_class='timestamp', entity_category='diagnostic'),
    ]
    items += [entity('binary_sensor', f'outlet_{i}', f'Outlet {i}',
                     f"{{{{ value_json.outlet_{i} | default('OFF') }}}}") for i in PORTS]
    return items


class Publisher:
    """Publishes through `send(topic, payload, retain)`. Holds no shower credential."""

    def __init__(self, serial, send):
        self.base = f'{PREFIX}/{serial}'
        self.serial, self.send = serial, send
        self.state = {}
        self.session = False
        self.sent = None

    def announce(self):
        for topic, payload in discovery(self.serial):
            self.send(topic, json.dumps(payload), True)
        self.send(self.base + '/availability', 'online', True)
        self.sent = None
        self.update(self.session)

    def update(self, session, report=None):
        self.session = session
        if not session:
            self.state = {}  # a closed session invalidates the whole snapshot
        elif report is not None:
            self.state = project(report, self.state)
        payload = dict(self.state, session='ON' if session else 'OFF')
        if payload != self.sent:
            self.send(self.base + '/state', json.dumps(payload), True)
            self.sent = payload


async def broker():
    """MQTT settings from Supervisor, or None. The password is never printed."""
    token = os.environ.get('SUPERVISOR_TOKEN')
    if not token:
        return None
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.get('http://supervisor/services/mqtt',
                                   headers={'Authorization': 'Bearer ' + token}) as response:
                if response.status != 200:
                    return None
                return (await response.json()).get('data')
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None


def connect(serial, settings):
    """A Publisher bound to the broker. Marks the device offline if the app stops."""
    import paho.mqtt.client as mqtt
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f'{PREFIX}_{serial}')
    if settings.get('username'):
        client.username_pw_set(settings['username'], settings.get('password'))
    if settings.get('ssl'):
        client.tls_set()
    base = f'{PREFIX}/{serial}'
    client.will_set(base + '/availability', 'offline', retain=True)
    publisher = Publisher(serial, lambda topic, payload, retain: client.publish(topic, payload, 1, retain))

    def connected(client, userdata, flags, reason, properties):
        print('Entity publishing', 'connected' if not reason.is_failure else 'refused', flush=True)
        if not reason.is_failure:
            publisher.announce()
    client.on_connect = connected
    client.connect_async(settings['host'], int(settings['port']))
    client.loop_start()

    def close():
        client.publish(base + '/availability', 'offline', 1, True).wait_for_publish(3)
        client.loop_stop()
        client.disconnect()
    publisher.close = close
    return publisher
