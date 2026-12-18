# Questions and answers

Unofficial. Not affiliated with Moen.

**Why would I want it?**
Your shower no longer depends on a company's servers, an account or an
internet connection, and it becomes an ordinary local device in Home
Assistant. It also gains a few things: the screen as something
automations can control, and your own room controls on its keys.

**Does the Moen app still work afterwards?**
No. In local mode the shower does not talk to Moen. You can return to
Moen's firmware: see
[Safety and going back](safety-and-going-back.md#going-back-to-moens-firmware).

**Do I need an Apple device? It says HomeKit.**
No. The controller has Apple's local accessory protocol built in, and
Home Assistant speaks it directly. No Apple device, account or home
hub is involved.

**Does it need the internet?**
Only during installation, for one DNS lookup. Afterwards Home
Assistant and the shower talk on your own network. A weather source of
your choice may need the internet; the shower does not.

**Is the valve modified?**
No. Neither the valve nor its firmware.

**Where does the firmware come from?**
From two parts. This project's part is a patch: only its changes. The
converter applies it to Moen's unmodified 3.3.0 controller firmware on
your own Home Assistant and prepares the result for your controller
alone. No modified Moen firmware image is distributed. Moen's file is
offered on its own, unmodified, on the
[releases page](https://github.com/pts211/ha-u-by-moen-local/releases/tag/moen-firmware-3.3.0).

**Why only firmware 3.3.0?**
A patch fits one exact firmware version. The converter refuses any
other, because a mismatch could leave a controller that does not start.

**What about new firmware from Moen?**
A converted shower does not receive it. The project follows Moen's
releases, and may base a later version of the local firmware on one
where it matters.

**Can an update break my shower?**
The controller checks an update before use, writes it beside the
running version, and returns to the previous version if the new one
does not report in. See
[the main risk](safety-and-going-back.md#the-main-risk) for what that
does and does not cover.

**Why does the setup app want my location?**
Android gives the list of nearby Wi-Fi networks only to apps allowed
to use location. The app uses it for that list alone. If you refuse,
type the network name by hand.

**Why does Android warn me about the setup app?**
It is installed from outside Google Play. Each release lists the
checksum of the file and the fingerprint of the signing certificate,
so you can confirm what you downloaded.

**Does it work with an iPhone?**
Not for the setup step. Afterwards, yes: Home Assistant works from any
phone.

**The two-outlet controller? A U by Moen faucet?**
Not supported. See [Compatibility](compatibility.md).

**Can I help?**
The converter, the integration and the setup app are open source.
Please open an issue on the repository concerned.

**Is this legal?**
This is independent software for equipment you own. It is not legal
advice. Your warranty, your agreement with Moen and your local law are
yours to weigh.
