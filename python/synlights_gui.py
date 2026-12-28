"""synlights_gui - desktop remote for LUXCEO Mood1 / Mood1 Pro tubes (the "Sync Lights" app's protocol),
built on synlights.py.

Standalone: needs only Python's bundled tkinter and synlights.py next to it (or on sys.path).
Everything that talks to the tubes goes through the ``SyncLights`` class; this file is just buttons.

    python synlights_gui.py                 # auto transport (WinRT, then blebridge.exe)
    python synlights_gui.py --transport dry # no radio, just log what would be sent

Two device types exist and take slightly different packets: Mood1 Pro = the app's "NeoPixels Light" (default),
plain Mood1 = "RGB Light". List the IDs of your plain Mood1 tubes in the "Mood1 IDs" box; commands to "All"
go out in both formats automatically.
"""
from __future__ import annotations

import argparse
import queue
import sys
import threading
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk

import synlights
from synlights import SyncLights

BANKS = 10          # bank b holds bars (b-1)*10+1 .. b*10, so 10 banks cover IDs 1..100
BARS_PER_BANK = 10
PRESETS = ["red", "orange", "yellow", "green", "cyan", "blue", "purple", "magenta", "pink", "warm", "white"]
DEFAULT_PIXELS = 300          # Mood1 Pro 120 cm, measured 2026-12-03
DEFAULT_RGB_LIGHT_IDS = "7,8"  # the two plain Mood1 tubes


class App(tk.Tk):
    def __init__(self, transport: str):
        super().__init__()
        self.title("Sync Lights  -  LUXCEO Mood1 / Mood1 Pro")
        self.minsize(780, 680)

        self._q: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._busy = threading.Lock()
        self.lights: SyncLights | None = None
        self.transport_name = transport

        # target
        self.light_id = tk.IntVar(value=255)
        self.bank = tk.IntVar(value=1)
        self.bar = tk.IntVar(value=0)             # 0 = All, 1..10 = bar within the bank
        self.bank.trace_add("write", lambda *_: self._target_changed())
        self.bar.trace_add("write", lambda *_: self._target_changed())
        self.rgb_ids = tk.StringVar(value=DEFAULT_RGB_LIGHT_IDS)
        # color / brightness / effects
        self.r = tk.IntVar(value=255)
        self.g = tk.IntVar(value=255)
        self.b = tk.IntVar(value=255)
        self.live = tk.BooleanVar(value=True)
        self.dim = tk.IntVar(value=100)
        self.speed = tk.IntVar(value=50)
        self.group = tk.IntVar(value=8)
        self.pattern = tk.StringVar(value=next(iter(synlights.PATTERNS)))
        # setup
        self.pixels = tk.IntVar(value=DEFAULT_PIXELS)
        self.order = tk.StringVar(value="GRB")
        self.new_id = tk.IntVar(value=1)
        self.status = tk.StringVar(value="connecting...")

        self._build()
        self.after(50, self._drain)
        threading.Thread(target=self._connect, daemon=True).start()

    # ------------------------------------------------------------------ layout

    def _build(self):
        pad = dict(padx=8, pady=4)
        root = ttk.Frame(self, padding=8)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.columnconfigure(1, weight=1)

        # ---- target ----
        top = ttk.LabelFrame(root, text="Target for color / brightness / effects")
        top.grid(row=0, column=0, columnspan=2, sticky="ew", **pad)
        grid = ttk.Frame(top)
        grid.grid(row=0, column=0, sticky="w", padx=4, pady=(4, 0))
        ttk.Label(grid, text="Bank").grid(row=0, column=0, sticky="e", padx=(0, 6))
        for bk in range(1, BANKS + 1):
            tk.Radiobutton(grid, text=str(bk), value=bk, variable=self.bank, indicatoron=0, width=3,
                           selectcolor="#ffd59e").grid(row=0, column=bk, padx=1, pady=1)
        ttk.Label(grid, text="Bar").grid(row=1, column=0, sticky="e", padx=(0, 6))
        tk.Radiobutton(grid, text="All", value=0, variable=self.bar, indicatoron=0, width=4,
                       selectcolor="#9ecbff").grid(row=1, column=BANKS + 1, padx=(10, 0), pady=1)
        self.bar_buttons = []
        for i in range(1, BARS_PER_BANK + 1):
            rb = tk.Radiobutton(grid, text=str(i), value=i, variable=self.bar, indicatoron=0, width=3, selectcolor="#9ecbff")
            rb.grid(row=1, column=i, padx=1, pady=1)
            self.bar_buttons.append(rb)
        ttk.Label(grid, text="ID:").grid(row=0, column=BANKS + 1, sticky="e", padx=(10, 2))
        ttk.Spinbox(grid, from_=1, to=255, width=5, textvariable=self.light_id).grid(row=0, column=BANKS + 2, sticky="w")
        ttk.Label(grid, text="Mood1 IDs:").grid(row=1, column=BANKS + 2, sticky="e", padx=(10, 2))
        ttk.Entry(grid, width=8, textvariable=self.rgb_ids).grid(row=1, column=BANKS + 3, sticky="w")
        self._target_changed()

        glob = ttk.Frame(top)
        glob.grid(row=1, column=0, sticky="w", padx=4, pady=(6, 4))
        ttk.Label(glob, text="Every tube:").pack(side="left", padx=(0, 8))
        ttk.Button(glob, text="Power ON", command=lambda: self._run_all("power on", lambda L: L.on())).pack(side="left", padx=4)
        ttk.Button(glob, text="Power OFF", command=lambda: self._run_all("power off", lambda L: L.off())).pack(side="left", padx=4)
        ttk.Button(glob, text="Blackout", command=lambda: self._run_all("blackout", lambda L: L.blackout())).pack(side="left", padx=(16, 4))
        ttk.Button(glob, text="Stop effects", command=self._stop).pack(side="left", padx=4)
        ttk.Button(glob, text="Unsync", command=self._unsync).pack(side="left", padx=(16, 4))

        # ---- color ----
        col = ttk.LabelFrame(root, text="Static color")
        col.grid(row=1, column=0, sticky="nsew", **pad)
        self.swatch = tk.Canvas(col, width=120, height=60, highlightthickness=1, highlightbackground="#888")
        self.swatch.grid(row=0, column=0, rowspan=3, padx=8, pady=6)
        self.swatch.bind("<Button-1>", lambda _e: self._pick_color())
        for row, (name, var) in enumerate((("R", self.r), ("G", self.g), ("B", self.b))):
            ttk.Label(col, text=name).grid(row=row, column=1, sticky="w")
            s = ttk.Scale(col, from_=0, to=255, variable=var, orient="horizontal",
                          command=lambda _v, v=var: v.set(int(float(_v))))
            s.grid(row=row, column=2, sticky="ew", padx=4)
            s.bind("<ButtonRelease-1>", lambda _e: self._color_changed(send=True))
            ttk.Label(col, textvariable=var, width=4).grid(row=row, column=3)
        col.columnconfigure(2, weight=1)
        for v in (self.r, self.g, self.b):
            v.trace_add("write", lambda *_: self._color_changed(send=False))
        presets = ttk.Frame(col)
        presets.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(6, 2))
        for i, name in enumerate(PRESETS):
            rgb = synlights.COLOR_NAMES[name]
            tk.Button(presets, bg="#%02x%02x%02x" % rgb, width=2, relief="flat", activebackground="#%02x%02x%02x" % rgb,
                      command=lambda c=rgb: self._set_rgb(c, send=True)).grid(row=0, column=i, padx=2)
        ttk.Checkbutton(col, text="send on release", variable=self.live).grid(row=4, column=0, columnspan=2, sticky="w", padx=8)
        ttk.Button(col, text="Pick...", command=self._pick_color).grid(row=4, column=2, sticky="e")
        ttk.Button(col, text="Send color", command=self._send_color).grid(row=4, column=3, sticky="e", padx=4)

        # ---- brightness / pattern / setup ----
        br = ttk.LabelFrame(root, text="Brightness, pattern, tube setup")
        br.grid(row=1, column=1, sticky="nsew", **pad)
        br.columnconfigure(0, weight=1)
        s = ttk.Scale(br, from_=0, to=100, variable=self.dim, orient="horizontal", command=lambda v: self.dim.set(int(float(v))))
        s.grid(row=0, column=0, sticky="ew", padx=8, pady=(10, 2))
        s.bind("<ButtonRelease-1>", lambda _e: self._send_dim())
        ttk.Label(br, textvariable=self.dim, width=4).grid(row=0, column=1)
        ttk.Label(br, text="%").grid(row=0, column=2, padx=(0, 8))
        pt = ttk.Frame(br)
        pt.grid(row=1, column=0, columnspan=3, sticky="ew", padx=8, pady=(6, 4))
        ttk.Label(pt, text="Pattern:").pack(side="left")
        ttk.Combobox(pt, textvariable=self.pattern, values=list(synlights.PATTERNS), state="readonly", width=16).pack(side="left", padx=4)
        ttk.Button(pt, text="Run", command=self._send_pattern).pack(side="left")

        su = ttk.LabelFrame(br, text="Provision ONE tube (switch every other tube OFF at its handle first)")
        su.grid(row=2, column=0, columnspan=3, sticky="ew", padx=8, pady=(10, 6))
        ttk.Label(su, text="Write ID").grid(row=0, column=0, padx=(6, 2), pady=4)
        ttk.Spinbox(su, from_=1, to=254, width=4, textvariable=self.new_id).grid(row=0, column=1)
        ttk.Label(su, text="pixels").grid(row=0, column=2, padx=(10, 2))
        ttk.Spinbox(su, from_=1, to=synlights.MAX_PIXELS, width=5, textvariable=self.pixels).grid(row=0, column=3)
        ttk.Combobox(su, textvariable=self.order, values=list(synlights.COLOR_ORDERS), state="readonly", width=5).grid(row=0, column=4, padx=(10, 2))
        ttk.Button(su, text="Provision tube...", command=self._provision).grid(row=0, column=5, padx=(10, 6))
        ttk.Label(su, foreground="#666", wraplength=330,
                  text="Runs: cancel sync, write ID + pixel count + color order, power on, white on the new ID. "
                       "Mood1 Pro 120 cm = 300 pixels. The tube flashes once and restarts.").grid(
            row=1, column=0, columnspan=6, sticky="w", padx=6, pady=(0, 6))

        # ---- effects ----
        ef = ttk.LabelFrame(root, text="Effects (Mode tab) - Mood1 Pro only")
        ef.grid(row=2, column=0, columnspan=2, sticky="nsew", **pad)
        root.rowconfigure(2, weight=1)
        ef.columnconfigure(1, weight=1)
        ef.rowconfigure(0, weight=1)
        self.motion_list = tk.Listbox(ef, exportselection=False, height=7, width=14)
        self.motion_list.grid(row=0, column=0, sticky="ns", padx=(8, 4), pady=4)
        for m in synlights.MOTIONS:
            self.motion_list.insert("end", m)
        self.motion_list.bind("<<ListboxSelect>>", lambda _e: self._fill_effects())
        frame = ttk.Frame(ef)
        frame.grid(row=0, column=1, sticky="nsew", pady=4)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.effect_list = tk.Listbox(frame, exportselection=False, height=7)
        self.effect_list.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frame, orient="vertical", command=self.effect_list.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.effect_list.configure(yscrollcommand=sb.set)
        self.effect_list.bind("<Double-Button-1>", lambda _e: self._send_effect())
        knobs = ttk.Frame(ef)
        knobs.grid(row=1, column=0, columnspan=2, sticky="ew", padx=8, pady=4)
        knobs.columnconfigure(1, weight=1)
        ttk.Label(knobs, text="Speed").grid(row=0, column=0, sticky="w")
        ttk.Scale(knobs, from_=1, to=100, variable=self.speed, orient="horizontal",
                  command=lambda v: self.speed.set(int(float(v)))).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Label(knobs, textvariable=self.speed, width=4).grid(row=0, column=2)
        ttk.Label(knobs, text="LEDs / group").grid(row=0, column=3, padx=(16, 2))
        ttk.Spinbox(knobs, from_=1, to=40, width=4, textvariable=self.group).grid(row=0, column=4)
        ttk.Button(knobs, text="Run effect", command=self._send_effect).grid(row=0, column=5, padx=(16, 0))
        ttk.Button(knobs, text="Stop (all)", command=self._stop).grid(row=0, column=6, padx=(6, 0))
        self.motion_list.selection_set(0)
        self._fill_effects()

        # ---- status + log ----
        bottom = ttk.Frame(root)
        bottom.grid(row=3, column=0, columnspan=2, sticky="nsew", **pad)
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, textvariable=self.status, anchor="w").grid(row=0, column=0, sticky="ew")
        self.log = tk.Text(bottom, height=6, state="disabled", font=("Consolas", 9), wrap="none")
        self.log.grid(row=1, column=0, sticky="nsew")
        self._color_changed(send=False)

    # ------------------------------------------------------------------ radio plumbing

    def _connect(self):
        try:
            L = SyncLights(255, transport=self.transport_name, log=lambda m: self._q.put(("log", m)))
            self.lights = L
            self._q.put(("status", f"ready - transport: {L.transport.name}"))
        except Exception as e:  # noqa: BLE001
            self._q.put(("status", "no BLE transport"))
            self._q.put(("error", str(e)))

    def _rgb_id_set(self) -> set[int]:
        out = set()
        for tok in self.rgb_ids.get().replace(";", ",").split(","):
            tok = tok.strip()
            if tok.isdigit():
                out.add(int(tok))
        return out

    def _ctl(self, lid: int, rgb_light: bool) -> SyncLights:
        """Controller for one ID with the given device type (safe to call from the worker thread)."""
        L = self.lights.for_light(lid)
        L.rgb_light = rgb_light
        return L

    def _run(self, label: str, fn, light_id=None):
        """Run one command on a worker thread so the window never freezes while the radio is busy.
        For the all-bars address the command goes out once per device type.
        Tk variables are read HERE, on the main thread; the worker only gets plain values."""
        if self.lights is None:
            self._q.put(("log", "not connected yet"))
            return
        lid = int(self.light_id.get()) if light_id is None else int(light_id)
        rgb_ids = self._rgb_id_set()

        def work():
            if not self._busy.acquire(timeout=30):
                self._q.put(("log", "busy, dropped: " + label))
                return
            try:
                who = "all tubes" if lid == 255 else f"tube {lid}"
                self._q.put(("status", f"sending {label} to {who}..."))
                if lid == 255:
                    fn(self._ctl(255, False))
                    if rgb_ids:
                        fn(self._ctl(255, True))
                else:
                    fn(self._ctl(lid, lid in rgb_ids))
                self._q.put(("status", f"ready - last: {label} -> {who}"))
            except Exception as e:  # noqa: BLE001
                self._q.put(("status", "error"))
                self._q.put(("log", f"ERROR {label}: {e}"))
            finally:
                self._busy.release()

        threading.Thread(target=work, daemon=True).start()

    def _run_all(self, label: str, fn):
        self._run(label, fn, light_id=255)

    def _drain(self):
        try:
            while True:
                kind, msg = self._q.get_nowait()
                if kind == "status":
                    self.status.set(msg)
                elif kind == "error":
                    messagebox.showerror("Sync Lights", msg)
                else:
                    self.log.configure(state="normal")
                    self.log.insert("end", msg + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(50, self._drain)

    # ------------------------------------------------------------------ actions

    def _target_changed(self):
        bank, bar = int(self.bank.get()), int(self.bar.get())
        base = (bank - 1) * BARS_PER_BANK
        for i, rb in enumerate(self.bar_buttons, start=1):
            rb.configure(text=str(base + i))
        self.light_id.set(255 if bar == 0 else base + bar)

    def _rgb(self):
        return int(self.r.get()), int(self.g.get()), int(self.b.get())

    def _set_rgb(self, rgb, send: bool):
        self.r.set(rgb[0]); self.g.set(rgb[1]); self.b.set(rgb[2])
        if send:
            self._send_color()

    def _color_changed(self, send: bool):
        rgb = self._rgb()
        self.swatch.configure(bg="#%02x%02x%02x" % rgb)
        if send and self.live.get():
            self._send_color()

    def _pick_color(self):
        picked = colorchooser.askcolor(color="#%02x%02x%02x" % self._rgb(), title="Tube color")
        if picked and picked[0]:
            self._set_rgb(tuple(int(round(c)) for c in picked[0]), send=self.live.get())

    def _send_color(self):
        rgb = self._rgb()
        self._run(f"color {rgb}", lambda L: L.color(*rgb))

    def _send_dim(self):
        pct = int(self.dim.get())
        rgb = self._rgb()

        def do(L: SyncLights):
            if not L.in_effect:
                L.last_color = rgb
            L.brightness(pct)

        self._run(f"brightness {pct}%", do)

    def _send_pattern(self):
        name = self.pattern.get()
        speed = int(self.speed.get())
        self._run(f"pattern {name}", lambda L: L.pattern(name, speed=speed, arm=True) if not L.rgb_light else None)

    def _fill_effects(self):
        sel = self.motion_list.curselection()
        if not sel:
            return
        motion = self.motion_list.get(sel[0])
        self.effect_list.delete(0, "end")
        for e in synlights.effects_for_motion(motion):
            self.effect_list.insert("end", e.name)
        self.effect_list.selection_set(0)

    def _send_effect(self):
        msel = self.motion_list.curselection()
        esel = self.effect_list.curselection()
        if not msel or not esel:
            return
        full = f"{self.motion_list.get(msel[0])}: {self.effect_list.get(esel[0])}"
        speed, group = int(self.speed.get()), int(self.group.get())
        self._run(full, lambda L: L.effect(full, speed=speed, group=group, arm=True) if not L.rgb_light else None)

    def _stop(self):
        rgb = self._rgb()
        self._run_all(f"stop (hold {rgb})", lambda L: L.stop(rgb))

    def _unsync(self):
        self._run("unsync", lambda L: L.sync_off(repeat=6), light_id=255)

    def _provision(self):
        sid, pixels, order = int(self.new_id.get()), int(self.pixels.get()), self.order.get()
        if not messagebox.askokcancel(
                "Provision tube",
                f"Write into the ONE tube that is switched on:\n\n    ID {sid}\n    {pixels} pixels\n    color order {order}\n\n"
                "Every powered tube takes this write. Switch all other tubes OFF at their handle button "
                "(unplugging USB is not enough, they run on battery), then press OK.\n\n"
                "The tube flashes once, restarts, and should come up white.", icon="warning"):
            return

        self._run(f"provision id {sid} ({pixels}px {order})",
                  lambda L: L.provision(pixels, order=order, stored_id=sid, confirm=True), light_id=sid)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Sync Lights desktop remote (LUXCEO Mood1 / Mood1 Pro)")
    p.add_argument("--transport", default="auto", choices=["auto", "winrt", "bridge", "dry"])
    a = p.parse_args(argv)
    app = App(a.transport)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
