# Local Control for U by Moen

Unofficial. Not affiliated with, authorized by or endorsed by Moen.
"Moen" and "U by Moen" are trademarks of their owner.

Run a U by Moen smart shower from your own Home Assistant, on your own
network, with no cloud service and no account.

**Early release.** It has had little testing beyond one household.
Read [Safety and going back](docs/safety-and-going-back.md) before you
decide to install it.

## What you get

- **The shower keeps working from its own buttons**, with or without
  Home Assistant, Wi-Fi or the internet.
- **Local control in Home Assistant**: on and off, temperature, and
  each outlet.
- **The correct time on the screen**, supplied by Home Assistant.
- **Outside temperature on the idle screen**, from a weather source
  you choose.
- **The screen as a light**: on, off and brightness, for automations
  such as "off when the bathroom is empty".
- **Room controls on the shower's keys**: switch a bathroom light or
  fan from the shower.
- **Nothing leaves your network.** The converted shower needs no
  internet access.

## What you give up

- **The Moen app and Moen's cloud**, and anything that depends on
  them, including voice assistants linked through a Moen account.
- **Moen's firmware updates.** The shower no longer asks Moen for them.
- **Most likely your warranty and Moen's support.**

You can return the controller to Moen's firmware. See
[Safety and going back](docs/safety-and-going-back.md).

## What you need

- A **U by Moen shower controller, model TS3304**, on Moen firmware
  **3.3.0**. See [Compatibility](docs/compatibility.md).
- **Home Assistant OS** on the same network as the shower.
- An **Android phone**, version 10 or later, for the one-time Wi-Fi
  setup.
- About half an hour, during which the shower is out of use for a few
  minutes at a time.

The controller is factory reset as part of the installation. Its
presets and settings are set up again afterwards.

## The pieces

| Piece | What it does |
|---|---|
| [Converter app](https://github.com/pts211/ha-u-by-moen-local) | A Home Assistant app, used once per shower, that moves it from Moen's firmware to local firmware. |
| [Setup app for Android](https://github.com/pts211/u-by-moen-local-android) | Gives the shower your Wi-Fi details during setup, in place of the Moen app. |
| [U by Moen Local](https://github.com/pts211/u-by-moen-local) | The Home Assistant integration you keep: clock, outside temperature, screen and room controls. |

## About the firmware

This project's firmware is distributed as a **patch**: only its
changes to Moen's controller firmware 3.3.0. During installation the
converter applies the patch, on your own Home Assistant, to the
unmodified Moen 3.3.0 firmware file, and prepares the result for your
one controller. A modified Moen firmware image is never distributed.

Only the controller's firmware changes. The valve, which mixes the
water and holds the temperature, keeps the firmware it has.

## Get started

[![Add this repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpts211%2Fha-u-by-moen-local)

This repository is the Home Assistant app repository for the converter.
Start with the [install guide](docs/install.md).

## Guides

- [Compatibility](docs/compatibility.md)
- [Install guide](docs/install.md)
- [Using it](docs/using.md)
- [Safety and going back](docs/safety-and-going-back.md)
- [Questions and answers](docs/faq.md)
- [Attribution](ATTRIBUTION.md)

## Problems and questions

Please open an issue on the repository of the piece concerned. Pull
requests cannot be merged here: the files in this repository are
published from another source.

## Licence

This project's own code, documentation and firmware patches are
licensed under the [GNU General Public License, version 3](LICENSE)
(`GPL-3.0-only`). Copyright the U by Moen Local contributors.

The licence does not cover Moen's firmware. That is Moen's work, and
it is offered unmodified as a separate file. "Moen" and "U by Moen"
are trademarks of their owner.
