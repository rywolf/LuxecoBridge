"""SyncLights nodes: drive Synkitt Sync Lights pixel bars from ComfyUI.

The nodes do not talk Bluetooth themselves. They keep a DMX universe in memory and send it as Art-Net
to the local blebridge (bridge\\dist\\blebridge.exe), which turns each bar's 10 channels into BLE packets
addressed by light ID. The bridge is started automatically the first time a node runs.

Per-bar footprint (same as the GDTF "Standard 10ch" mode):
  1 dimmer  2 red  3 green  4 blue  5 pattern  6-7 mode (16-bit)  8 speed  9 LEDs per group  10 control
"""
import json
import os
import socket
import subprocess
import threading
import time

# ---------------------------------------------------------------- bridge location and config

def _bridge_dir():
    env = os.environ.get("SYNCLIGHTS_BRIDGE_DIR")
    home = os.path.expanduser("~")
    for d in (env,
              os.path.join(home, "Downloads", "SynkittSyncLights", "bridge", "dist"),):
        if d and os.path.isfile(os.path.join(d, "blebridge.exe")) and os.path.isfile(os.path.join(d, "config.json")):
            return d
    return env or os.path.join(home, "Downloads", "SynkittSyncLights", "bridge", "dist")


BRIDGE_DIR = _bridge_dir()
BRIDGE_EXE = os.path.join(BRIDGE_DIR, "blebridge.exe")
BRIDGE_CFG = os.path.join(BRIDGE_DIR, "config.json")


def _load_config():
    try:
        with open(BRIDGE_CFG, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception as e:  # keep ComfyUI loading even if the bridge folder is missing
        print(f"[SyncLights] could not read {BRIDGE_CFG}: {e}")
        return {"universe": 0, "artnetPort": 6454, "maxLedsPerGroup": 40,
                "fixtures": [{"name": f"Bar {i}", "startAddress": 1 + 10 * (i - 1), "lightId": i} for i in range(1, 7)],
                "patterns": [], "modes": []}


CFG = _load_config()
FIXTURES = CFG.get("fixtures") or [{"name": "Bar 1", "startAddress": CFG.get("startAddress", 1), "lightId": CFG.get("lightId", 1)}]
BARS = [f for f in FIXTURES if int(f.get("lightId", 1)) != 255]          # individual bars, in config order
ALL_FIXTURE = next((f for f in FIXTURES if int(f.get("lightId", 1)) == 255), None)
MAX_GROUP = int(CFG.get("maxLedsPerGroup", 40))

BAR_CHOICES = ["All"] + [f"{f.get('name', 'Bar')} (ID {f['lightId']})" for f in BARS]
EFFECTS = [m for m in CFG.get("modes", []) if m.get("code")]
EFFECT_CHOICES = [f"{m.get('motion', '')}: {m['name']}".strip(": ") for m in EFFECTS] or ["(no effects in config)"]
PATTERNS = [p for p in CFG.get("patterns", []) if p.get("code")]
PATTERN_CHOICES = [p["name"] for p in PATTERNS] or ["(no patterns in config)"]

# ---------------------------------------------------------------- DMX state + Art-Net sender

_lock = threading.Lock()
_dmx = bytearray(512)            # untouched bars stay all-zero, which the bridge ignores on startup
_seq = 0
_proc = None


def _default_slot():
    return [255, 0, 0, 0, 0, 0, 0, 128, _group_to_dmx(8), 0]


def _group_to_dmx(n):
    n = max(1, min(MAX_GROUP, int(n)))
    return 0 if MAX_GROUP <= 1 else round((n - 1) * 255 / (MAX_GROUP - 1))


def _speed_to_dmx(s):            # app-style speed 1..100 -> DMX 0..255
    s = max(1, min(100, int(s)))
    return round((s - 1) * 255 / 99)


def _bridge_running():
    global _proc
    if _proc is not None and _proc.poll() is None:
        return True
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq blebridge.exe", "/NH"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return "blebridge.exe" in out
    except Exception:
        return False


def _ensure_bridge():
    """Start the BLE bridge in the background if it is not already running."""
    global _proc
    if _bridge_running():
        return "bridge running"
    if not os.path.isfile(BRIDGE_EXE):
        raise RuntimeError(f"SyncLights bridge not found at {BRIDGE_EXE}. Set SYNCLIGHTS_BRIDGE_DIR.")
    log = open(os.path.join(BRIDGE_DIR, "bridge_comfy.log"), "a", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    _proc = subprocess.Popen([BRIDGE_EXE, "bridge", BRIDGE_CFG], cwd=BRIDGE_DIR,
                             stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
    time.sleep(1.5)              # let it bind its sockets before the first frame
    return "bridge started"


def _send_artnet():
    global _seq
    _seq = (_seq % 255) + 1
    uni = int(CFG.get("universe", 0))
    pkt = (b"Art-Net\x00" + bytes([0x00, 0x50, 0, 14, _seq, 0, uni & 0xFF, (uni >> 8) & 0x7F, 0x02, 0x00]) + bytes(_dmx))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.sendto(pkt, ("127.0.0.1", int(CFG.get("artnetPort", 6454))))


def _targets(bar):
    if bar == "All":
        return BARS
    return [BARS[BAR_CHOICES.index(bar) - 1]]


def _apply(bar, **ch):
    """Write channel values for the chosen bar(s) and push the universe to the bridge."""
    status = _ensure_bridge()
    names = {"dim": 0, "r": 1, "g": 2, "b": 3, "pattern": 4, "mode_hi": 5, "mode_lo": 6, "speed": 7, "group": 8, "control": 9}
    with _lock:
        for f in _targets(bar):
            base = int(f["startAddress"]) - 1
            if not any(_dmx[base:base + 10]):                      # first touch: fill sensible defaults
                _dmx[base:base + 10] = bytes(_default_slot())
            for k, v in ch.items():
                _dmx[base + names[k]] = max(0, min(255, int(v)))
        _send_artnet()
    return status


def _always():
    return float("nan")          # re-send every time the workflow is queued


# ---------------------------------------------------------------- nodes

class SyncLightsColor:
    """Solid color on one bar or all bars."""
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "bar": (BAR_CHOICES,),
            "red": ("INT", {"default": 255, "min": 0, "max": 255}),
            "green": ("INT", {"default": 0, "min": 0, "max": 255}),
            "blue": ("INT", {"default": 0, "min": 0, "max": 255}),
            "brightness": ("INT", {"default": 255, "min": 0, "max": 255}),
        }}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("status",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    def run(self, bar, red, green, blue, brightness):
        st = _apply(bar, dim=brightness, r=red, g=green, b=blue, pattern=0, mode_hi=0, mode_lo=0)
        msg = f"{bar}: color {red},{green},{blue} @ {brightness} ({st})"
        return {"ui": {"text": [msg]}, "result": (msg,)}


class SyncLightsEffect:
    """One of the app's built-in effects (13 motions x color sets x direction)."""
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "bar": (BAR_CHOICES,),
            "effect": (EFFECT_CHOICES,),
            "speed": ("INT", {"default": 60, "min": 1, "max": 100}),
            "leds_per_group": ("INT", {"default": 8, "min": 1, "max": MAX_GROUP}),
            "brightness": ("INT", {"default": 255, "min": 0, "max": 255}),
        }}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("status",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    def run(self, bar, effect, speed, leds_per_group, brightness):
        if effect not in EFFECT_CHOICES or not EFFECTS:
            raise ValueError("No effects available; check the bridge config.json.")
        v = int(EFFECTS[EFFECT_CHOICES.index(effect)]["dmxFrom"])
        st = _apply(bar, dim=brightness, pattern=0, mode_hi=v >> 8, mode_lo=v & 0xFF,
                    speed=_speed_to_dmx(speed), group=_group_to_dmx(leds_per_group))
        msg = f"{bar}: {effect}, speed {speed}, {leds_per_group} LEDs/group ({st})"
        return {"ui": {"text": [msg]}, "result": (msg,)}


class SyncLightsPattern:
    """Whole-bar patterns (Rainbow, 7 Colors Wave, Forward Rainbow, ...)."""
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "bar": (BAR_CHOICES,),
            "pattern": (PATTERN_CHOICES,),
            "speed": ("INT", {"default": 60, "min": 1, "max": 100}),
            "brightness": ("INT", {"default": 255, "min": 0, "max": 255}),
        }}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("status",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    def run(self, bar, pattern, speed, brightness):
        if pattern not in PATTERN_CHOICES or not PATTERNS:
            raise ValueError("No patterns available; check the bridge config.json.")
        v = int(PATTERNS[PATTERN_CHOICES.index(pattern)]["dmxFrom"])
        st = _apply(bar, dim=brightness, pattern=v, mode_hi=0, mode_lo=0, speed=_speed_to_dmx(speed))
        msg = f"{bar}: pattern {pattern}, speed {speed} ({st})"
        return {"ui": {"text": [msg]}, "result": (msg,)}


class SyncLightsPower:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"bar": (BAR_CHOICES,), "power": (["on", "off"],)}}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("status",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    def run(self, bar, power):
        st = _apply(bar, control=20 if power == "on" else 10)
        msg = f"{bar}: power {power} ({st})"
        return {"ui": {"text": [msg]}, "result": (msg,)}


class SyncLightsImageToBars:
    """Color every bar from an image: the image is cut into one strip per bar and each strip's average
    color goes to that bar. Feed it a generated image to light the room to match it."""
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "image": ("IMAGE",),
            "layout": (["columns (left to right)", "rows (top to bottom)"],),
            "saturation": ("FLOAT", {"default": 1.3, "min": 0.0, "max": 3.0, "step": 0.05}),
            "brightness": ("INT", {"default": 255, "min": 0, "max": 255}),
        }}

    RETURN_TYPES = ("IMAGE", "STRING")
    RETURN_NAMES = ("image", "colors")
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    def run(self, image, layout, saturation, brightness):
        frame = image[0]                       # (H, W, 3) floats 0..1; first image of a batch
        n = max(1, len(BARS))
        h, w = int(frame.shape[0]), int(frame.shape[1])
        colors = []
        for i in range(n):
            if layout.startswith("columns"):
                strip = frame[:, (i * w) // n:max((i * w) // n + 1, ((i + 1) * w) // n), :3]
            else:
                strip = frame[(i * h) // n:max((i * h) // n + 1, ((i + 1) * h) // n), :, :3]
            r, g, b = [float(x) for x in strip.reshape(-1, 3).mean(0)]
            grey = (r + g + b) / 3                                   # push colors away from grey
            r, g, b = [max(0.0, min(1.0, grey + (c - grey) * saturation)) for c in (r, g, b)]
            colors.append((round(r * 255), round(g * 255), round(b * 255)))
        status = _ensure_bridge()
        with _lock:
            for f, (r, g, b) in zip(BARS, colors):
                base = int(f["startAddress"]) - 1
                if not any(_dmx[base:base + 10]):
                    _dmx[base:base + 10] = bytes(_default_slot())
                _dmx[base:base + 10] = bytes([brightness, r, g, b, 0, 0, 0, _dmx[base + 7], _dmx[base + 8], _dmx[base + 9]])
            _send_artnet()
        txt = ", ".join(f"{f.get('name')}=#{r:02X}{g:02X}{b:02X}" for f, (r, g, b) in zip(BARS, colors))
        return {"ui": {"text": [f"{txt} ({status})"]}, "result": (image, txt)}


class SyncLightsDance:
    """A built-in light show: rainbow chases across the bars, a bouncing bar, and the bars' own effects
    broadcast to all of them at once. Runs for `duration_seconds`, looping the routine, then ends on a look."""

    ROUTINES = ["full show", "rainbow chase", "bounce", "effects only"]
    ENDINGS = ["white", "rainbow", "off", "leave as is"]
    SHOW_EFFECTS = [("Rainbow: RGB Rainbow", 85, 8), ("Wave: 7 Colors Wave", 80, 8),
                    ("Meteor: 7 Colors Stretch Out", 90, 8), ("Running: Mirror RGB Running", 85, 12),
                    ("Stack: 7 Colors Stack", 95, 8), ("Strobe: 7 Colors Fast Strobe", 95, 8)]

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {
            "routine": (cls.ROUTINES,),
            "duration_seconds": ("INT", {"default": 60, "min": 10, "max": 1800}),
            "step_seconds": ("FLOAT", {"default": 0.4, "min": 0.3, "max": 3.0, "step": 0.05,
                                       "tooltip": "Time per chase/bounce step. Bluetooth tops out near 0.35 s."}),
            "effect_seconds": ("INT", {"default": 7, "min": 3, "max": 60}),
            "bounce_red": ("INT", {"default": 0, "min": 0, "max": 255}),
            "bounce_green": ("INT", {"default": 120, "min": 0, "max": 255}),
            "bounce_blue": ("INT", {"default": 255, "min": 0, "max": 255}),
            "ending": (cls.ENDINGS,),
        }}

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("status",)
    FUNCTION = "run"
    OUTPUT_NODE = True
    CATEGORY = "SyncLights"
    IS_CHANGED = classmethod(lambda cls, **kw: _always())

    # -- helpers
    @staticmethod
    def _bar(i, r, g, b, dim=255):
        f = BARS[i]
        base = int(f["startAddress"]) - 1
        with _lock:
            speed, group = _dmx[base + 7] or 128, _dmx[base + 8] or _group_to_dmx(8)
            _dmx[base:base + 10] = bytes([dim, r, g, b, 0, 0, 0, speed, group, 0])
            _send_artnet()

    @staticmethod
    def _all_effect(name_end, speed, group):
        e = next((x for x in EFFECTS if f"{x.get('motion', '')}: {x['name']}".endswith(name_end)), None)
        if e is None:
            return None
        v = int(e["dmxFrom"])
        targets = [ALL_FIXTURE] if ALL_FIXTURE else BARS          # one broadcast to ID 255 when configured
        with _lock:
            for f in targets:
                base = int(f["startAddress"]) - 1
                _dmx[base:base + 10] = bytes([255, 0, 0, 0, 0, v >> 8, v & 0xFF, _speed_to_dmx(speed), _group_to_dmx(group), 0])
            _send_artnet()
        return e["name"]

    @staticmethod
    def _hue(h):
        import colorsys
        r, g, b = colorsys.hsv_to_rgb(h % 1.0, 1.0, 1.0)
        return round(r * 255), round(g * 255), round(b * 255)

    def _chase(self, seconds, step, hue_step, deadline):
        t0, k = time.time(), 0
        while time.time() - t0 < seconds and time.time() < deadline:
            self._bar(k % len(BARS), *self._hue(k * hue_step))
            k += 1
            time.sleep(step)

    def _bounce(self, seconds, step, color, deadline):
        dimc = tuple(c // 12 for c in color)
        for i in range(len(BARS)):
            self._bar(i, *dimc)
        time.sleep(min(2.2, max(0.0, deadline - time.time())))
        order = list(range(len(BARS))) + list(range(len(BARS) - 2, 0, -1))
        t0, k, prev = time.time(), 0, None
        while time.time() - t0 < seconds and time.time() < deadline:
            i = order[k % len(order)]
            if prev is not None:
                self._bar(prev, *dimc)
            self._bar(i, *color)
            prev, k = i, k + 1
            time.sleep(step)

    def _effects(self, hold, deadline):
        for name, speed, group in self.SHOW_EFFECTS:
            if time.time() >= deadline:
                return
            self._all_effect(name, speed, group)
            time.sleep(max(0.0, min(hold, deadline - time.time())))

    def run(self, routine, duration_seconds, step_seconds, effect_seconds, bounce_red, bounce_green, bounce_blue, ending):
        if not BARS:
            raise RuntimeError("No bars configured in the bridge config.json.")
        st = _ensure_bridge()
        deadline = time.time() + duration_seconds
        color = (bounce_red, bounce_green, bounce_blue)
        loops = 0
        while time.time() < deadline:
            loops += 1
            if routine in ("full show", "rainbow chase"):
                self._chase(14 if routine == "full show" else duration_seconds, step_seconds, 1 / 12, deadline)
            if routine in ("full show", "effects only"):
                self._effects(effect_seconds, deadline)
            if routine in ("full show", "bounce"):
                self._bounce(10 if routine == "full show" else duration_seconds, step_seconds, color, deadline)
            if routine == "full show":
                self._chase(10, step_seconds, 1 / 6, deadline)
        if ending == "white":
            for i in range(len(BARS)):
                self._bar(i, 255, 255, 255)
        elif ending == "rainbow":
            for i in range(len(BARS)):
                self._bar(i, *self._hue(i / max(1, len(BARS))))
        elif ending == "off":
            for i in range(len(BARS)):
                self._bar(i, 0, 0, 0, 0)
        msg = f"dance: {routine}, {duration_seconds}s ({loops} pass{'es' if loops != 1 else ''}), ending {ending} ({st})"
        return {"ui": {"text": [msg]}, "result": (msg,)}


NODE_CLASS_MAPPINGS = {
    "SyncLightsDance": SyncLightsDance,
    "SyncLightsColor": SyncLightsColor,
    "SyncLightsEffect": SyncLightsEffect,
    "SyncLightsPattern": SyncLightsPattern,
    "SyncLightsPower": SyncLightsPower,
    "SyncLightsImageToBars": SyncLightsImageToBars,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "SyncLightsDance": "SyncLights Dance",
    "SyncLightsColor": "SyncLights Color",
    "SyncLightsEffect": "SyncLights Effect",
    "SyncLightsPattern": "SyncLights Pattern",
    "SyncLightsPower": "SyncLights Power",
    "SyncLightsImageToBars": "SyncLights Image to Bars",
}
