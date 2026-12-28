# Sync Lights - Python control library, CLI and GUI

Controls the Synkitt "Sync Lights" LED bars straight from Python by broadcasting the same Bluetooth LE
advertising packets the phone app sends. No bridge process, no DMX, no ComfyUI needed.

| File | What |
|---|---|
| `synlights.py` | The library (import it) and a command-line tool (run it). Pure standard library for building packets. |
| `synlights_gui.py` | Standalone tkinter remote built only on `synlights.py`. |
| `requirements.txt` | Optional WinRT packages for native Bluetooth from Python. |

## Setup (once)

You need a Python 3.9+ install with tkinter (the python.org installer or `winget install Python.Python.3.12`).
Then either:

* **Native Bluetooth from Python** (recommended):
  ```powershell
  pip install -r requirements.txt
  ```
* **Or no extra packages at all**: keep `bridge\dist\blebridge.exe` in the project folder (it is found automatically,
  or set `SYNCLIGHTS_BRIDGE_EXE`) and the library shells out to it.

The transport is picked automatically: WinRT when the packages import, otherwise blebridge.exe.
Bluetooth must be switched on. macOS cannot send these packets.

## Library

```python
from synlights import SyncLights

bars = SyncLights(SyncLights.ALL)        # 255 = every bar; 1..6 = a single bar
bars.on()
bars.color(255, 80, 0)                   # (r, g, b), "#ff5000", or "orange"
bars.brightness(60)                      # 0..100 %
bars.effect("Rainbow: 7 Colors Rainbow", speed=70, group=8)   # speed 1..100, LEDs per group 1..40
bars.pattern("Rainbow", speed=40)
bars.stop()                              # halt the effect: holds the last static color (no stop command exists)
bars.blackout()                          # LEDs dark, bar stays powered

bar3 = bars.for_light(3)                 # same radio, another light ID
bar3.color("blue")
bar3.brightness(20)                      # knows bar 3 is showing blue

bars.off()
```

Other useful bits:

* `synlights.EFFECTS`, `MOTIONS`, `effects_for_motion("Wave")`, `find_effect("mirror rgb wave")` - the 289 captured effects.
* `SyncLights(..., transport="dry")` or `transport=DryRunTransport()` - log packets instead of sending (tests).
* `SyncLights(..., log=print)` - print every packet as it goes out.
* `build_packet()`, `decode_packet()`, `crc16()` - the raw protocol, for porting or sniffing.
* `custom_effect(code, palette=..., tail=...)` and `raw(type, plain12)` - for exploring codes the catalog lacks.

Each packet sits on the air for 300 ms (160 ms let some bars miss it), and static colors go out three times like the app does,
so a color takes about a second and other commands about a third of one. Tune with `SyncLights(advertise_ms=..., gap_ms=...)`
or `--ms` on the CLI.
Effects need an "arm" packet first; the library sends one automatically when the last one is older than 45 s.

## Two device types

The app has two device types, "NeoPixels Light" (pixel bars, the default) and "RGB Light". Their packets are
identical except payload byte 4 of a color command: 00 for NeoPixels, 01 for RGB Light. A bar of the other type
ignores you completely, on every ID including 255. If a bar never responds to anything, try the other type:
`SyncLights(7, rgb_light=True)`, `--rgb-light` on the CLI, or the checkbox in the GUI.

## Sync mode: the trap and the way out

If bars stop taking color, effect and config packets but still obey power, they are in the firmware's sync
host/slave mode (they also stream their own state on the air, 23 bytes starting `0E 00 FD FD`). A config write
that reaches several powered bars at once can trigger it. `bars.sync_off()` / `synlights.py unsync` / the GUI's
**Unsync** button sends the app's "Cancel Sync" packet (type F2 broadcast `00 FF 01 00 <random key> 01 01 01`,
captured off the phone) several times with fresh keys, which detaches every powered bar from its host. Factory
reset does not. `sync_host()` is the opposite (the dialog's Sync button) and is what gets bars stuck.

## Factory reset and the sync trap

`bars.factory_reset(confirm=True)` / `synlights.py reset --yes` is the app's Settings > Reset Lights: one broadcast
that restores every powered bar to factory settings. Use it when bars stop taking color commands but still obey
power: a config write that reaches several bars at once can put them into the firmware's sync host/slave mode,
where they stream their own state to each other on the air (23 bytes starting `0E 00 FD FD`) and ignore the app
format. Only the bars you want wiped should be powered.

## The hardware (found 2026-12-03)

The bars are LUXCEO tubes: **Mood1 Pro** (120 cm, 300 pixels, the app's "NeoPixels Light" type) and plain
**Mood1** (the app's "RGB Light" type, different color packet). Battery powered: unplugging USB does NOT power
them off; a tube switched off at its handle button goes deaf to app/remote after 3 s; a steady red glow on the
charger means "off and fully charged". Official manual notes: `captures/mood1pro_manual.txt`.

## Provisioning a tube (the recipe that works)

With every other tube switched OFF at its handle:

```powershell
python synlights.py provision --store-id 3 --pixels 300 --yes
```

or `bars.provision(300, stored_id=3, confirm=True)`, or the GUI's **Provision tube...** button. It sends
cancel-sync, the ID / pixel / order write (the tube flashes once and restarts), power on, then white on the new
ID. Verified on tubes 2 and 4's siblings 2026-12-03.

## Bar setup: pixel count, color order, ID

The bars store their pixel count, LED color order and ID. The app writes all three at once from
Settings > Manage Lights > "Save to Light"; the library does the same with `configure()`:

```python
bar3 = SyncLights(3)
bar3.configure(150, order="GRB", confirm=True)     # 150 pixels, GRB, keeps ID 3
```

```powershell
python synlights.py --id 3 setup --pixels 150 --yes
python synlights.py --id 3 setup --pixels 150 --store-id 4 --yes    # also renumber the bar to ID 4
```

**Read before using it.** Every powered bar that hears the packet takes all of it, including the stored ID,
which is how a stray Save on "All" once renumbered a bar to 255. The app always broadcasts (header 255);
the library addresses the header to the target bar instead, which every other packet type honours but is
untested for this one. So power off every bar except the one you are changing. Your bars are GRB; the
captures only ever carried 300 pixels, so the 16-bit pixel field at bytes 5-6 is inferred from that value.
The GUI has the same control under "Bar setup", behind a confirmation dialog.

## Command line

```powershell
python synlights.py --id 255 on
python synlights.py color red                         # --id defaults to 255 (all bars)
python synlights.py --id 3 color "#ff8800"
python synlights.py dim 40 --color "#ff8800"          # static mode needs the color the bar shows
python synlights.py dim 40 --effect-mode              # while an effect is running
python synlights.py effect "Mirror RGB Wave" --speed 70 --group 12
python synlights.py pattern Rainbow --speed 50
python synlights.py stop red                          # halt an effect and hold red (default white)
python synlights.py blackout                          # all LEDs dark, bars stay powered
python synlights.py list meteor                       # browse the catalog
python synlights.py decode "6D B6 43 D5 AE 0E 05 82 E1 ..."   # take a sniffed packet apart
python synlights.py selftest                          # rebuilds captured packets and checks CRCs
```

Add `--transport winrt|bridge|dry` to force a transport and `-v` to see each packet.

## GUI

```powershell
python synlights_gui.py
```

Pick a target (All / Bar 1-6 / any ID), power, a color (sliders, presets or the picker; sends on release),
brightness, a whole-bar pattern, or any Mode-tab effect with speed and LEDs-per-group. The log at the bottom
shows every packet. `--transport dry` runs it without a radio.

## Protocol in one paragraph

Legacy BLE advertisement, manufacturer-specific data. The 16-bit company id is a send sequence (the bar ignores a
repeat). 23 data bytes: header `6D B6 43 D5 AE 0E`, light ID XOR 0x04, rolling counter 80..83 that selects a 12-byte
XOR key for the payload, type (E1 color/effect, E2 power, E4 arm, EE brightness), 12 payload bytes, CRC-16
(reflected 0x1021, init 0, over bytes 0-20, XOR 0x0E5E, little-endian). Full notes in the project README and
`bridge\Synth.cs`. Per-pixel control does not exist in this protocol; LEDs-per-group inside an effect is as fine as it gets.
