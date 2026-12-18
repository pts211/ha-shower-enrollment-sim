# Local Control for U by Moen (Home Assistant app repository)

Unofficial. Not affiliated with, authorized by or endorsed by Moen.
"Moen" and "U by Moen" are trademarks of their owner.

One app that moves a U by Moen smart shower controller (TS3304, Moen
firmware 3.3.0) from Moen's cloud to local control on your own Home
Assistant.

**In development.** It has converted the author's own controller.
Nobody else has used it. The controller is a sealed unit: read the
app's documentation before trying it.

## Add this repository

[![Add this repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fpts211%2Fha-u-by-moen-local)

Or: Settings, Apps, Install app, Repositories, and add
`https://github.com/pts211/ha-u-by-moen-local`.

## The other pieces

- [U by Moen Local](https://github.com/pts211/u-by-moen-local), the
  Home Assistant integration for a converted shower.
- The [Android setup app](https://github.com/pts211/u-by-moen-local-android),
  which gives the shower your Wi-Fi details in place of the Moen app.

This repository holds the app's code and one firmware patch, which is
this project's own work and contains none of Moen's firmware. It holds
no firmware images, keys or device data. It is a generated copy: the
project is developed elsewhere, so please open issues here and not
pull requests.
