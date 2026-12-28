# Moving Sync Lights to another PC (the big box)

Everything the project needs is in this folder. Nothing on the laptop is required once this is done.

## 1. Get the folder onto the PC

Either of these:

* **Dropbox** (preferred): sign in to Dropbox on the PC and let the `Synkitt Sync Lights` folder sync.
  The folder then lives inside your Dropbox folder, the
  same relative place as on the laptop, and the installer records where the bridge lives.
* **Zip**: copy `SynkittSyncLights.zip` (from the laptop's Downloads) and unzip it anywhere, for example
  `D:\SyncLights`. The installer records where the bridge lives, so the location does not matter.

## 2. Run the installer

Open PowerShell in the folder and run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

To also drop the ComfyUI node pack into a ComfyUI install, pass its `custom_nodes` folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -ComfyNodes "D:\ComfyUI\custom_nodes"
```

The installer:

1. installs Python 3.12 per-user with winget if no real Python is present (the Microsoft Store alias does not count),
2. pip-installs the WinRT Bluetooth packages from `python\requirements.txt`,
3. sets `SYNCLIGHTS_BRIDGE_DIR` / `SYNCLIGHTS_BRIDGE_EXE` (user environment) to this folder's `bridge\dist`,
4. optionally copies `comfyui\comfyui-synclights` into ComfyUI,
5. checks a Bluetooth adapter is present,
6. runs the library self-test (rebuilds every captured packet and checks CRCs) and prints which transport it picked,
7. writes `Sync Lights.bat` and a **Sync Lights** shortcut on the Desktop that launches the control app.

## 3. Hardware the PC needs

* A **Bluetooth adapter** that can send legacy advertisements. Any Bluetooth 4.0+ adapter works; built-in laptop radios
  and USB Bluetooth 5 dongles both do. Desktops often have no Bluetooth at all, so check Device Manager first.
* Bluetooth switched **on** in Windows settings. Nothing is paired; the lights only listen to broadcasts.
* The tubes within about 10 m. If commands reach only some tubes, raise `advertise_ms` (GUI log shows what was sent).

## 4. First test

With a tube switched on at its handle button:

```powershell
python .\python\synlights.py --id 255 color red
python .\python\synlights.py --id 255 off
```

Then start the control app from the Desktop shortcut. The Mood1 (plain, RGB Light type) IDs default to `7,8`.

## 5. ComfyUI on the PC

The node pack finds the bridge through `SYNCLIGHTS_BRIDGE_DIR` (set by the installer), or the Downloads /
Dropbox folders by name. It starts `blebridge.exe bridge config.json` itself and sends Art-Net to
`127.0.0.1:6454`. Demo workflow: `comfyui\SyncLights demo.json`. `bridge\dist\config.json` holds the bar list
(DMX 1, 11, ... 51 = IDs 1-6; 61 = all) and is the place to add tubes 7 and 8.

## 6. Things that stay per-machine

* `%TEMP%\synkitt_counter.txt` and `synkitt_seq.txt`: rolling counter state. Created automatically.
* The phone app and the tubes themselves are unchanged. IDs and pixel counts live in the tubes.

## Fleet as of 2026-12-04

| Tube | Model | App type | ID | Pixels | Order | State |
|---|---|---|---|---|---|---|
| 1 | Mood1 Pro | NeoPixels | 1 | 300 (written as 64 once, partial) | GRB | behaved oddly, re-provision |
| 2 | Mood1 Pro | NeoPixels | 2 | 300 | GRB | verified white end to end, red/blue/green OK |
| 3, 5, 6 | Mood1 Pro | NeoPixels | 3, 5, 6 | 300 | GRB | to provision |
| 4 | Mood1 Pro | NeoPixels | 4 | 300 | GRB | ignored everything (red), unresolved |
| 7, 8 | Mood1 | RGB Light | 7, 8 | unknown | RGB | to provision (use `--rgb-light`) |

Provisioning recipe (one tube on, all others off at the handle): GUI "Provision ONE tube" panel, or
`python .\python\synlights.py --id N provision --pixels 300 --yes`.
