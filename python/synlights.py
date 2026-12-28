"""synlights - control Synkitt "Sync Lights" LED pixel bars from Python.

The bars never connect over Bluetooth. Every command is a legacy BLE *advertisement* carrying
23 bytes of manufacturer-specific data, exactly as the "Sync Lights" / "NeoPixels Light" phone
app sends it. This module builds those packets and broadcasts them from a Windows PC.

Use it as a library::

    from synlights import SyncLights
    bars = SyncLights(light_id=SyncLights.ALL)   # 255 = every bar; 1..6 = one bar
    bars.on()
    bars.color(255, 0, 0)                        # static red
    bars.brightness(50)                          # 0..100 %
    bars.effect("Rainbow: 7 Colors Rainbow", speed=70)
    bars.for_light(3).color(0, 0, 255)           # same radio, different bar

or from the command line::

    python synlights.py --id 255 color 255 0 0
    python synlights.py --id 2 effect "Mirror Reverse RGB Wave" --speed 60 --group 8
    python synlights.py list wave
    python synlights.py selftest

Transports (picked automatically, or force with ``--transport`` / ``SyncLights(transport=...)``):

* ``WinRTTransport``  - native Windows BLE advertising through the ``winrt`` packages
  (``pip install winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections
  winrt-Windows.Devices.Bluetooth winrt-Windows.Devices.Bluetooth.Advertisement
  winrt-Windows.Storage.Streams``).
* ``BridgeExeTransport`` - shells out to ``blebridge.exe adv`` from the SynkittSyncLights project
  (no Python packages needed).
* ``DryRunTransport`` - prints packets instead of sending; for tests and development.

Only the standard library is required for building and decoding packets.

Protocol (reverse-engineered 2026-11-30, see the project README for the full write-up):

* Android "company id" in front of the data = 16-bit send sequence; the bar drops a repeat.
* bytes 0-5  header 6D B6 43 D5 AE 0E
* byte  6    light ID XOR 0x04 (ID 1 -> 05, 2 -> 06, 255 -> FB)
* byte  7    rolling counter 0x80..0x83 (selects the XOR key for the payload)
* byte  8    packet type: E1 color/effect, E2 power, E4 arm, EE brightness, EF live preview
* bytes 9-20 12-byte payload XORed with the per-counter key
* bytes 21-22 CRC-16 (reflected poly 0x1021, init 0) over bytes 0-20, XOR 0x0E5E, little-endian
"""
from __future__ import annotations

import argparse
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

__all__ = [
    "SyncLights", "Effect", "EFFECTS", "MOTIONS", "PATTERNS", "COLOR_NAMES",
    "find_effect", "effects_for_motion",
    "build_packet", "decode_packet", "crc16", "speed_byte", "dim_byte", "parse_color", "config_payload", "COLOR_ORDERS",
    "Transport", "WinRTTransport", "BridgeExeTransport", "DryRunTransport", "auto_transport",
    "ALL_LIGHTS",
]

__version__ = "1.6.0"

# ----------------------------------------------------------------------------- protocol constants

HEADER = bytes([0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E])
ALL_LIGHTS = 255

TYPE_COLOR = 0xE1      # static color, patterns and effects
TYPE_POWER = 0xE2
TYPE_ARM = 0xE4        # must be broadcast shortly before a pattern/effect packet
TYPE_CONFIG = 0xED     # "Save to Light" (ID / pixel count / color order) - see SyncLights.configure()
TYPE_DIM = 0xEE
TYPE_SYNC_SETUP = 0xF2 # Sync dialog / Sync Guide: host setup, slave setup, Cancel Sync (all carry a random key)
TYPE_E6 = 0xE6         # Control-tab toggles (seen 01 02 00 FE / 01 01 FF 01 / 01 03 FF FE ...); meaning unconfirmed
TYPE_RESET = 0xFC      # app's Settings > Reset Lights: factory-reset every powered bar (clears sync/host mode)
TYPE_LIVE = 0xEF       # color-wheel live frames

COUNTERS = (0x80, 0x81, 0x82, 0x83)

# 12-byte XOR keystream for payload bytes 9..20, one per counter value.
KEYS: Dict[int, bytes] = {
    0x80: bytes([0x0E, 0x88, 0x15, 0x1B, 0x6B, 0x80, 0x79, 0xF0, 0xD4, 0x0C, 0xB6, 0x2E]),
    0x81: bytes([0x29, 0xED, 0xCE, 0xFD, 0xB0, 0xBA, 0x1E, 0x2A, 0xD4, 0x0C, 0xB6, 0x2E]),
    0x82: bytes([0xB0, 0xB5, 0x28, 0xFA, 0x36, 0x3D, 0x60, 0xAB, 0xD4, 0x0C, 0xB6, 0x2E]),
    0x83: bytes([0x6B, 0x53, 0xF3, 0xC0, 0x51, 0xE7, 0xA3, 0x33, 0xD4, 0x0C, 0xB6, 0x2E]),
}

PALETTE_RGB = 0x82        # three colors, tail 00 02 04
PALETTE_PAIR = 0x83       # two colors, tail indices R=0 G=2 B=4 W=6
PALETTE_SEVEN = 0x86      # seven colors, flag 01, tail 00 01 02 03 04 05

SPEED_SLOWEST = 0xFF
SPEED_FASTEST = 0x0F
DIM_FULL = 0x00
DIM_MIN = 0xFD

DEFAULT_ADVERTISE_MS = 300     # how long each packet stays on the air (160 ms missed some bars; 300 ms reached all six)
DEFAULT_GAP_MS = 20            # pause between consecutive packets
COLOR_REPEAT = 3               # the app sends static colors three times; so do we
ARM_ADVERTISE_MS = 400         # the arm packet gets a little longer, like blebridge does


# ----------------------------------------------------------------------------- packet building

def crc16(packet: Union[bytes, bytearray]) -> int:
    """CRC over bytes 0..20: reflected poly 0x1021 (0x8408), init 0, final XOR 0x0E5E."""
    c = 0
    for b in packet[:21]:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
    return c ^ 0x0E5E


def build_packet(light_id: int, counter: int, ptype: int, plain: Sequence[int]) -> bytes:
    """Assemble the 23-byte manufacturer payload for ``light_id`` from a 12-byte plain payload."""
    if not 0 <= light_id <= 255:
        raise ValueError("light_id must be 0..255")
    if counter not in KEYS:
        raise ValueError("counter must be 0x80..0x83")
    plain = bytes(plain)
    if len(plain) != 12:
        raise ValueError("plain payload must be exactly 12 bytes")
    key = KEYS[counter]
    p = bytearray(23)
    p[0:6] = HEADER
    p[6] = light_id ^ 0x04
    p[7] = counter
    p[8] = ptype & 0xFF
    for i in range(12):
        p[9 + i] = plain[i] ^ key[i]
    crc = crc16(p)
    p[21] = crc & 0xFF
    p[22] = crc >> 8
    return bytes(p)


def decode_packet(packet: Union[bytes, bytearray, str]) -> dict:
    """Take a captured 23-byte packet (bytes or hex string) apart. Handy for sniffing and tests."""
    if isinstance(packet, str):
        packet = bytes.fromhex(packet.replace("0x", "").replace(",", " ").replace(" ", ""))
    packet = bytes(packet)
    if len(packet) != 23:
        raise ValueError(f"expected 23 bytes, got {len(packet)}")
    counter = packet[7]
    key = KEYS.get(counter)
    plain = bytes(packet[9 + i] ^ key[i] for i in range(12)) if key else None
    crc = crc16(packet)
    return {
        "header_ok": packet[:6] == HEADER,
        "light_id": packet[6] ^ 0x04,
        "counter": counter,
        "type": packet[8],
        "plain": plain,
        "plain_hex": plain.hex(" ").upper() if plain else None,
        "crc_ok": (packet[21] | packet[22] << 8) == crc,
    }


def speed_byte(speed: int) -> int:
    """App-style speed 1 (slowest) .. 100 (fastest) -> protocol byte FF .. 0F."""
    speed = max(1, min(100, int(speed)))
    return SPEED_SLOWEST - round((speed - 1) * (SPEED_SLOWEST - SPEED_FASTEST) / 99)


def dim_byte(percent: int) -> int:
    """Brightness 0 .. 100 % -> protocol byte FD (dimmest) .. 00 (full)."""
    percent = max(0, min(100, int(percent)))
    return round((100 - percent) * DIM_MIN / 100)


# "Save to Light" (type ED) payload: [stored ID, 00, f1, f2, 03, pixels lo, pixels hi, order(3), 00, 00].
# Captured with 300 pixels (2C 01) for every bar; the two flag bytes were 00 00 on the app's stock entries and
# 01 01 on entries the user added. Order triples seen: GRB bars 00 01 00, the stock RGB "All" entry 01 00 04.
COLOR_ORDERS: Dict[str, Tuple[int, int, int]] = {"GRB": (0x00, 0x01, 0x00), "RGB": (0x01, 0x00, 0x04)}
MAX_PIXELS = 65535


def config_payload(stored_id: int, pixels: int, order: str = "GRB", flags: Tuple[int, int] = (1, 1)) -> bytes:
    """Plain payload of the config packet that writes ID, pixel count and color order into a bar."""
    if not 1 <= stored_id <= 255:
        raise ValueError("stored_id must be 1..255")
    if not 1 <= pixels <= MAX_PIXELS:
        raise ValueError(f"pixels must be 1..{MAX_PIXELS}")
    key = order.strip().upper()
    if key not in COLOR_ORDERS:
        raise ValueError(f"order must be one of {', '.join(COLOR_ORDERS)}")
    o = COLOR_ORDERS[key]
    return bytes([stored_id, 0x00, flags[0] & 0xFF, flags[1] & 0xFF, 0x03, pixels & 0xFF, pixels >> 8,
                  o[0], o[1], o[2], 0x00, 0x00])


COLOR_NAMES: Dict[str, Tuple[int, int, int]] = {
    "red": (255, 0, 0), "green": (0, 255, 0), "blue": (0, 0, 255), "white": (255, 255, 255),
    "yellow": (255, 255, 0), "cyan": (0, 255, 255), "magenta": (255, 0, 255), "orange": (255, 100, 0),
    "pink": (255, 40, 120), "purple": (128, 0, 255), "warm": (255, 170, 80), "black": (0, 0, 0), "off": (0, 0, 0),
}


def parse_color(value: Union[str, Sequence[int]]) -> Tuple[int, int, int]:
    """Accept 'red', '#ff8800', 'ff8800', '255,136,0', '255 136 0' or an (r, g, b) sequence."""
    if not isinstance(value, str):
        r, g, b = value
        return _clamp8(r), _clamp8(g), _clamp8(b)
    s = value.strip().lower()
    if s in COLOR_NAMES:
        return COLOR_NAMES[s]
    h = s.lstrip("#")
    if len(h) == 6 and all(c in "0123456789abcdef" for c in h):
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    parts = [p for p in s.replace(",", " ").split() if p]
    if len(parts) == 3:
        return tuple(_clamp8(int(p)) for p in parts)  # type: ignore[return-value]
    raise ValueError(f"cannot parse color {value!r}")


def _clamp8(v) -> int:
    return max(0, min(255, int(v)))


# ----------------------------------------------------------------------------- effect catalog

@dataclass(frozen=True)
class Effect:
    """One entry of the app's Mode tab, as captured off the air.

    ``flag``/``code``/``palette``/``group``/``tail`` are the plain payload bytes 9, 10, 12, 14 and 15-20.
    ``group`` is the LEDs-per-group value the capture happened to use; callers normally override it.
    """
    motion: str
    name: str
    flag: int
    code: int
    palette: int
    group: int
    tail: str          # 6 bytes, hex

    @property
    def full_name(self) -> str:
        return f"{self.motion}: {self.name}"

    def payload(self, speed: int = 50, group: Optional[int] = None) -> bytes:
        g = self.group if group is None else max(1, min(255, int(group)))
        return bytes([self.flag, self.code, speed_byte(speed), self.palette, 0x00, g]) + bytes.fromhex(self.tail)


def E(motion, name, flag, code, palette, group, tail) -> Effect:  # short constructor for the table below
    return Effect(motion, name, flag, code, palette, group, tail)


# Captured from the app's Mode tab (captures/submodes.tsv), one line per wheel position.
# Motions in the app's wheel order: Rainbow, Running, Wave, Tailing, Stretch, Meteor, Pull-Close,
# Stack, Stack-Pop, Fade, Flash, Smooth, Strobe.
EFFECTS: List[Effect] = [
    E("Rainbow", "RGB Rainbow", 0x00, 0x90, 0x82, 0x08, "000204000000"),
    E("Rainbow", "Reverse RGB Rainbow", 0x00, 0x10, 0x82, 0x08, "000204000000"),
    E("Rainbow", "Mirror Reverse RGB Rainbow", 0x00, 0xA1, 0x82, 0x08, "000204000000"),
    E("Rainbow", "7 Colors Rainbow", 0x01, 0x90, 0x86, 0x08, "000102030405"),
    E("Rainbow", "Reverse 7 Colors Rainbow", 0x01, 0x10, 0x86, 0x08, "000102030405"),
    E("Rainbow", "Mirror 7 Colors Rainbow", 0x01, 0x21, 0x86, 0x08, "000102030405"),
    E("Rainbow", "Mirror Reverse 7 Colors Rainbow", 0x01, 0xA1, 0x86, 0x08, "000102030405"),
    E("Rainbow", "RB Rainbow", 0x00, 0x90, 0x83, 0x08, "000400000000"),
    E("Rainbow", "Reverse RB Rainbow", 0x00, 0x10, 0x83, 0x08, "000400000000"),
    E("Rainbow", "Mirror Reverse RB Rainbow", 0x00, 0xA1, 0x83, 0x08, "000400000000"),
    E("Rainbow", "RG Rainbow", 0x00, 0x90, 0x83, 0x08, "000200000000"),
    E("Rainbow", "Reverse RG Rainbow", 0x00, 0x10, 0x83, 0x08, "000200000000"),
    E("Rainbow", "Mirror Reverse RG Rainbow", 0x00, 0xA1, 0x83, 0x08, "000200000000"),
    E("Rainbow", "GB Rainbow", 0x00, 0x90, 0x83, 0x08, "020400000000"),
    E("Rainbow", "Reverse GB Rainbow", 0x00, 0x10, 0x83, 0x08, "020400000000"),
    E("Rainbow", "Mirror Reverse GB Rainbow", 0x00, 0xA1, 0x83, 0x08, "020400000000"),
    E("Running", "RGB Running", 0x00, 0x11, 0x82, 0x08, "000204000000"),
    E("Running", "Reverse RGB Running", 0x00, 0x91, 0x82, 0x08, "000204000000"),
    E("Running", "Mirror RGB Running", 0x00, 0x22, 0x82, 0x08, "000204000000"),
    E("Running", "7 Colors Running", 0x01, 0x11, 0x86, 0x08, "000102030405"),
    E("Running", "Reverse 7 Colors Running", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Running", "Mirror 7 Colors Running", 0x01, 0x22, 0x86, 0x08, "000102030405"),
    E("Running", "Mirror Reverse 7 Colors Running", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Running", "RB Running", 0x00, 0x11, 0x83, 0x08, "000400000000"),
    E("Running", "Reverse RB Running", 0x00, 0x91, 0x83, 0x08, "000400000000"),
    E("Running", "Mirror RB Running", 0x00, 0x22, 0x83, 0x08, "000400000000"),
    E("Running", "RG Running", 0x00, 0x11, 0x83, 0x08, "000200000000"),
    E("Running", "Reverse RG Running", 0x00, 0x91, 0x83, 0x08, "000200000000"),
    E("Running", "GB Running", 0x00, 0x11, 0x83, 0x08, "020400000000"),
    E("Running", "Reverse GB Running", 0x00, 0x91, 0x83, 0x08, "020400000000"),
    E("Running", "Mirror GB Running", 0x00, 0x22, 0x83, 0x08, "020400000000"),
    E("Running", "WB Running", 0x00, 0x11, 0x83, 0x08, "062700000000"),
    E("Running", "Reverse WB Running", 0x00, 0x91, 0x83, 0x08, "062700000000"),
    E("Running", "Mirror WB Running", 0x00, 0x22, 0x83, 0x08, "062700000000"),
    E("Tailing", "RGB Tailing", 0x00, 0x19, 0x82, 0x08, "000204000000"),
    E("Tailing", "Reverse RGB Tailing", 0x00, 0x99, 0x82, 0x08, "000204000000"),
    E("Wave", "RGB Wave", 0x00, 0x92, 0x82, 0x08, "000204000000"),
    E("Wave", "Reverse RGB Wave", 0x00, 0x12, 0x82, 0x08, "000204000000"),
    E("Wave", "Mirror Reverse RGB Wave", 0x00, 0xB1, 0x82, 0x08, "000204000000"),
    E("Wave", "7 Colors Wave", 0x01, 0x92, 0x86, 0x08, "000102030405"),
    E("Wave", "Reverse 7 Colors Wave", 0x01, 0x12, 0x86, 0x08, "000102030405"),
    E("Wave", "Mirror 7 Colors Wave", 0x01, 0x31, 0x86, 0x08, "000102030405"),
    E("Wave", "Mirror Reverse 7 Colors Wave", 0x01, 0xB1, 0x86, 0x08, "000102030405"),
    E("Wave", "RB Wave", 0x00, 0x92, 0x83, 0x08, "000400000000"),
    E("Wave", "Reverse RB Wave", 0x00, 0x12, 0x83, 0x08, "000400000000"),
    E("Wave", "Mirror Reverse RB Wave", 0x00, 0xB1, 0x83, 0x08, "000400000000"),
    E("Wave", "RG Wave", 0x00, 0x92, 0x83, 0x08, "000200000000"),
    E("Wave", "Reverse RG Wave", 0x00, 0x12, 0x83, 0x08, "000200000000"),
    E("Wave", "Mirror Reverse RG Wave", 0x00, 0xB1, 0x83, 0x08, "000200000000"),
    E("Wave", "GB Wave", 0x00, 0x92, 0x83, 0x08, "020400000000"),
    E("Wave", "Reverse GB Wave", 0x00, 0x12, 0x83, 0x08, "020400000000"),
    E("Wave", "Mirror Reverse GB Wave", 0x00, 0xB1, 0x83, 0x08, "020400000000"),
    E("Wave", "White Wave", 0x00, 0x92, 0x83, 0x08, "062700000000"),
    E("Wave", "Reverse White Wave", 0x00, 0x12, 0x83, 0x08, "062700000000"),
    E("Wave", "Mirror Reverse White Wave", 0x00, 0xB1, 0x83, 0x08, "062700000000"),
    E("Tailing", "Mirror Reverse RGB Tailing", 0x00, 0xB2, 0x82, 0x08, "000204000000"),
    E("Tailing", "7 Colors Tailing", 0x01, 0x19, 0x86, 0x08, "000102030405"),
    E("Tailing", "Reverse 7 Colors Tailing", 0x01, 0x99, 0x86, 0x08, "000102030405"),
    E("Tailing", "Mirror 7 Colors Tailing", 0x01, 0x32, 0x86, 0x08, "000102030405"),
    E("Tailing", "Mirror Reverse 7 Colors Tailing", 0x01, 0xB2, 0x86, 0x08, "000102030405"),
    E("Tailing", "RB Tailing", 0x00, 0x19, 0x83, 0x08, "000400000000"),
    E("Tailing", "Reverse RB Tailing", 0x00, 0x99, 0x83, 0x08, "000400000000"),
    E("Tailing", "Mirror Reverse RB Tailing", 0x00, 0xB2, 0x83, 0x08, "000400000000"),
    E("Tailing", "RG Tailing", 0x00, 0x19, 0x83, 0x08, "000200000000"),
    E("Tailing", "Reverse RG Tailing", 0x00, 0x99, 0x83, 0x08, "000200000000"),
    E("Tailing", "Mirror Reverse RG Tailing", 0x00, 0xB2, 0x83, 0x08, "000200000000"),
    E("Tailing", "GB Tailing", 0x00, 0x19, 0x83, 0x08, "020400000000"),
    E("Tailing", "Reverse GB Tailing", 0x00, 0x99, 0x83, 0x08, "020400000000"),
    E("Tailing", "Mirror Reverse GB Tailing", 0x00, 0xB2, 0x83, 0x08, "020400000000"),
    E("Tailing", "White Tailing", 0x00, 0x19, 0x83, 0x08, "062700000000"),
    E("Tailing", "Reverse White Tailing", 0x00, 0x99, 0x83, 0x08, "062700000000"),
    E("Tailing", "Mirror Reverse White Tailing", 0x00, 0xB2, 0x83, 0x08, "062700000000"),
    E("Stretch", "RGB Stretch", 0x00, 0x13, 0x82, 0x08, "000204000000"),
    E("Stretch", "7 Colors Stretch", 0x01, 0x13, 0x86, 0x08, "000102030405"),
    E("Stretch", "Reverse 7 Colors Stretch", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Stretch", "RGB Rainbow Stretch", 0x00, 0x23, 0x82, 0x08, "000204000000"),
    E("Stretch", "Reverse RGB Rainbow Stretch", 0x00, 0xA3, 0x82, 0x08, "000204000000"),
    E("Stretch", "7 Colors Rainbow Stretch", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Stretch", "Reverse 7 Colors Rainbow Stretch", 0x01, 0xA3, 0x86, 0x08, "000102030405"),
    E("Stretch", "RGB Running Stretch", 0x00, 0x33, 0x82, 0x08, "000204000000"),
    E("Stretch", "7 Colors Running Stretch", 0x01, 0x33, 0x86, 0x08, "000102030405"),
    E("Stretch", "Reverse 7 Colors Running Stretch", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Stretch", "RGB Wave Stretch", 0x00, 0x43, 0x82, 0x08, "000204000000"),
    E("Stretch", "Reverse RGB Wave Stretch", 0x00, 0xC3, 0x82, 0x08, "000204000000"),
    E("Stretch", "7 Colors Wave Stretch", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Stretch", "Reverse 7 Colors Wave Stretch", 0x01, 0xC3, 0x86, 0x08, "000102030405"),
    E("Stretch", "RGB Tailing Stretch", 0x00, 0x53, 0x82, 0x08, "000204000000"),
    E("Stretch", "7 Colors Tailing Stretch", 0x01, 0x53, 0x86, 0x08, "000102030405"),
    E("Stretch", "Reverse 7 Colors Tailing Stretch", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Meteor", "RGB Stretch Out", 0x00, 0x94, 0x82, 0x08, "000204000000"),
    E("Meteor", "Reverse RGB Stretch Out", 0x00, 0x94, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror RGB Stretch Out", 0x00, 0x1A, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror Reverse RGB Stretch Out", 0x00, 0x9A, 0x82, 0x08, "000204000000"),
    E("Meteor", "7 Colors Stretch Out", 0x01, 0x14, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse 7 Colors Stretch Out", 0x01, 0x94, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror 7 Colors Stretch Out", 0x01, 0x1A, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror Reverse 7 Colors Stretch Out", 0x01, 0x9A, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse RGB Rainbow Stretch Out", 0x00, 0xA4, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror RGB Rainbow Stretch Out", 0x00, 0x2A, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror Reverse RGB Rainbow Stretch Out", 0x00, 0xAA, 0x82, 0x08, "000204000000"),
    E("Meteor", "7 Colors Rainbow Stretch Out", 0x01, 0x24, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse 7 Colors Rainbow Stretch Out", 0x01, 0xA4, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror 7 Colors Rainbow Stretch Out", 0x01, 0x2A, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror Reverse 7 Colors Rainbow Stretch Out", 0x01, 0xAA, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse RGB Running Stretch Out", 0x00, 0xB4, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror RGB Running Stretch Out", 0x00, 0x3A, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror Reverse RGB Running Stretch Out", 0x00, 0xBA, 0x82, 0x08, "000204000000"),
    E("Meteor", "7 Colors Running Stretch Out", 0x01, 0x34, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse 7 Colors Running Stretch Out", 0x01, 0xB4, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror 7 Colors Running Stretch Out", 0x01, 0x3A, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror Reverse 7 Colors Running Stretch Out", 0x01, 0xBA, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse RGB Wave Stretch Out", 0x00, 0xC4, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror RGB Wave Stretch Out", 0x00, 0x4A, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror Reverse RGB Wave Stretch Out", 0x00, 0xCA, 0x82, 0x08, "000204000000"),
    E("Meteor", "7 Colors Wave Stretch Out", 0x01, 0x44, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse 7 Colors Wave Stretch Out", 0x01, 0xC4, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror 7 Colors Wave Stretch Out", 0x01, 0x4A, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror Reverse 7 Colors Wave Stretch Out", 0x01, 0xCA, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse RGB Tailing Stretch Out", 0x00, 0xD4, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror RGB Tailing Stretch Out", 0x00, 0x5A, 0x82, 0x08, "000204000000"),
    E("Meteor", "Mirror Reverse RGB Tailing Stretch Out", 0x00, 0xDA, 0x82, 0x08, "000204000000"),
    E("Meteor", "7 Colors Tailing Stretch Out", 0x01, 0x54, 0x86, 0x08, "000102030405"),
    E("Meteor", "Reverse 7 Colors Tailing Stretch Out", 0x01, 0xD4, 0x86, 0x08, "000102030405"),
    E("Meteor", "Mirror 7 Colors Tailing Stretch Out", 0x00, 0x3B, 0x01, 0x00, "000000000000"),
    E("Meteor", "Mirror Reverse 7 Colors Tailing Stretch Out", 0x01, 0xDA, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "RGB Pull-Close", 0x00, 0x98, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "Reverse RGB Pull-Close", 0x00, 0x98, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "7 Colors Pull-Close", 0x01, 0x18, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse 7 Colors Pull-Close", 0x01, 0x98, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "RGB Rainbow Pull-Close", 0x00, 0x28, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "Reverse RGB Rainbow Pull-Close", 0x00, 0xA8, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "7 Colors Rainbow Pull-Close", 0x01, 0x28, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse 7 Colors Rainbow Pull-Close", 0x01, 0xA8, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse RGB Running Pull-Close", 0x00, 0xB8, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "7 Colors Running Pull-Close", 0x01, 0x38, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse 7 Colors Running Pull-Close", 0x01, 0xB8, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "RGB Wave Pull-Close", 0x00, 0x48, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "Reverse RGB Wave Pull-Close", 0x00, 0xC8, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "7 Colors Wave Pull-Close", 0x01, 0x48, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse 7 Colors Wave Pull-Close", 0x01, 0xC8, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse RGB Tailing Pull-Close", 0x00, 0xD8, 0x82, 0x08, "000204000000"),
    E("Pull-Close", "7 Colors Tailing Pull-Close", 0x01, 0x58, 0x86, 0x08, "000102030405"),
    E("Pull-Close", "Reverse 7 Colors Tailing Pull-Close", 0x01, 0xD8, 0x86, 0x08, "000102030405"),
    E("Stack", "RGB Stack", 0x00, 0x16, 0x82, 0x08, "000204000000"),
    E("Stack", "Reverse RGB Stack", 0x00, 0x96, 0x82, 0x08, "000204000000"),
    E("Stack", "Mirror Reverse RGB Stack", 0x00, 0x9B, 0x82, 0x08, "000204000000"),
    E("Stack", "Mirror RGB Stack", 0x00, 0x1B, 0x82, 0x1A, "000204000000"),
    E("Stack", "7 Colors Stack", 0x01, 0x16, 0x86, 0x1A, "000102030405"),
    E("Stack", "Reverse 7 Colors Stack", 0x01, 0x96, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror 7 Colors Stack", 0x01, 0x1B, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror Reverse 7 Colors Stack", 0x01, 0x9B, 0x86, 0x1A, "000102030405"),
    E("Stack", "RGB Rainbow Stack", 0x00, 0x26, 0x82, 0x1A, "000204000000"),
    E("Stack", "Reverse RGB Rainbow Stack", 0x00, 0xA6, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror RGB Rainbow Stack", 0x00, 0x2B, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror Reverse RGB Rainbow Stack", 0x00, 0xAB, 0x82, 0x1A, "000204000000"),
    E("Stack", "7 Colors Rainbow Stack", 0x01, 0x26, 0x86, 0x1A, "000102030405"),
    E("Stack", "Reverse 7 Colors Rainbow Stack", 0x01, 0xA6, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror 7 Colors Rainbow Stack", 0x01, 0x2B, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror Reverse 7 Colors Rainbow Stack", 0x01, 0xAB, 0x86, 0x1A, "000102030405"),
    E("Stack", "RGB Running Stack", 0x00, 0x36, 0x82, 0x1A, "000204000000"),
    E("Stack", "Reverse RGB Running Stack", 0x00, 0xB6, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror RGB Running Stack", 0x00, 0x3B, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror Reverse RGB Running Stack", 0x00, 0xBB, 0x82, 0x1A, "000204000000"),
    E("Stack", "7 Colors Running Stack", 0x01, 0x36, 0x86, 0x1A, "000102030405"),
    E("Stack", "Reverse 7 Colors Running Stack", 0x01, 0xB6, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror 7 Colors Running Stack", 0x01, 0x3B, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror Reverse 7 Colors Running Stack", 0x01, 0xBB, 0x86, 0x1A, "000102030405"),
    E("Stack", "RGB Wave Stack", 0x00, 0x46, 0x82, 0x1A, "000204000000"),
    E("Stack", "Reverse RGB Wave Stack", 0x00, 0xC6, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror RGB Wave Stack", 0x00, 0x4B, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror Reverse RGB Wave Stack", 0x00, 0xCB, 0x82, 0x1A, "000204000000"),
    E("Stack", "7 Colors Wave Stack", 0x01, 0x46, 0x86, 0x1A, "000102030405"),
    E("Stack", "Reverse 7 Colors Wave Stack", 0x01, 0xC6, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror 7 Colors Wave Stack", 0x01, 0x4B, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror Reverse 7 Colors Wave Stack", 0x01, 0xCB, 0x86, 0x1A, "000102030405"),
    E("Stack", "RGB Tailing Stack", 0x00, 0x56, 0x82, 0x1A, "000204000000"),
    E("Stack", "Reverse RGB Tailing Stack", 0x00, 0xD6, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror RGB Tailing Stack", 0x00, 0x5B, 0x82, 0x1A, "000204000000"),
    E("Stack", "Mirror Reverse RGB Tailing Stack", 0x00, 0xDB, 0x82, 0x1A, "000204000000"),
    E("Stack", "7 Colors Tailing Stack", 0x01, 0x56, 0x86, 0x1A, "000102030405"),
    E("Stack", "Reverse 7 Colors Tailing Stack", 0x01, 0xD6, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror 7 Colors Tailing Stack", 0x01, 0x5B, 0x86, 0x1A, "000102030405"),
    E("Stack", "Mirror Reverse 7 Colors Tailing Stack", 0x01, 0xDB, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "RGB Stack-Pop", 0x00, 0x17, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Reverse RGB Stack-Pop", 0x00, 0x97, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror RGB Stack-Pop", 0x00, 0x1C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror Reverse RGB Stack-Pop", 0x00, 0x9C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "7 Colors Stack-Pop", 0x01, 0x17, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Reverse 7 Colors Stack-Pop", 0x01, 0x97, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror 7 Colors Stack-Pop", 0x01, 0x1C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror Reverse 7 Colors Stack-Pop", 0x01, 0x9C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "RGB Rainbow Stack-Pop", 0x00, 0x27, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Reverse RGB Rainbow Stack-Pop", 0x00, 0xA7, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror RGB Rainbow Stack-Pop", 0x00, 0x2C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror Reverse RGB Rainbow Stack-Pop", 0x00, 0xAC, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "7 Colors Rainbow Stack-Pop", 0x01, 0x27, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Reverse 7 Colors Rainbow Stack-Pop", 0x01, 0xA7, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror 7 Colors Rainbow Stack-Pop", 0x01, 0x2C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror Reverse 7 Colors Rainbow Stack-Pop", 0x01, 0xAC, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "RGB Running Stack-Pop", 0x00, 0x37, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Reverse RGB Running Stack-Pop", 0x00, 0xB7, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror RGB Running Stack-Pop", 0x00, 0x3C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror Reverse RGB Running Stack-Pop", 0x00, 0xBC, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "7 Colors Running Stack-Pop", 0x01, 0x37, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Reverse 7 Colors Running Stack-Pop", 0x01, 0xB7, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror 7 Colors Running Stack-Pop", 0x01, 0x3C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror Reverse 7 Colors Running Stack-Pop", 0x01, 0xBC, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "RGB Wave Stack-Pop", 0x00, 0x47, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Reverse RGB Wave Stack-Pop", 0x00, 0xC7, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror RGB Wave Stack-Pop", 0x00, 0x4C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "7 Colors Wave Stack-Pop", 0x01, 0x47, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Reverse 7 Colors Wave Stack-Pop", 0x01, 0xC7, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror 7 Colors Wave Stack-Pop", 0x01, 0x4C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror Reverse 7 Colors Wave Stack-Pop", 0x01, 0xCC, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "RGB Tailing Stack-Pop", 0x00, 0x57, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Reverse RGB Tailing Stack-Pop", 0x00, 0xD7, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror RGB Tailing Stack-Pop", 0x00, 0x5C, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "Mirror Reverse RGB Tailing Stack-Pop", 0x00, 0xDC, 0x82, 0x1A, "000204000000"),
    E("Stack-Pop", "7 Colors Tailing Stack-Pop", 0x01, 0x57, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Reverse 7 Colors Tailing Stack-Pop", 0x01, 0xD7, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror 7 Colors Tailing Stack-Pop", 0x01, 0x5C, 0x86, 0x1A, "000102030405"),
    E("Stack-Pop", "Mirror Reverse 7 Colors Tailing Stack-Pop", 0x01, 0xDC, 0x86, 0x1A, "000102030405"),
    E("Fade", "RGB Fast Fade", 0x00, 0x02, 0x82, 0x7F, "000204000000"),
    E("Fade", "YPC Fast Fade", 0x00, 0x02, 0x82, 0x7F, "010305000000"),
    E("Fade", "6 Colors Fast Fade", 0x00, 0x02, 0x87, 0x7F, "000102030405"),
    E("Fade", "7 Colors Fast Fade", 0x01, 0x02, 0x86, 0x7F, "000102030405"),
    E("Fade", "RGB Fade", 0x00, 0x02, 0x82, 0x7F, "000204000000"),
    E("Fade", "YPC Fade", 0x00, 0x02, 0x82, 0x7F, "010305000000"),
    E("Fade", "7 Colors Fade", 0x01, 0x02, 0x86, 0x7F, "000102030405"),
    E("Fade", "RG Fade", 0x00, 0x02, 0x83, 0x7F, "000200000000"),
    E("Fade", "GB Fade", 0x00, 0x02, 0x83, 0x7F, "020400000000"),
    E("Fade", "RW Fade", 0x00, 0x02, 0x83, 0x7F, "000600000000"),
    E("Fade", "GW Fade", 0x00, 0x02, 0x83, 0x7F, "020600000000"),
    E("Fade", "YP Fade", 0x00, 0x02, 0x83, 0x7F, "010500000000"),
    E("Fade", "YC Fade", 0x00, 0x02, 0x83, 0x7F, "010300000000"),
    E("Fade", "PC Fade", 0x00, 0x02, 0x83, 0x7F, "030500000000"),
    E("Flash", "RGB Fast Flash", 0x00, 0x01, 0x82, 0x7F, "000204000000"),
    E("Flash", "YPC Fast Flash", 0x00, 0x01, 0x82, 0x7F, "010305000000"),
    E("Flash", "6 Colors Fast Flash", 0x00, 0x01, 0x87, 0x7F, "000102030405"),
    E("Flash", "7 Colors Fast Flash", 0x01, 0x01, 0x86, 0x7F, "000102030405"),
    E("Flash", "RGB Flash", 0x00, 0x01, 0x82, 0x7F, "000204000000"),
    E("Flash", "YPC Flash", 0x00, 0x01, 0x82, 0x7F, "010305000000"),
    E("Flash", "6 Colors Flash", 0x00, 0x01, 0x87, 0x7F, "000102030405"),
    E("Flash", "7 Colors Flash", 0x01, 0x01, 0x86, 0x7F, "000102030405"),
    E("Flash", "RG Flash", 0x00, 0x01, 0x83, 0x7F, "000200000000"),
    E("Flash", "RB Flash", 0x00, 0x01, 0x83, 0x7F, "000400000000"),
    E("Flash", "GB Flash", 0x00, 0x01, 0x83, 0x7F, "020400000000"),
    E("Flash", "RW Flash", 0x00, 0x01, 0x83, 0x7F, "000600000000"),
    E("Flash", "GW Flash", 0x00, 0x01, 0x83, 0x7F, "020600000000"),
    E("Flash", "BW Flash", 0x00, 0x01, 0x83, 0x7F, "040600000000"),
    E("Flash", "YP Flash", 0x00, 0x01, 0x83, 0x7F, "010500000000"),
    E("Flash", "YC Flash", 0x00, 0x01, 0x83, 0x7F, "010300000000"),
    E("Flash", "PC Flash", 0x00, 0x01, 0x83, 0x7F, "030500000000"),
    E("Flash", "WB Flash", 0x00, 0x01, 0x83, 0x7F, "062700000000"),
    E("Smooth", "RGB Fast Smooth", 0x00, 0x04, 0x82, 0x7F, "000204000000"),
    E("Smooth", "YPC Fast Smooth", 0x00, 0x04, 0x82, 0x7F, "010305000000"),
    E("Smooth", "6 Colors Fast Smooth", 0x00, 0x04, 0x87, 0x7F, "000102030405"),
    E("Smooth", "7 Colors Fast Smooth", 0x01, 0x04, 0x86, 0x7F, "000102030405"),
    E("Smooth", "RGB Smooth", 0x00, 0x04, 0x82, 0x7F, "000204000000"),
    E("Smooth", "YPC Smooth", 0x00, 0x04, 0x82, 0x7F, "010305000000"),
    E("Smooth", "6 Colors Smooth", 0x00, 0x04, 0x87, 0x7F, "000102030405"),
    E("Smooth", "7 Colors Smooth", 0x01, 0x04, 0x86, 0x7F, "000102030405"),
    E("Smooth", "RG Smooth", 0x00, 0x04, 0x83, 0x7F, "000200000000"),
    E("Smooth", "RB Smooth", 0x00, 0x04, 0x83, 0x7F, "000400000000"),
    E("Smooth", "GB Smooth", 0x00, 0x04, 0x83, 0x7F, "020400000000"),
    E("Smooth", "RW Smooth", 0x00, 0x04, 0x83, 0x7F, "000600000000"),
    E("Smooth", "GW Smooth", 0x00, 0x04, 0x83, 0x7F, "020600000000"),
    E("Smooth", "BW Smooth", 0x00, 0x04, 0x83, 0x7F, "040600000000"),
    E("Smooth", "YP Smooth", 0x00, 0x04, 0x83, 0x7F, "010500000000"),
    E("Smooth", "YC Smooth", 0x00, 0x04, 0x83, 0x7F, "010300000000"),
    E("Smooth", "PC Smooth", 0x00, 0x04, 0x83, 0x7F, "030500000000"),
    E("Smooth", "WB Smooth", 0x00, 0x04, 0x83, 0x7F, "062700000000"),
    E("Strobe", "RGB Fast Strobe", 0x00, 0x03, 0x82, 0x7F, "000204000000"),
    E("Strobe", "YPC Fast Strobe", 0x00, 0x03, 0x82, 0x7F, "010305000000"),
    E("Strobe", "6 Colors Fast Strobe", 0x00, 0x03, 0x87, 0x7F, "000102030405"),
    E("Strobe", "7 Colors Fast Strobe", 0x01, 0x03, 0x86, 0x7F, "000102030405"),
    E("Strobe", "RGB Strobe", 0x00, 0x03, 0x82, 0x7F, "000204000000"),
    E("Strobe", "YPC Strobe", 0x00, 0x03, 0x82, 0x7F, "010305000000"),
    E("Strobe", "6 Colors Strobe", 0x00, 0x03, 0x87, 0x7F, "000102030405"),
    E("Strobe", "7 Colors Strobe", 0x01, 0x03, 0x86, 0x7F, "000102030405"),
    E("Strobe", "RG Strobe", 0x00, 0x03, 0x83, 0x7F, "000200000000"),
    E("Strobe", "RB Strobe", 0x00, 0x03, 0x83, 0x7F, "000400000000"),
    E("Strobe", "BG Strobe", 0x00, 0x03, 0x83, 0x7F, "020400000000"),
    E("Strobe", "RW Strobe", 0x00, 0x03, 0x83, 0x7F, "000600000000"),
    E("Strobe", "WG Strobe", 0x00, 0x03, 0x83, 0x7F, "020600000000"),
    E("Strobe", "WB Strobe", 0x00, 0x03, 0x83, 0x7F, "040600000000"),
    E("Strobe", "YP Strobe", 0x00, 0x03, 0x83, 0x7F, "010500000000"),
    E("Strobe", "CY Strobe", 0x00, 0x03, 0x83, 0x7F, "010300000000"),
    E("Strobe", "CP Strobe", 0x00, 0x03, 0x83, 0x7F, "030500000000"),
]

MOTIONS: List[str] = []
for _e in EFFECTS:
    if _e.motion not in MOTIONS:
        MOTIONS.append(_e.motion)

_EFFECT_INDEX: Dict[str, Effect] = {}
for _e in EFFECTS:
    _EFFECT_INDEX.setdefault(_e.full_name.lower(), _e)
    _EFFECT_INDEX.setdefault(_e.name.lower(), _e)       # first motion wins for a bare name

# Whole-bar seven-color patterns (flag 01, palette 86, tail 00..05), as the bridge config lists them.
PATTERNS: Dict[str, int] = {
    "Rainbow": 0x90,
    "7 Colors Wave": 0x92,
    "Forward Rainbow": 0xB8,
    "Pattern A2": 0xA2,
    "Pattern 33": 0x33,
}


def effects_for_motion(motion: str) -> List[Effect]:
    m = motion.lower()
    return [e for e in EFFECTS if e.motion.lower() == m]


def find_effect(name: Union[str, Effect]) -> Effect:
    """Look an effect up by 'Motion: Name', by bare name, or case-insensitive substring (unique match)."""
    if isinstance(name, Effect):
        return name
    key = name.strip().lower()
    if key in _EFFECT_INDEX:
        return _EFFECT_INDEX[key]
    hits = [e for e in EFFECTS if key in e.full_name.lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise KeyError(f"no effect matches {name!r}; try `synlights.py list {name}`")
    names = ", ".join(e.full_name for e in hits[:6])
    raise KeyError(f"{name!r} is ambiguous ({len(hits)} matches: {names}{'...' if len(hits) > 6 else ''})")


# ----------------------------------------------------------------------------- persisted counters

class _Sequencer:
    """Rolling counter (0x83 -> 0x80, wraps) and 16-bit send sequence.

    Both persist in the temp folder in the same files blebridge.exe uses, so the two tools never
    hand the bar a value it has just seen.
    """

    def __init__(self, directory: Optional[str] = None):
        d = directory or tempfile.gettempdir()
        self._counter_file = os.path.join(d, "synkitt_counter.txt")
        self._seq_file = os.path.join(d, "synkitt_seq.txt")
        self._lock = threading.Lock()

    def next_counter(self) -> int:
        with self._lock:
            c = 0x83
            try:
                with open(self._counter_file) as f:
                    c = int(f.read().strip(), 16)
            except (OSError, ValueError):
                pass
            c = 0x83 if c <= 0x80 or c > 0x83 else c - 1
            try:
                with open(self._counter_file, "w") as f:
                    f.write(f"{c:02X}")
            except OSError:
                pass
            return c

    def next_seq(self) -> int:
        with self._lock:
            try:
                with open(self._seq_file) as f:
                    s = int(f.read().strip())
            except (OSError, ValueError):
                s = random.randint(0x0C00, 0xF000)
            s = 0x0100 if s + 1 > 0xFFFF else s + 1
            try:
                with open(self._seq_file, "w") as f:
                    f.write(str(s))
            except OSError:
                pass
            return s


# ----------------------------------------------------------------------------- transports

class Transport:
    """Something that can put 23 bytes of manufacturer data on the air for ``ms`` milliseconds."""

    name = "base"

    def send(self, company: int, data: bytes, ms: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class DryRunTransport(Transport):
    """Prints what would be sent. ``sent`` keeps every packet for tests."""

    name = "dry-run"

    def __init__(self, echo: Optional[Callable[[str], None]] = print):
        self.sent: List[Tuple[int, bytes, int]] = []
        self._echo = echo

    def send(self, company: int, data: bytes, ms: int) -> None:
        self.sent.append((company, bytes(data), ms))
        if self._echo:
            self._echo(f"[dry-run] seq {company:04X} {ms:3d} ms  {data.hex(' ').upper()}")


class WinRTTransport(Transport):
    """Native Windows BLE advertising via the Python/WinRT projection (``winrt-*`` packages)."""

    name = "winrt"

    def __init__(self):
        try:
            from winrt.windows.devices.bluetooth.advertisement import (  # type: ignore
                BluetoothLEAdvertisementPublisher, BluetoothLEManufacturerData)
            from winrt.windows.storage.streams import DataWriter  # type: ignore
        except ImportError as e:  # pragma: no cover - depends on the environment
            raise ImportError(
                "WinRT Bluetooth packages missing. Install with:\n"
                "  pip install winrt-runtime winrt-Windows.Foundation winrt-Windows.Foundation.Collections "
                "winrt-Windows.Devices.Bluetooth winrt-Windows.Devices.Bluetooth.Advertisement "
                "winrt-Windows.Storage.Streams") from e
        self._Publisher = BluetoothLEAdvertisementPublisher
        self._MfrData = BluetoothLEManufacturerData
        self._DataWriter = DataWriter

    def send(self, company: int, data: bytes, ms: int) -> None:
        w = self._DataWriter()
        w.write_bytes(bytes(data))
        pub = self._Publisher()
        pub.advertisement.manufacturer_data.append(self._MfrData(company & 0xFFFF, w.detach_buffer()))
        pub.start()
        try:
            time.sleep(ms / 1000.0)
            status = pub.status
            # 0 Created, 1 Waiting, 2 Started, 3 Stopping, 4 Stopped, 5 Aborted
            if int(status) in (4, 5):
                raise RuntimeError(f"BLE publisher ended early (status {int(status)}); is Bluetooth switched on?")
        finally:
            pub.stop()


class BridgeExeTransport(Transport):
    """Uses ``blebridge.exe adv <companyHex> <datahex> [ms]`` from the SynkittSyncLights project."""

    name = "blebridge.exe"

    CANDIDATES = (
        os.environ.get("SYNCLIGHTS_BRIDGE_EXE"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "blebridge.exe"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bridge", "dist", "blebridge.exe"),
        os.path.join(os.path.expanduser("~"), "Downloads", "SynkittSyncLights", "bridge", "dist", "blebridge.exe"),
    )

    def __init__(self, exe: Optional[str] = None):
        self.exe = exe or self.locate()
        if not self.exe:
            raise FileNotFoundError("blebridge.exe not found; set SYNCLIGHTS_BRIDGE_EXE or pass exe=")

    @classmethod
    def locate(cls) -> Optional[str]:
        for c in cls.CANDIDATES:
            if c and os.path.isfile(c):
                return os.path.abspath(c)
        return shutil.which("blebridge.exe")

    def send(self, company: int, data: bytes, ms: int) -> None:
        r = subprocess.run([self.exe, "adv", f"{company:04X}", data.hex(" ").upper(), str(ms)],
                           capture_output=True, text=True, timeout=10 + ms / 1000.0)
        if r.returncode != 0:
            raise RuntimeError(f"blebridge.exe failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")


def auto_transport(prefer: str = "auto") -> Transport:
    """``auto`` tries WinRT first, then blebridge.exe. Or name one: winrt | bridge | dry."""
    prefer = (prefer or "auto").lower()
    if prefer in ("dry", "dry-run", "none"):
        return DryRunTransport()
    if prefer == "winrt":
        return WinRTTransport()
    if prefer in ("bridge", "exe", "blebridge"):
        return BridgeExeTransport()
    errors = []
    for factory in (WinRTTransport, BridgeExeTransport):
        try:
            return factory()
        except Exception as e:  # noqa: BLE001 - report every failure together
            errors.append(f"{factory.__name__}: {e}")
    raise RuntimeError("no BLE transport available:\n  " + "\n  ".join(errors))


# ----------------------------------------------------------------------------- the controller

class SyncLights:
    """Controller for one light ID (1..254) or for every bar (``SyncLights.ALL`` = 255).

    All methods broadcast immediately and return once the packet has left the air. Commands cost
    about 0.2-0.4 s each; the bars accept roughly 3 commands per second.
    """

    ALL = ALL_LIGHTS

    def __init__(self, light_id: int = 1, transport: Optional[Union[Transport, str]] = None,
                 advertise_ms: int = DEFAULT_ADVERTISE_MS, gap_ms: int = DEFAULT_GAP_MS,
                 log: Optional[Callable[[str], None]] = None, auto_arm: bool = True, rgb_light: bool = False):
        if not 1 <= light_id <= 255:
            raise ValueError("light_id must be 1..255 (255 = all bars)")
        self.light_id = light_id
        self.transport: Transport = transport if isinstance(transport, Transport) else auto_transport(transport or "auto")
        self.advertise_ms = advertise_ms
        self.gap_ms = gap_ms
        self.log = log
        self.auto_arm = auto_arm
        # The app has two device types. "NeoPixels Light" (default) sends static colors with payload byte 4 = 00;
        # "RGB Light" bars (plain RGB strips / bars without per-pixel ICs) only answer when byte 4 = 01.
        self.rgb_light = rgb_light
        self._seq = _Sequencer()
        self._send_lock = threading.Lock()
        # Per-light state (last color, effect mode, last arm time) shared by every controller made with for_light().
        self._state: Dict[int, dict] = {}

    # -- helpers ---------------------------------------------------------------------------------

    def for_light(self, light_id: int) -> "SyncLights":
        """A controller for another bar that shares this one's radio and settings."""
        if not 1 <= light_id <= 255:
            raise ValueError("light_id must be 1..255 (255 = all bars)")
        other = SyncLights.__new__(SyncLights)
        other.__dict__.update(self.__dict__)      # same transport, sequencer, lock and state table
        other.light_id = light_id
        return other

    def _st(self) -> dict:
        return self._state.setdefault(self.light_id, {"color": (255, 255, 255), "in_effect": False, "armed": 0.0})

    @property
    def last_color(self) -> Tuple[int, int, int]:
        """Color this light was last told to show (used by brightness in static mode)."""
        return self._st()["color"]

    @last_color.setter
    def last_color(self, rgb: Sequence[int]) -> None:
        self._st()["color"] = tuple(_clamp8(c) for c in rgb)  # type: ignore[assignment]

    @property
    def in_effect(self) -> bool:
        """True after an effect/pattern, False after a static color; decides the brightness packet layout."""
        return self._st()["in_effect"]

    @in_effect.setter
    def in_effect(self, value: bool) -> None:
        self._st()["in_effect"] = bool(value)

    def close(self) -> None:
        self.transport.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _log(self, msg: str) -> None:
        if self.log:
            self.log(msg)

    def send_packet(self, packet: bytes, ms: Optional[int] = None, repeat: int = 1) -> bytes:
        """Broadcast a finished 23-byte packet ``repeat`` times."""
        ms = self.advertise_ms if ms is None else ms
        with self._send_lock:
            for i in range(max(1, repeat)):
                seq = self._seq.next_seq()
                self._log(f"tx id={self.light_id} seq={seq:04X} type={packet[8]:02X} {packet.hex(' ').upper()}")
                self.transport.send(seq, packet, ms)
                if self.gap_ms and i < repeat - 1:
                    time.sleep(self.gap_ms / 1000.0)
        return packet

    def raw(self, ptype: int, plain: Sequence[int], ms: Optional[int] = None, repeat: int = 1) -> bytes:
        """Build and send an arbitrary packet from a 12-byte plain payload (for experiments)."""
        return self.send_packet(build_packet(self.light_id, self._seq.next_counter(), ptype, plain), ms, repeat)

    # -- commands --------------------------------------------------------------------------------

    def power(self, on: bool) -> bytes:
        plain = [0x03, 0, 0, 0x00 if on else 0x03, 0x01, 0, 0x1F, 0x6F, 0xF8, 0, 0, 0]
        return self.raw(TYPE_POWER, plain)

    def on(self) -> bytes:
        return self.power(True)

    def off(self) -> bytes:
        return self.power(False)

    def color(self, r: Union[int, str, Sequence[int]], g: Optional[int] = None, b: Optional[int] = None,
              repeat: int = COLOR_REPEAT) -> bytes:
        """Static whole-bar color. Accepts (r, g, b), a hex string, or a color name."""
        rgb = parse_color(r) if g is None else (_clamp8(r), _clamp8(g), _clamp8(b))  # type: ignore[arg-type]
        self.last_color = rgb
        self.in_effect = False
        kind = 1 if self.rgb_light else 0
        return self.raw(TYPE_COLOR, [0, 0, 0, 0, kind, 0, rgb[0], rgb[1], rgb[2], 0, 0, 0], repeat=repeat)

    def stop(self, color: Optional[Union[str, Sequence[int]]] = None) -> bytes:
        """Stop a running effect or pattern. The protocol has no stop command, so this sends a static
        color (default: the last static color this light was given), which halts the animation."""
        return self.color(parse_color(color) if color is not None else self.last_color)

    def blackout(self) -> bytes:
        """All LEDs dark but the bar stays powered: a static black. Any color/effect brings it back at once."""
        return self.color(0, 0, 0)

    def brightness(self, percent: int, speed: int = 100) -> bytes:
        """Dim 0..100 %. In static mode the packet must carry the current color, in effect mode the speed."""
        d = dim_byte(percent)
        if self.in_effect:
            plain = [0, d, speed_byte(speed), PALETTE_SEVEN, 0, 8, 0, 1, 2, 3, 4, 5]
        else:
            r, g, b = self.last_color
            plain = [0, d, 0, 0, 1 if self.rgb_light else 0, 0, r, g, b, 0, 0, 0]
        return self.raw(TYPE_DIM, plain)

    def arm(self) -> bytes:
        """The E4 packet the app sends before every effect; bars ignore effects without a recent one."""
        self._st()["armed"] = time.monotonic()
        return self.raw(TYPE_ARM, [0, 0x3B, 6, 1, 1, 0, 0, 0, 0, 0, 0, 0], ms=ARM_ADVERTISE_MS)

    def _maybe_arm(self, force: bool) -> None:
        if force or (self.auto_arm and time.monotonic() - self._st()["armed"] > 45):
            self.arm()
            if self.gap_ms:
                time.sleep(self.gap_ms / 1000.0)

    def pattern(self, code: Union[int, str], speed: int = 50, arm: bool = False) -> bytes:
        """Whole-bar seven-color pattern by code (0x90 Rainbow ...) or by name from ``PATTERNS``."""
        if isinstance(code, str):
            key = code.strip()
            code = PATTERNS.get(key) or PATTERNS.get(next((k for k in PATTERNS if k.lower() == key.lower()), ""), None)
            if code is None:
                code = int(key, 16)
        self._maybe_arm(arm)
        self.in_effect = True
        return self.raw(TYPE_COLOR, [1, int(code), speed_byte(speed), PALETTE_SEVEN, 0, 8, 0, 1, 2, 3, 4, 5])

    def effect(self, effect: Union[str, Effect], speed: int = 50, group: Optional[int] = 8,
               arm: bool = False) -> bytes:
        """Run a Mode-tab effect by name ('Wave: Mirror RGB Wave') with speed 1..100 and LEDs per group 1..40."""
        e = find_effect(effect)
        self._maybe_arm(arm)
        self.in_effect = True
        return self.raw(TYPE_COLOR, e.payload(speed, group))

    def custom_effect(self, code: int, speed: int = 50, group: int = 8, palette: int = PALETTE_RGB,
                      flag: int = 0, tail: Union[str, bytes] = "000204000000", arm: bool = False) -> bytes:
        """Send an effect from raw parameters, for exploring codes the catalog does not have."""
        t = bytes.fromhex(tail) if isinstance(tail, str) else bytes(tail)
        t = (t + bytes(6))[:6]
        self._maybe_arm(arm)
        self.in_effect = True
        return self.raw(TYPE_COLOR, bytes([flag, code, speed_byte(speed), palette, 0, max(1, min(255, group))]) + t)


    def sync_off(self, repeat: int = 3) -> bytes:
        """The app's "Cancel Sync" (Control tab > Sync > Cancel Sync): type F2 broadcast ``00 FF 01 00 key key 01 01 01``
        with a fresh random key, which detaches every powered bar from its host. Captured off the phone 2026-12-03;
        replaying it cut the bars' own sync stream by ~75%. Repeats use a new key each time."""
        last = b""
        for _ in range(max(1, repeat)):
            k = random.randbytes(2)
            last = build_packet(ALL_LIGHTS, self._seq.next_counter(), TYPE_SYNC_SETUP,
                                [0x00, 0xFF, 0x01, 0x00, k[0], k[1], 0x01, 0x01, 0x01, 0, 0, 0])
            self.send_packet(last)
        return last

    def sync_host(self, key: Optional[int] = None) -> bytes:
        """Make THIS light the sync host (the Sync dialog's Sync button / Sync Guide step 1): type F2 to its ID,
        ``01 02 01 00 key key 01 01 01``. Other powered bars become its followers and stop taking normal commands,
        so you almost never want this from a PC; it is here for completeness."""
        k = random.randrange(0x10000) if key is None else int(key) & 0xFFFF
        return self.raw(TYPE_SYNC_SETUP, [0x01, 0x02, 0x01, 0x00, k >> 8, k & 0xFF, 0x01, 0x01, 0x01, 0, 0, 0])

    def provision(self, pixels: int = 300, order: str = "GRB", stored_id: Optional[int] = None,
                  confirm: bool = False, verify_color: Union[str, Sequence[int]] = "white") -> int:
        """Set up ONE tube from scratch, the recipe that worked on the Mood1 Pro tubes (2026-12-03):
        cancel sync -> write ID / pixel count / color order -> power on -> show a color on the new ID.

        Switch every other tube OFF at its handle button first: the config write is a broadcast that every
        powered tube accepts, and these tubes run on battery, so unplugging USB does not isolate them.
        Mood1 Pro 120 cm tubes take 300 pixels (the manual's 64 lit only a fifth of the tube).
        Returns the ID that was written.
        """
        if not confirm:
            raise RuntimeError("provision() rewrites whichever tubes are powered; call it with confirm=True")
        sid = self.light_id if stored_id is None else int(stored_id)
        if sid == ALL_LIGHTS:
            raise ValueError("pass stored_id= (1..254); 255 cannot be stored in a tube")
        self._log(f"provision: id={sid} pixels={pixels} order={order}")
        self.for_light(ALL_LIGHTS).sync_off(repeat=4)
        time.sleep(0.5)
        self.for_light(ALL_LIGHTS).configure(pixels, order=order, stored_id=sid, broadcast=True, confirm=True, repeat=4)
        time.sleep(6)                      # the tube flashes once and shuts itself down after a config write
        for _ in range(2):
            self.for_light(ALL_LIGHTS).on()
            self.for_light(sid).on()
        time.sleep(2)
        self.for_light(sid).color(verify_color, repeat=3)
        return sid

    def factory_reset(self, confirm: bool = False, repeat: int = 3) -> bytes:
        """Factory-reset every powered bar (the app's Settings > Reset Lights). Always broadcast to ID 255.

        Clears IDs, pixel count, color order and the sync host/slave mode that makes bars stream their state
        and ignore color commands. Pass ``confirm=True``; power off bars you want to keep as they are.
        """
        if not confirm:
            raise RuntimeError("factory_reset() wipes every powered bar; call it with confirm=True")
        pkt = build_packet(ALL_LIGHTS, self._seq.next_counter(), TYPE_RESET, [0x02, 0xE3, 0xAA, 0x01, 0x01, 0, 0, 0, 0, 0, 0, 0])
        self._log("factory reset broadcast")
        return self.send_packet(pkt, repeat=repeat)

    def configure(self, pixels: int, order: str = "GRB", stored_id: Optional[int] = None,
                  broadcast: bool = False, confirm: bool = False, repeat: int = 3) -> bytes:
        """Write pixel count, color order and ID into a bar (the app's Settings > Manage Lights > Save to Light).

        DANGER: every powered bar that hears this packet takes ALL of it, including ``stored_id``. The app
        always broadcasts it (header ID 255), so it reprograms every bar that is switched on. By default this
        method addresses the header to this controller's own light ID instead, which other packet types
        honour; whether the config packet does is untested, so power off the bars you do not mean to change.
        Pass ``confirm=True`` to send. ``stored_id`` defaults to this controller's light ID.
        """
        if not confirm:
            raise RuntimeError("configure() reprograms bars; call it with confirm=True once you have read its docstring")
        sid = self.light_id if stored_id is None else int(stored_id)
        if sid == ALL_LIGHTS:
            raise ValueError("refusing to store ID 255 in a bar: it would then ignore its own ID (pass stored_id=)")
        plain = config_payload(sid, pixels, order)
        header_id = ALL_LIGHTS if broadcast else self.light_id
        pkt = build_packet(header_id, self._seq.next_counter(), TYPE_CONFIG, plain)
        self._log(f"configure: header id={header_id} stored id={sid} pixels={pixels} order={order.upper()}")
        return self.send_packet(pkt, repeat=repeat)


# ----------------------------------------------------------------------------- self-test

CAPTURED = {
    # label: (light_id, hex) - packets recorded from the phone app, used to prove the builder is exact.
    "blue (id 1)": (1, "6D B6 43 D5 AE 0E 05 82 E1 B0 B5 28 FA 36 3D 60 AB 2B 0C B6 2E B3 5C"),
    "7-color rainbow (id 1)": (1, "6D B6 43 D5 AE 0E 05 80 E1 0F 18 1A 9D 6B 88 79 F1 D6 0F B2 2B F1 F9"),
    "red (id 2)": (2, "6D B6 43 D5 AE 0E 06 81 E1 29 ED CE FD B0 BA E1 2A D4 0C B6 2E AC BF"),
    "red (id 255)": (255, "6D B6 43 D5 AE 0E FB 83 E1 6B 53 F3 C0 51 E7 5C 33 D4 0C B6 2E EE 7C"),
    "power on (id 1)": (1, "6D B6 43 D5 AE 0E 05 83 E2 68 53 F3 C0 50 E7 BC 5C 2C 0C B6 2E 82 0D"),
    "power off (id 1)": (1, "6D B6 43 D5 AE 0E 05 82 E2 B3 B5 28 F9 37 3D 7F C4 2C 0C B6 2E 45 61"),
    "arm (id 1)": (1, "6D B6 43 D5 AE 0E 05 81 E4 29 D6 C8 FC B1 BA 1E 2A D4 0C B6 2E A7 7C"),
    "brightness 100 static yellow (id 1)": (1, "6D B6 43 D5 AE 0E 05 81 EE 29 ED CE FD B0 BA E1 D5 D4 0C B6 2E A3 A7"),
    "save: id 2, 300 px, GRB (bcast)": (255, "6D B6 43 D5 AE 0E FB 81 ED 2B ED CE FD B3 96 1F 2A D5 0C B6 2E A3 41"),
    "save: id 4, 300 px, RGB (bcast)": (255, "6D B6 43 D5 AE 0E FB 80 ED 0A 88 14 1A 68 AC 78 F1 D4 08 B6 2E 4B A8"),
    "RGB Light type color F8E8F8 (all)": (255, "6D B6 43 D5 AE 0E FB 80 E1 0E 88 15 1B 6A 80 81 18 2C 0C B6 2E 8D 40"),
    "factory reset (all)": (255, "6D B6 43 D5 AE 0E FB 80 FC 0C 6B BF 1A 6A 80 79 F0 D4 0C B6 2E A7 15"),
}


def selftest(verbose: bool = True) -> bool:
    """Rebuild every captured packet from its decoded meaning and check CRCs. Returns True when all match."""
    ok = True

    def check(label: str, expect_hex: str, built: bytes):
        nonlocal ok
        expect = bytes.fromhex(expect_hex.replace(" ", ""))
        good = built == expect
        ok &= good
        if verbose:
            print(f"  {'OK  ' if good else 'FAIL'} {label}" + ("" if good else f"\n       built {built.hex(' ').upper()}"))

    if verbose:
        print("CRC check on captured packets:")
    for label, (_, hx) in CAPTURED.items():
        d = decode_packet(hx)
        ok &= d["crc_ok"] and d["header_ok"]
        if verbose:
            print(f"  {'OK  ' if d['crc_ok'] else 'FAIL'} {label:38s} id={d['light_id']:3d} type={d['type']:02X} plain={d['plain_hex']}")
    if verbose:
        print("Rebuild from meaning:")
    check("blue (id 1)", CAPTURED["blue (id 1)"][1], build_packet(1, 0x82, TYPE_COLOR, [0] * 6 + [0, 0, 255] + [0] * 3))
    check("7-color rainbow (id 1)", CAPTURED["7-color rainbow (id 1)"][1],
          build_packet(1, 0x80, TYPE_COLOR, [1, 0x90, 0x0F, 0x86, 0, 8, 0, 1, 2, 3, 4, 5]))
    check("red (id 2)", CAPTURED["red (id 2)"][1], build_packet(2, 0x81, TYPE_COLOR, [0] * 6 + [255, 0, 0] + [0] * 3))
    check("red (id 255)", CAPTURED["red (id 255)"][1], build_packet(255, 0x83, TYPE_COLOR, [0] * 6 + [255, 0, 0] + [0] * 3))
    check("power on (id 1)", CAPTURED["power on (id 1)"][1],
          build_packet(1, 0x83, TYPE_POWER, [3, 0, 0, 0, 1, 0, 0x1F, 0x6F, 0xF8, 0, 0, 0]))
    check("power off (id 1)", CAPTURED["power off (id 1)"][1],
          build_packet(1, 0x82, TYPE_POWER, [3, 0, 0, 3, 1, 0, 0x1F, 0x6F, 0xF8, 0, 0, 0]))
    check("arm (id 1)", CAPTURED["arm (id 1)"][1], build_packet(1, 0x81, TYPE_ARM, [0, 0x3B, 6, 1, 1, 0, 0, 0, 0, 0, 0, 0]))
    check("brightness 100 static yellow (id 1)", CAPTURED["brightness 100 static yellow (id 1)"][1],
          build_packet(1, 0x81, TYPE_DIM, [0, 0, 0, 0, 0, 0, 255, 255, 0, 0, 0, 0]))
    check("save: id 2, 300 px, GRB (bcast)", CAPTURED["save: id 2, 300 px, GRB (bcast)"][1],
          build_packet(255, 0x81, TYPE_CONFIG, config_payload(2, 300, "GRB", flags=(0, 0))))
    check("save: id 4, 300 px, RGB (bcast)", CAPTURED["save: id 4, 300 px, RGB (bcast)"][1],
          build_packet(255, 0x80, TYPE_CONFIG, config_payload(4, 300, "RGB", flags=(1, 1))))
    check("RGB Light type color F8E8F8 (all)", CAPTURED["RGB Light type color F8E8F8 (all)"][1],
          build_packet(255, 0x80, TYPE_COLOR, [0, 0, 0, 0, 1, 0, 0xF8, 0xE8, 0xF8, 0, 0, 0]))
    check("factory reset (all)", CAPTURED["factory reset (all)"][1],
          build_packet(255, 0x80, TYPE_RESET, [0x02, 0xE3, 0xAA, 0x01, 0x01, 0, 0, 0, 0, 0, 0, 0]))
    # Every catalog entry must rebuild into a packet whose decode round-trips.
    bad = [e.full_name for e in EFFECTS if decode_packet(build_packet(1, 0x80, TYPE_COLOR, e.payload()))["plain"] != e.payload()]
    ok &= not bad
    if verbose:
        print(f"  {'OK  ' if not bad else 'FAIL'} {len(EFFECTS)} catalog effects round-trip" + (f": {bad}" if bad else ""))
        print("ALL OK" if ok else "SOME CHECKS FAILED")
    return ok


# ----------------------------------------------------------------------------- command line

def _build_cli() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="synlights.py", description="Control Synkitt Sync Lights LED bars over BLE.",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="examples:\n"
                                       "  synlights.py --id 255 on\n"
                                       "  synlights.py color red\n"
                                       "  synlights.py --id 3 color '#ff8800'\n"
                                       "  synlights.py dim 40\n"
                                       "  synlights.py effect 'Mirror RGB Wave' --speed 70 --group 12\n"
                                       "  synlights.py list meteor\n"
                                       "  synlights.py decode '6D B6 43 D5 AE 0E 05 82 E1 ...'\n")
    p.add_argument("--id", type=int, default=255, help="light ID 1..254, or 255 for all bars (default 255)")
    p.add_argument("--transport", default="auto", choices=["auto", "winrt", "bridge", "dry"],
                   help="auto = WinRT then blebridge.exe; dry = print only")
    p.add_argument("--ms", type=int, default=DEFAULT_ADVERTISE_MS, help="advertise time per packet (ms)")
    p.add_argument("-v", "--verbose", action="store_true", help="print every packet sent")
    p.add_argument("--rgb-light", action="store_true",
                   help="target is an 'RGB Light' type bar (app device type), not a 'NeoPixels Light'")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("on", help="power on")
    sub.add_parser("off", help="power off")
    c = sub.add_parser("color", help="static color: name, #hex, or R G B")
    c.add_argument("value", nargs="+")
    c.add_argument("--repeat", type=int, default=COLOR_REPEAT, help="send N times (default 3, like the app)")
    d = sub.add_parser("dim", help="brightness 0..100 %%")
    d.add_argument("percent", type=int)
    d.add_argument("--color", help="color the bar is showing, needed in static mode (default white)")
    d.add_argument("--effect-mode", action="store_true", help="bar is running an effect, not a static color")
    e = sub.add_parser("effect", help="run a Mode-tab effect by name")
    e.add_argument("name", nargs="+")
    e.add_argument("--speed", type=int, default=50, help="1 slowest .. 100 fastest")
    e.add_argument("--group", type=int, default=8, help="LEDs per group 1..40")
    e.add_argument("--no-arm", action="store_true", help="skip the arm packet")
    pt = sub.add_parser("pattern", help="whole-bar 7-color pattern by name or hex code")
    pt.add_argument("code")
    pt.add_argument("--speed", type=int, default=50)
    sp = sub.add_parser("stop", help="stop an effect by sending a static color (default white)")
    sp.add_argument("color", nargs="*", help="color to hold, e.g. red or 255 128 0 (default white)")
    sub.add_parser("blackout", help="all LEDs dark (static black), bar stays powered")
    sub.add_parser("unsync", help="cancel sync host/slave mode on the target (fixes bars that only obey power)")
    pv = sub.add_parser("provision", help="set up ONE tube: unsync, write ID/pixels/order, power on, white (others OFF at handle)")
    pv.add_argument("--store-id", type=int, required=True, help="ID to write into the tube (1..254)")
    pv.add_argument("--pixels", type=int, default=300, help="pixel count (Mood1 Pro 120 cm = 300)")
    pv.add_argument("--order", default="GRB", choices=list(COLOR_ORDERS))
    pv.add_argument("--yes", action="store_true", help="required: every powered tube takes the write")
    rs = sub.add_parser("reset", help="factory-reset EVERY powered bar (app's Reset Lights); needs --yes")
    rs.add_argument("--yes", action="store_true")
    sub.add_parser("arm", help="send only the arm packet")
    st = sub.add_parser("setup", help="write pixel count / color order / ID into a bar (reprograms it!)")
    st.add_argument("--pixels", type=int, required=True, help="number of LEDs on the bar (the bars shipped as 300)")
    st.add_argument("--order", default="GRB", choices=list(COLOR_ORDERS), help="LED color order (your bars are GRB)")
    st.add_argument("--store-id", type=int, help="ID to write into the bar (default: the --id target)")
    st.add_argument("--broadcast", action="store_true", help="address header to 255 like the app (EVERY powered bar takes it)")
    st.add_argument("--yes", action="store_true", help="required: you understand this reprograms the bar(s) that hear it")
    ls = sub.add_parser("list", help="list effects (optional filter words)")
    ls.add_argument("filter", nargs="*")
    r = sub.add_parser("raw", help="send TYPE and 12 plain payload bytes (hex)")
    r.add_argument("type")
    r.add_argument("plain", nargs="+")
    dc = sub.add_parser("decode", help="decode a captured 23-byte packet")
    dc.add_argument("hex", nargs="+")
    sub.add_parser("selftest", help="rebuild captured packets and verify")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_cli().parse_args(argv)

    if args.cmd == "selftest":
        return 0 if selftest() else 1
    if args.cmd == "decode":
        d = decode_packet(" ".join(args.hex))
        for k, v in d.items():
            print(f"  {k:10s} {v if not isinstance(v, int) or isinstance(v, bool) else f'{v} (0x{v:02X})'}")
        return 0 if d["crc_ok"] else 1
    if args.cmd == "list":
        words = [w.lower() for w in args.filter]
        n = 0
        for e in EFFECTS:
            if all(w in e.full_name.lower() for w in words):
                print(f"  {e.full_name:48s} code {e.code:02X}  palette {e.palette:02X}  flag {e.flag:02X}")
                n += 1
        print(f"{n} effect(s)" + (f" matching {' '.join(args.filter)!r}" if words else "") + f"; patterns: {', '.join(PATTERNS)}")
        return 0

    try:
        lights = SyncLights(args.id, transport=args.transport, advertise_ms=args.ms,
                            log=print if args.verbose else None, rgb_light=args.rgb_light)
    except Exception as ex:  # noqa: BLE001
        print(f"error: {ex}", file=sys.stderr)
        return 2

    try:
        if args.cmd == "on":
            lights.on()
        elif args.cmd == "off":
            lights.off()
        elif args.cmd == "color":
            lights.color(parse_color(" ".join(args.value)), repeat=args.repeat)
        elif args.cmd == "dim":
            lights.in_effect = args.effect_mode
            if args.color:
                lights.last_color = parse_color(args.color)
            lights.brightness(args.percent)
        elif args.cmd == "effect":
            lights.effect(" ".join(args.name), speed=args.speed, group=args.group, arm=not args.no_arm)
        elif args.cmd == "pattern":
            lights.pattern(args.code, speed=args.speed, arm=True)
        elif args.cmd == "stop":
            lights.stop(" ".join(args.color) if args.color else "white")
        elif args.cmd == "blackout":
            lights.blackout()
        elif args.cmd == "unsync":
            lights.sync_off(repeat=6)
        elif args.cmd == "provision":
            if not args.yes:
                print("provision rewrites every powered tube; switch the others OFF at their handle, then add --yes", file=sys.stderr)
                return 2
            lights.provision(args.pixels, order=args.order, stored_id=args.store_id, confirm=True)
        elif args.cmd == "reset":
            if not args.yes:
                print("reset wipes ID, pixel count, color order and sync mode on every powered bar; add --yes", file=sys.stderr)
                return 2
            lights.factory_reset(confirm=True)
        elif args.cmd == "arm":
            lights.arm()
        elif args.cmd == "setup":
            if not args.yes:
                print("setup rewrites the bar's stored ID, pixel count and color order; every powered bar that hears "
                      "it takes it. Power off the bars you do not want to change, then add --yes.", file=sys.stderr)
                return 2
            if args.id == ALL_LIGHTS and args.store_id is None:
                print("error: with --id 255 you must say which ID to store with --store-id", file=sys.stderr)
                return 2
            lights.configure(args.pixels, order=args.order, stored_id=args.store_id, broadcast=args.broadcast, confirm=True)
        elif args.cmd == "raw":
            plain = bytes.fromhex("".join(args.plain).replace(" ", ""))
            lights.raw(int(args.type, 16), plain)
        print(f"sent {args.cmd} to light {args.id} via {lights.transport.name}")
        return 0
    except Exception as ex:  # noqa: BLE001
        print(f"error: {ex}", file=sys.stderr)
        return 1
    finally:
        lights.close()


if __name__ == "__main__":
    sys.exit(main())
