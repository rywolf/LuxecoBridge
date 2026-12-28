# Synkitt Sync Lights - GDTF profile + DMX-to-Bluetooth bridge

Controls Synkitt "Sync Lights" 300-pixel RGB LED bars from a lighting console. The bars only listen
to Bluetooth LE advertising packets (the protocol the Sync Lights / "NeoPixels Light" phone app uses),
so a bridge converts DMX into those packets.

```
Console --(Art-Net / sACN over Ethernet or WiFi)--> Bridge (Windows laptop or ESP32) --(BLE advertising)--> Bar(s)
   patched with gdtf\Synkitt@Sync_Lights_Bar@vX.gdtf      bridge\dist\blebridge.exe bridge config.json
```

## Folder layout

| Path | What |
|---|---|
| `gdtf\Synkitt@Sync_Lights_Bar@v1.0.gdtf` | GDTF 1.2 fixture profile. Import into grandMA3, Vectorworks, Capture, Depence and so on. |
| `gdtf\src\description.xml` | Profile source. Mode channel sets are generated between the `MODE-SETS` markers. |
| `bridge\dist\blebridge.exe` | Self-contained Windows build (no .NET install needed): bridge, test commands, sniffer. |
| `bridge\dist\config.json` | Universe, fixtures (DMX address + light ID), timing, and the pattern/mode templates. |
| `bridge\bin\` | Framework-dependent build of the same tool (needs .NET 8). |
| `bridge\gen.ps1` | Regenerates `config.json` modes and the GDTF mode channel sets from `captures\submodes.tsv`. |
| `bridge\finalize.ps1` | Regenerate + compile + package GDTF + copy to Dropbox in one go. |
| `bridge\*.cs, *.csproj` | Bridge source (`dotnet build -c Release`). |
| `captures\` | Every packet captured from the app, labeled. `effect_names_from_app.txt` is the app's full effect list. |

## DMX footprint - mode "Standard 10ch"

| Ch | Attribute | Meaning |
|---|---|---|
| 1 | Dimmer | 0-255. In static color it scales RGB; in effects it sends the bar's brightness command. |
| 2 | Red | 0-255 |
| 3 | Green | 0-255 |
| 4 | Blue | 0-255 |
| 5 | Pattern (Effects1) | 0-9 static color; 10+ selects a whole-bar pattern (see channel sets). |
| 6-7 | Mode (Effects2, 16-bit) | 0-255 none; from 256 upward each captured sub-mode (RGB Rainbow, Mirror Reverse GB Wave, ...), 128 steps apart. |
| 8 | Speed (Effects1Rate) | 0 slowest ... 255 fastest (protocol byte FF ... 0F). |
| 9 | LEDs per Group (Effects1Adjust1) | 1 to `maxLedsPerGroup` LEDs per segment for segment-style effects. Default 8. |
| 10 | Control | 10-19 power off, 20-29 power on, else idle. |

Pattern (ch 5) wins over Mode (ch 6-7) when both are set. Static color is sent when both are below their thresholds.

## Addressing several bars (light IDs)

Each bar stores a light ID, set in the app under Settings > Manage Lights > "Save to Light"
(only bars that are switched on receive it). The app ships with Master = ID 1, Slave = ID 2, All = ID 255.
A bar obeys packets for its own ID and for 255.

Patch one fixture per bar in the console, then list them in `config.json`:

```json
"fixtures": [
  { "name": "Bar L", "startAddress": 1,  "lightId": 1 },
  { "name": "Bar R", "startAddress": 11, "lightId": 2 },
  { "name": "All",   "startAddress": 21, "lightId": 255 }
]
```

Without `fixtures`, the bridge uses `startAddress` and `lightId` (default 1) for a single bar.
Commands are broadcast, so every bar in range hears them; the ID decides which ones act.

## Running the bridge on Windows

```powershell
cd "$env:USERPROFILE\Downloads\SynkittSyncLights\bridge\dist"
.\blebridge.exe bridge .\config.json
```

Listens on Art-Net universe `universe` (0-based, port 6454, unicast or broadcast) and sACN universe
`universe + 1` (multicast, port 5568). Point the console's output at the PC's IP, or at 127.0.0.1 when the
console software runs on the same PC. Needs Bluetooth on. Range is normal Bluetooth range (about 10 m indoors).
Macs cannot send these packets (macOS blocks custom manufacturer data in advertisements).

Test commands (add `--id 2` to target a light ID, default 1, 255 = all):

```powershell
.\blebridge.exe color 255 0 0              # static red
.\blebridge.exe --id 2 color 0 0 255       # static blue on light ID 2 only
.\blebridge.exe pattern 90 0F              # arm + Rainbow pattern at fastest speed (hex id, hex speed)
.\blebridge.exe segment 92 84 8            # arm + segment effect: code 92, speed 84, 8 LEDs per group
.\blebridge.exe dim 0 255 255 255          # full brightness carrying white (static mode)
.\blebridge.exe power off                  # or: power on
.\blebridge.exe scan "6D B6 43 D5"         # sniff the app's packets off the air
.\blebridge.exe selftest                   # rebuilds captured packets and checks they match
```

## Protocol summary (for porting)

* BLE legacy advertisement, manufacturer-specific data. Android "company id" bytes are `[seq, 0x0A]` with
  seq incrementing per send; the bar accepts a fixed value too. 23 data bytes follow.
* Bytes 0-5 header `6D B6 43 D5 AE 0E`; byte 6 = light ID XOR 0x04 (ID 1 -> 05, 2 -> 06, 255 -> FB);
  byte 7 rolling counter `80..83`; byte 8 type; bytes 9-20 payload XORed with a 12-byte key per counter value
  (keys in `Synth.cs`); bytes 21-22 CRC.
* CRC-16, reflected poly 0x1021 (0x8408), init 0, over bytes 0-20, XOR 0x0E5E, little-endian.
* Types: `E1` color/effect, `E2` power, `E4` arm (must precede an effect), `EE` brightness, `EF` live preview.
* Effect payload: `[flag, code, speed, palette, 00, LEDs-per-group, tail...]`. Code = motion + direction
  (Rainbow 90/10/21/A1 = normal/reverse/mirror/mirror-reverse; Running 91/11/22/A2; Wave 92/12/31/B1; ...).
  Palette 82 = RGB (tail `00 02 04`), 83 = two colors (R=0 G=2 B=4 W=6), 86 = 7 colors (tail `00 01 02 03 04 05`, flag 01).
* The bar never connects and never advertises; per-pixel addressing does not exist in this protocol.
  The finest control is LEDs-per-group inside effects.

## Standalone bridge (next step)

An ESP32 (any WROOM/S3 board with WiFi + BLE) can run the same logic without a PC:
receive Art-Net/sACN on WiFi, build the 23-byte packet exactly as `Synth.cs` does, and broadcast it with
`esp_ble_gap_config_adv_data_raw` for about 200 ms per command. Budget: one board (about $8), USB power.
