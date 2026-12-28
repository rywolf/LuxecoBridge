# comfyui-synclights

ComfyUI nodes that drive Synkitt Sync Lights Bluetooth pixel bars. Category **SyncLights** in the node menu.

| Node | What it does |
|---|---|
| SyncLights Color | Solid color + brightness on one bar or all bars. |
| SyncLights Effect | Any of the app's built-in effects (Rainbow, Running, Wave, Tailing, Stretch, Meteor, Pull-Close, Stack, Stack-Pop, Fade, Flash, Smooth, Strobe, each with color set and direction), with speed, LEDs per group and brightness. |
| SyncLights Pattern | Whole-bar patterns (Rainbow, 7 Colors Wave, Forward Rainbow, ...). |
| SyncLights Power | On / off. |
| SyncLights Image to Bars | Cuts an image into one strip per bar (columns or rows) and sends each strip's average color. Put it after an image generator. |
| SyncLights Dance | Built-in light show: rainbow chases across the bars, a bouncing bar, and the bars' own effects broadcast to all at once. Pick a routine (full show, rainbow chase, bounce, effects only), duration, step and effect timing, bounce color, and how it ends (white, rainbow, off, leave as is). The node runs for the whole duration, so the queue waits for it. |

Every node is an output node and re-sends each time the workflow is queued. A demo workflow is in
`user\default\workflows\SyncLights demo.json`.

## How it works

The nodes keep a DMX universe in memory and send it as Art-Net to `127.0.0.1:6454`, where the
SyncLights bridge (`blebridge.exe bridge config.json`) turns each bar's 10 channels into Bluetooth LE
packets addressed by light ID. The first node run starts the bridge in the background if it isn't running;
its log is `bridge_comfy.log` next to the exe.

The bridge folder is found in this order: `SYNCLIGHTS_BRIDGE_DIR` env var,
`~\Downloads\SynkittSyncLights\bridge\dist`.
Bars, effects and patterns come from that folder's `config.json`, so edit `fixtures` there to change bar names,
IDs or count, then restart ComfyUI.

## Bars and IDs

Each bar answers to its own light ID plus 255 (all). Set IDs in the Sync Lights phone app:
Settings > Manage Lights, one entry per bar (ID 1-6, Pixel Number 300, RGB Order **GRB**), and press
"Save to Light" with **only that bar powered on**, because it reprograms every bar that is switched on.

Bluetooth throughput is about 3 commands a second, so a color on all six bars takes ~2 s and an effect
(arm + effect + brightness) ~6 s. Fine for scene changes, not for video-rate animation.
