# Changelog

## 1.3.9

- Local firmware 3.5.7: presets and outlet icons can be read and changed from Home Assistant,
  in the options of the U by Moen Local integration (0.8.0 or later).

## 1.3.8

- The Shower settings card added in 1.3.7 is removed. Presets and outlet icons belong in the
  U by Moen Local integration, where they can be changed at any time.

## 1.3.7

- Shower settings: presets and outlet icons sent before the firmware. Removed in 1.3.8.

## 1.3.6

- Local firmware 3.5.6: the controller no longer restarts once an hour.

## 1.3.5

- An icon and a logo.

## 1.3.4

- Documentation, changelog and names for the options.

## 1.3.3

- Fix: 1.3.2 did not start.

## 1.3.2

- Local firmware 3.5.5 is made when it is sent, from Moen's unmodified
  3.3.0 firmware file in the app's folder and a patch the app carries.
  No other firmware file is needed.
- Another controller that still points at this app can no longer keep
  the registered shower from connecting.
- The result of sending local firmware no longer depends on the
  controller's own success message.
- **Check again** makes a shower that sends no report reconnect.

## 1.2.0

- **Home Assistant address** option: no DNS entries and no port
  forwarding on most home networks.
- **Turn HomeKit on** and **Check again**.
- Local firmware is sent only to a shower that reports itself paired.

## 1.0.0

- The converter: setup link for the Android app, registration,
  firmware keys kept with an encrypted backup, and firmware sending.
