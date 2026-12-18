# Compatibility

Unofficial. Not affiliated with Moen.

## Supported

| | |
|---|---|
| Controller | U by Moen smart shower controller, model **TS3304** (four outlets) |
| Moen firmware before converting | **3.3.0** |
| Home Assistant | Home Assistant OS 2026.12 or later, on the same network as the shower |
| Phone for setup | Android 10 or later |

The list is short on purpose. The local firmware is made for one exact
Moen firmware version, and the converter refuses any other.

## Check your controller

- **Model.** On the controller's label, and on its Technical
  Information screen in the settings menu.
- **Firmware version.** On the same screen.
  - Below 3.3.0: connect the shower to Moen's service with the Moen
    app and let it update first.
  - Above 3.3.0: not supported. Please open an issue and say which
    version you have.

## Not supported

- **The two-outlet controller (TS3302).**
- **U by Moen faucets and other Moen smart products.** They are
  different devices.
- **iPhone for the setup step.** There is no iPhone version of the
  setup app. After setup, Home Assistant works from any phone.
- **Home Assistant Container and Core installations.** The converter
  is a Home Assistant app, which needs Home Assistant OS.

A TS3304 with fewer than four outlets plumbed is expected to work the
same way, since which outlets are in use is a setting.

## Network

- The shower and Home Assistant must be able to reach each other
  directly, including device discovery (mDNS). If your smart devices
  are on a separate network or VLAN, allow discovery and the ports
  listed in the [install guide](install.md#if-the-shower-does-not-connect)
  between the two.
- Home Assistant needs an address that does not change.
- During installation the shower needs working DNS. Afterwards it
  needs no internet access and can be blocked from it.
