# Using it

Unofficial. Not affiliated with Moen.

## At the shower

The controller works as before: power, temperature, presets, outlets
and pause. None of it depends on Home Assistant or Wi-Fi. If Home
Assistant is unavailable, the shower still works. After a power cut
the clock may be unset until Home Assistant is reachable again.

### The setup screen

At the clock, hold the bottom side key for five seconds. The side keys
are then:

| Key | What it does |
|---|---|
| **Settings** | The four switches below. |
| **Screen** | Brightness, changed with temperature up and down. |
| **Restart** | Restarts the controller. |
| **Cancel** | Leaves the screen. |

The screen closes by itself after two minutes.

### Settings

Pick a row with temperature up and down, press **Change** to flip it,
and **Save** to keep it.

| Setting | Effect |
|---|---|
| Outdoor temperature | Shows the outside temperature on the idle screen. |
| Music progress | Shows progress on the music row of the Controls screen. |
| Room controls | Adds the Controls screen, for switching things in Home Assistant from the shower. |
| Moen servers | Off for local control. On returns the controller to Moen's service after a restart. |

Outdoor temperature, Music progress and Room controls are off until
you turn them on.

The same settings are on a small page the controller serves on your
network while the setup screen is open, at the address it shows.

## In Home Assistant

The shower is paired through Home Assistant's built-in HomeKit Device
integration. That provides the standard entities: the shower on and
off, the temperature, and each outlet.

> **These switches run real water.** Think before putting them in
> automations, on dashboards anyone can reach, or in voice
> assistants.

The **U by Moen Local** integration adds:

| | |
|---|---|
| Clock | Home Assistant's time and time zone, sent when the shower connects and every minute. Daylight saving follows Home Assistant. |
| Outside temperature | From the weather entity you chose. |
| Screen | A light entity: on is awake, off is asleep, brightness is the backlight. The controller does not sleep during a shower, and a key press always wakes it. |
| Room controls | Up to four lights, fans or switches of your choice, switched from the shower's Controls screen. Choose them in the integration's options. |
| Presets and outlet icons | The shower's two presets and the picture beside each outlet, read from the shower and changed in the integration's options. |
| Firmware | An update entity showing the installed firmware version. |

### Presets and outlet icons

Open **Settings → Devices & services → U by Moen Local → Configure**
and choose **Preset 1**, **Preset 2** or **Outlet icons**. Each form
shows what the shower holds now.

A preset has a name, a greeting, a temperature in degrees Fahrenheit,
the outlets it opens, and the shower's own options for when the water
is warm and for a timer. Names and greetings are up to 30 plain
characters, without accented letters. An outlet icon is one of the
seven pictures the controller has: rain head, shower head, angled
shower head, hand shower, body spray left and right, and tub spout.

The shower takes these changes only while it is off. Saving a preset
does not start it. This needs firmware 3.5.7 and integration 0.8.0 or
later.

## Firmware updates

The integration and the shower's firmware are updated separately.
Updating the integration changes nothing on the shower.

Firmware updates through Home Assistant are not available yet. When
they are, you start each one yourself, and the controller:

- refuses unless the shower is off with every outlet closed;
- checks that the firmware was prepared for it before using it;
- writes it beside the running version, never over it;
- returns to the previous version by itself if Home Assistant does not
  hear from the new one within ten minutes.

Only the controller's firmware is involved. The valve and the Wi-Fi
module keep the firmware they have.

With **Moen servers** turned on, the controller accepts no firmware
update from anywhere. Turn it off again to update.

## Changing Wi-Fi network

1. At the controller, hold temperature down for five seconds, then
   choose **Reset**, **WiFi Reset**, **Yes**. The controller restarts
   and keeps its presets, settings and pairing.
2. Hold temperature up. The controller shows a PIN and opens its setup
   network.
3. Open the Android setup app, choose **Set up without Home
   Assistant**, and give it the new network's details and the PIN.

Home Assistant finds the shower again on the new network. The pairing
belongs to Home Assistant, not to the network.

## Moving to another Home Assistant

Clear the pairing at the controller first: the **HomeKit** entry in
the same reset menu. Then pair the shower with the new Home Assistant
using the HomeKit setup code shown on the controller's screen, and add the U by Moen Local integration
there.
