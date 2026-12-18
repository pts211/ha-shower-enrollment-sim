# Local Control for U by Moen

Unofficial. Not affiliated with, authorized by or endorsed by Moen.

This app plays, on your own Home Assistant and for as long as the
conversion takes, the part a stock controller expects from Moen's
service. It registers the shower, keeps its firmware keys, turns on
local pairing, and sends it this project's firmware. Nothing is sent
to Moen or to anyone else.

## Before you start

- **Controller:** TS3304 on Moen firmware 3.3.0. Nothing else.
- **A factory reset** of the controller is part of this. Its presets
  and settings are lost.
- **Risk:** the controller is sealed and has no recovery connector. If
  it is ever left unable to start, there is no known way to revive it.
- **Afterwards** the Moen app and Moen's service no longer work with
  this shower.
- You also need the **Android setup app** and the **U by Moen Local**
  integration from this project.

## Options

| Option | What to put |
|---|---|
| Home Assistant address | The IPv4 address of this Home Assistant on your home network, for example `192.168.1.20`. It must not change during the conversion. This is the only option most homes need. |
| Send firmware | Turn on to allow the firmware step. Off, the app only registers the shower and shows its state. |
| Publish entities | Ten read-only entities for the shower while it is on stock firmware, through MQTT. Optional. |
| Allowed client | Only this address may connect. For networks where the shower reaches Home Assistant through a gateway. |
| DNS name for the address | Leave empty. See *If the shower does not connect*. |
| Server name, Realtime cluster | Leave empty. For networks that provide their own DNS entries and port forwarding in place of the Home Assistant address. |

## The firmware file

Put Moen's unmodified controller firmware 3.3.0,
`cfw-3.3.0.decrypted.bin`, in this app's configuration folder
(the folder named after this app under `addon_configs`, reachable with the Samba or file editor apps). The app
checks that it is exactly that file:

SHA-256 `c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235`

That file is Moen's work. This project's own firmware is not a file:
the app makes it at the moment of sending, by applying a patch it
carries to Moen's file, and sends it only if the result has the
expected checksum.

## Steps

Open the app from the sidebar. The shower must be off, with every
outlet closed, at each step that sends something to it.

1. **Reset the controller** to factory defaults from its settings
   menu, go through language, time zone and units, and choose the
   standard setup when it asks for a phone.
2. **Set up with the Android app.** Press the button, open the link on
   the phone, pick your Wi-Fi, type its password and the PIN on the
   controller's screen. The password and PIN go from the phone to the
   controller only. The page then shows the shower as connected, with
   its serial number and firmware 3.3.0. If it does not appear within
   a few minutes, reset the controller and do this step again.
3. **Shower settings.** Name the two presets, set their temperature
   and which outlets they start, and choose an icon for each outlet.
   Press **Send settings**. Do this now: after local firmware is
   installed, preset names and outlet icons can no longer be sent.
4. **Download key backup.** Each controller accepts firmware made with
   its own keys only. Keep the backup somewhere that is not this Home
   Assistant.
5. **Turn HomeKit on.** The controller restarts. Give it two minutes.
6. **Pair the shower** in Home Assistant: Settings, Devices & services,
   the discovered HomeKit Device, with the HomeKit setup code shown on
   the controller's screen. No Apple device or account is involved. Then press **Check
   again** here. It should say HomeKit is on and the shower is paired.
7. **Send firmware.** Choose *Local firmware*, type the shower's serial
   number and send. The controller downloads it, checks it, writes it
   beside the firmware it is running and restarts. This can take three
   minutes. The page waits a few more to see that the shower stays
   away, which is what local firmware does, and then says installed.
   Confirm the version in Home Assistant.
8. **Remove this shower** to free the app for another one. Your key
   backup stays valid. The app can now be stopped.

The firmware step is refused until the shower reports that it is
paired. Local firmware talks only to its paired Home Assistant, so a
shower converted without a pairing could not be reached again.

## If the shower does not connect

The shower is told to reach this app at the Home Assistant address on
port 8443, and at a name of the form `ws-<address in hex>.nip.io` on
port 844. `nip.io` is a public DNS service that answers with the
address written in the name. Two things can stop that:

- **Your router or DNS drops public names that point at private
  addresses** (DNS rebinding protection: common on Fritz!Box, OpenWrt,
  pfSense, OPNsense). Add one local DNS entry for the `ws-` name, to
  the Home Assistant address. The exact name is in this app's log at
  start.
- **The shower's network cannot reach Home Assistant** on ports 8443
  and 844, for example a separate IoT network. Allow those two ports.

## Ports

| Port | Use |
|---|---|
| 8443 | Registration and firmware download. |
| 844 | Realtime channel when the Home Assistant address is set. |
| 8444 | Realtime channel for networks with their own DNS and port forwarding. |

## What it keeps

In its private data: the shower's registration and credential as
hashes, and the firmware keys of each controller it has registered.
The keys are never logged or shown; their fingerprints are. Home
Assistant backups that include this app include the keys.

## Going back

Moen's firmware can be put back through the **U by Moen Local**
integration, with the same firmware file. See that integration's
documentation.
