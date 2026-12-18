# Safety and going back

Unofficial. Not affiliated with Moen.

## Water and temperature

- This project changes the **controller**: the panel with the screen
  and buttons. It does not change the **valve**, which mixes the water
  and holds the temperature, or the valve's firmware.
- The controller tells the valve what to do in the same way as Moen's
  firmware. The maximum temperature setting and the valve's own
  protections are unchanged.
- The shower's own buttons always work, whatever Home Assistant is
  doing.
- Anything in Home Assistant that can turn the shower on can run hot
  water with nobody there. Treat those entities like a tap, not like a
  lamp.

## The main risk

**A controller that cannot start its firmware cannot be repaired.**
The controller is a sealed unit with no service connector. Three
things protect it:

1. It checks every firmware file before use and refuses one that is
   damaged or was not prepared for it.
2. New firmware is written beside the running firmware, never over it.
3. After an update through Home Assistant, new firmware is on trial:
   if Home Assistant does not hear from it, the controller returns to
   the previous version by itself.

These protections do not cover every case. A power cut at the wrong
moment, or firmware that fails in the first seconds after starting,
could leave a controller that does not start. **If you could not
accept having to replace the controller, do not install this.**

## Other things that can go wrong

- **Setup does not complete.** Until the firmware step, nothing on the
  controller has changed. Repeat the step, or set the controller up
  with the Moen app again.
- **Home Assistant is lost or replaced.** The shower keeps working
  from its buttons. Clear the pairing at the controller and pair it
  with the new Home Assistant.
- **The key backup is lost.** Home Assistant reads the keys from the
  controller when it needs them, so a paired shower is unaffected.
  Keep the backup anyway: it is the only copy that does not depend on
  the controller.

## Going back to Moen's firmware

You need Moen's unmodified controller firmware 3.3.0,
[`cfw-3.3.0.decrypted.bin`](https://github.com/pts211/ha-u-by-moen-local/releases/download/moen-firmware-3.3.0/cfw-3.3.0.decrypted.bin), the same file the converter uses.
Check that its SHA-256 is
`c52848d41d4f27e7c3e07cb37ae116505a5443ef1cbaff61c584d9651bd43235`.

1. Put the file in the `u_by_moen_local` folder of your Home Assistant
   configuration.
2. Make sure the shower is off, with every outlet closed.
3. In Home Assistant, run the action
   **U by Moen Local: Return to Moen firmware**
   (`u_by_moen_local.return_to_stock`) with the controller's serial
   number.
4. The controller installs Moen's firmware and restarts on it within
   about a minute.
5. Reset the controller to factory defaults and set it up with the
   Moen app, as for a new controller.
6. Remove the shower's HomeKit Device and U by Moen Local entries from
   Home Assistant.

After step 4 the U by Moen Local integration can no longer reach the
controller. To convert it again, start the install guide from the
beginning.

## Warranty and support

Assume that installing this ends Moen's warranty and support for the
controller. The software is provided as it is, without warranty of any
kind. Its authors accept no liability for damage to equipment or
property, for injury, or for water or energy used.

## Privacy

Everything stays on your network. The converter, the integration and
the firmware contact no server of this project. During installation
the shower looks up one public DNS name; see the
[install guide](install.md#if-the-shower-does-not-connect). The
converted shower needs no internet access.
