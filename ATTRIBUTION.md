# Attribution

This is an independent, unofficial project. It is not affiliated with,
authorized by, sponsored by or endorsed by any company named here.

## Moen

The U by Moen smart shower, its controller and valve, and the firmware
they ship with are the work and property of Moen Incorporated and its
suppliers. "Moen" and "U by Moen" are their trademarks and are used
here only to say what this project works with.

This project's firmware is a patch. It holds only this project's
changes and none of Moen's firmware, and it is applied to Moen's
unmodified controller firmware 3.3.0 during installation. A modified
Moen firmware image is never distributed.

The unmodified firmware file, `cfw-3.3.0.decrypted.bin`, SHA-256
`c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235`,
is Moen's work in its entirety. This project did not write it, does
not own it and claims no rights in it.

## Software in the controller's firmware

Moen's controller firmware is built from other parties' work, credited
here:

- The Marvell wireless microcontroller SDK (WMSDK).
- FreeRTOS.
- lwIP.
- Apple's HomeKit Accessory Protocol. "HomeKit" is a trademark of
  Apple Inc.

## Software this project uses

- Home Assistant, including its HomeKit Device integration.
- The Python packages `aiohttp`, `cryptography` and `paho-mqtt`, used
  by the converter app.
