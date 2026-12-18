# Install guide

Unofficial. Not affiliated with Moen.

Installation takes about half an hour. The shower is out of use for a
few minutes at a time during it. No tools are needed and nothing is
opened.

Read [Safety and going back](safety-and-going-back.md) first. The
controller is a sealed unit, and a controller that can no longer start
cannot be repaired.

## Before you start

1. Check [Compatibility](compatibility.md): a TS3304 controller on
   Moen firmware 3.3.0, Home Assistant OS, and an Android phone.
2. Write down what you want to keep: preset names, temperatures and
   outlets, the outlet icons, maximum temperature and units. The
   factory reset removes them. You set them again in step 4.
3. Make sure nobody will use the shower until you have finished.

Every step that sends something to the shower needs it **off, with
every outlet closed**. The converter refuses otherwise.

## 1. Install the three pieces

**The converter app.** In Home Assistant, add the repository
`https://github.com/pts211/ha-u-by-moen-local` under Settings → Apps →
Install app → Repositories, then install **Local Control for U by
Moen**.

- In the app's configuration, set **Home Assistant address** to the
  IPv4 address of your Home Assistant, for example `192.168.1.20`, and
  turn on **Send firmware**.
- Put Moen's unmodified controller firmware 3.3.0,
  `cfw-3.3.0.decrypted.bin`, in the app's configuration folder: the
  folder named after the app under `addon_configs`, reachable with the
  Samba or file editor apps. The app accepts only the file with this
  SHA-256:

  `c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235`

- Start the app.

**The integration.** Add `https://github.com/pts211/u-by-moen-local`
as a custom integration repository, install **U by Moen Local** and
restart Home Assistant. You will set it up in step 8.

**The Android setup app.** Download the latest APK from
[its releases](https://github.com/pts211/u-by-moen-local-android/releases)
and install it on the phone. It appears as **U by Moen Local**.

## 2. Reset the controller

Reset the controller to factory defaults from its settings menu. It
restarts at the language screen. Go through language, time zone and
units until it asks you to connect a phone, and choose the standard
setup. The controller shows a PIN.

Only the controller is reset. The valve is not affected.

## 3. Give the shower your Wi-Fi

1. Open **Local Control for U by Moen** from the Home Assistant
   sidebar and press **Set up with the Android app**. Open the link it
   shows on the phone.
2. In the setup app, pick your home Wi-Fi network and type its
   password.
3. Type the PIN shown on the controller.
4. The phone joins the shower's temporary network for a moment, hands
   over the details and returns to your Wi-Fi.

The Wi-Fi password and the PIN go from the phone to the shower only.

The shower joins your Wi-Fi and connects to the converter. The page
shows it as connected, with its serial number and firmware 3.3.0. If
it has not appeared after a few minutes, see
[If the shower does not connect](#if-the-shower-does-not-connect).

## 4. Name the presets and choose outlet icons

On the converter page, under **Shower settings**:

1. Give each of the two presets a name, a temperature and the outlets
   it starts.
2. Choose an icon for each outlet you use: shower head, rain head,
   hand shower, body spray or tub spout.
3. Press **Send settings**. The page then shows what the shower
   reports.

Do this now. After the local firmware is installed, preset names and
outlet icons can no longer be sent to the shower.

## 5. Back up the shower's keys

Each controller accepts only firmware prepared with its own keys. The
shower gives them to the converter when it connects, and the page
shows their fingerprints.

Press **Download key backup**, choose a passphrase, and keep the file
somewhere other than this Home Assistant. With it, firmware can be
prepared for this shower again. The keys do not leave your network
unless you send them somewhere.

## 6. Turn on local pairing and pair with Home Assistant

Pairing comes before the firmware. Local firmware talks only to its
paired Home Assistant, so the converter does not send it until the
shower reports that it is paired.

1. On the converter page, under **HomeKit pairing**, press **Turn
   HomeKit on**. The controller restarts. Allow two minutes.
2. In Home Assistant, open Settings → Devices & services. The shower
   appears as a discovered **HomeKit Device**. Add it and enter the
   HomeKit setup code shown on the controller's screen.
3. Back on the converter page, press **Check again**. It shows that
   HomeKit is on and the shower is paired.

The pairing is local and belongs to Home Assistant. No Apple device or
account is involved.

## 7. Install the firmware

1. On the converter page, under **Controller firmware**, choose
   **Local firmware**, type the shower's serial number to confirm, and
   press **Send firmware**.
2. The controller downloads the firmware, checks it, writes it beside
   the firmware it is running and restarts. This can take three
   minutes. Leave the shower powered and do not use it.
3. The controller shows the new version when it starts. The converter
   page waits a few minutes and then reports the firmware as
   installed.

From here the shower runs in local mode and no longer contacts the
converter.

## 8. Finish

1. On the converter page, press **Remove this shower**. Your key
   backup stays valid. You can stop the converter app, and uninstall
   it if you have no other shower to convert.
2. In Home Assistant, go to Settings → Devices & services → Add
   integration → **U by Moen Local**. Choose the shower, and a weather
   entity for the outside temperature.
3. In the integration's options, choose the lights, fans or switches
   for the shower's Controls screen.
4. On the controller, turn on the features you want. At the clock,
   hold the bottom side key for five seconds, press **Settings**, pick
   a row with temperature up and down, press **Change**, then **Save**.
   *Outdoor temperature* and *Room controls* start off.
5. Set the maximum temperature and units again on the controller.
6. Check the basics: the time on the screen, a shower started and
   stopped from the controller, the same from Home Assistant, and the
   shower from its own buttons with Home Assistant stopped.

See [Using it](using.md) for what the shower and Home Assistant now
offer.

## If the shower does not connect

In step 3 the shower is told to reach the converter at your Home
Assistant address on port **8443**, and at a name of the form
`ws-<address in hex>.nip.io` on port **844**. `nip.io` is a public DNS
service that answers with the address written in the name. The exact
name is in the converter app's log.

- **Wrong Wi-Fi details or PIN.** Reset the controller and repeat
  steps 2 and 3.
- **Your router or DNS server blocks public names that point to
  private addresses.** This is called DNS rebinding protection and is
  on by default in Fritz!Box, OpenWrt, pfSense and OPNsense. Add one
  local DNS entry for the `ws-` name, pointing to the Home Assistant
  address.
- **The shower is on a separate network from Home Assistant.** Allow
  TCP ports 8443 and 844 from the shower to Home Assistant, and device
  discovery (mDNS) between the two.
- **Home Assistant's address changed.** Set the new address in the
  converter's configuration, restart it, and repeat from step 2.

## If the firmware step does not finish

- **The page reports a failure and the shower is still connected.**
  Nothing was installed. The controller checks a firmware file before
  using it and keeps running what it has. Check that the firmware file
  in the app's folder is the right one and send again.
- **The page reports that the shower came back on the old firmware.**
  The controller is still running Moen's firmware. It is safe to try
  again.
