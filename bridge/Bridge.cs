// DMX (Art-Net / sACN) -> Synkitt Sync Lights BLE bridge.
// DMX footprint (matches GDTF "Standard 9ch"):
//   1 Dimmer  2 Red  3 Green  4 Blue  5 Pattern  6 Mode  7 Speed  8 LEDs per group  9 Control
// Pattern and Mode channels select effect templates from config.json (captured from the app).
using System.Net;
using System.Net.Sockets;
using System.Text.Json.Nodes;

static class Bridge
{
    // An effect template: the fixed bytes of a captured effect packet. Speed (and group, when null) come from DMX.
    sealed record Effect(int DmxFrom, string Name, byte Flag, byte Code, byte Palette, byte? Group, byte[] Tail)
    {
        public bool Equals(Effect? o) => o != null && DmxFrom == o.DmxFrom && Name == o.Name;
        public override int GetHashCode() => DmxFrom;
    }

    sealed class Config
    {
        public int Universe = 0;          // Art-Net universe (0-based); sACN universe = Universe + 1
        public int StartAddress = 1;      // 1-based DMX address of channel 1
        public int ArtnetPort = 6454, SacnPort = 5568;
        public int MinSendIntervalMs = 180, AdvertiseMs = 160;
        public int MaxLedsPerGroup = 40;
        public List<Effect> Patterns = new(), Modes = new();
        // Each fixture = one patched bar (or zone): its DMX start address and the light ID it answers to (255 = all).
        public List<(int Start, byte Id, string Name)> Fixtures = new();
        public static Config Load(string path)
        {
            var c = new Config();
            var j = JsonNode.Parse(File.ReadAllText(path))!;
            c.Universe = (int?)j["universe"] ?? 0; c.StartAddress = (int?)j["startAddress"] ?? 1;
            c.ArtnetPort = (int?)j["artnetPort"] ?? 6454; c.SacnPort = (int?)j["sacnPort"] ?? 5568;
            c.MinSendIntervalMs = (int?)j["minSendIntervalMs"] ?? 180; c.AdvertiseMs = (int?)j["advertiseMs"] ?? 160;
            c.MaxLedsPerGroup = (int?)j["maxLedsPerGroup"] ?? 40;
            if (j["fixtures"] is JsonArray fx && fx.Count > 0)
                foreach (var f in fx) c.Fixtures.Add(((int)f!["startAddress"]!, (byte)(int)f["lightId"]!, (string?)f["name"] ?? $"id {(int)f["lightId"]!}"));
            else c.Fixtures.Add((c.StartAddress, (byte)((int?)j["lightId"] ?? 1), "bar"));
            foreach (var (key, list) in new[] { ("patterns", c.Patterns), ("modes", c.Modes) })
                foreach (var e in j[key]!.AsArray())
                {
                    if (e!["code"] == null) continue; // not captured yet
                    var g = (string?)e["group"];
                    var tail = ((string?)e["tail"] ?? "").Split(' ', StringSplitOptions.RemoveEmptyEntries).Select(h => Convert.ToByte(h, 16)).ToArray();
                    list.Add(new Effect((int)e["dmxFrom"]!, (string)e["name"]!, Convert.ToByte((string?)e["flag"] ?? "00", 16),
                        Convert.ToByte((string)e["code"]!, 16), Convert.ToByte((string?)e["palette"] ?? "82", 16),
                        g == null ? null : Convert.ToByte(g, 16), tail));
                }
            Console.WriteLine($"config: {c.Patterns.Count} patterns, {c.Modes.Count} modes");
            return c;
        }
    }

    record State(byte Dim, byte R, byte G, byte B, Effect? Pattern, Effect? Mode, byte Speed, byte Group, int Control);

    static Effect? Lookup(List<Effect> list, int dmx)
    {
        Effect? hit = null;
        foreach (var e in list) if (dmx >= e.DmxFrom) hit = e;
        return hit;
    }

    // Footprint (10 ch): 1 Dim, 2 R, 3 G, 4 B, 5 Pattern, 6-7 Mode (16-bit, coarse first), 8 Speed, 9 LEDs per group, 10 Control
    static State FromDmx(Config c, int start, byte[] dmx)
    {
        int b = start - 1;
        byte ch(int i) => b + i < dmx.Length ? dmx[b + i] : (byte)0;
        int mode16 = (ch(5) << 8) | ch(6);
        byte speed = (byte)(0xFF - (int)Math.Round(ch(7) * 0xF0 / 255.0));       // DMX 0 -> FF slowest, 255 -> 0F fastest
        int gmax = Math.Clamp(c.MaxLedsPerGroup, 1, 255);
        byte group = (byte)Math.Clamp(1 + (int)Math.Round(ch(8) * (gmax - 1) / 255.0), 1, gmax);
        return new State(ch(0), ch(1), ch(2), ch(3), ch(4) >= 10 ? Lookup(c.Patterns, ch(4)) : null,
                         mode16 >= 256 ? Lookup(c.Modes, mode16) : null, speed, group, ch(9));
    }

    static byte DimByte(byte dmxDim) => (byte)(0xFD - (int)Math.Round(dmxDim * 0xFD / 255.0)); // 0 = full, 253 = min

    public static int Run(string configPath)
    {
        var c = Config.Load(configPath);
        Console.WriteLine($"bridge: Art-Net universe {c.Universe} (sACN {c.Universe + 1}), ports {c.ArtnetPort}/{c.SacnPort}");
        foreach (var f in c.Fixtures) Console.WriteLine($"  fixture '{f.Name}': DMX {f.Start}-{f.Start + 9}, light ID {f.Id}");
        int n = c.Fixtures.Count;
        var last = new State?[n]; var pending = new State?[n]; var gate = new object();

        void OnDmx(byte[] data)
        {
            lock (gate)
                for (int i = 0; i < n; i++)
                {
                    // A fixture whose 10 channels are all zero and that has never been driven is treated as
                    // unpatched: sending it would black out (or, for ID 255, override) bars nobody asked to touch.
                    int b0 = c.Fixtures[i].Start - 1;
                    if (last[i] == null && (b0 >= data.Length || data.Skip(b0).Take(10).All(x => x == 0))) continue;
                    var s = FromDmx(c, c.Fixtures[i].Start, data);
                    if (!s.Equals(last[i])) pending[i] = s;
                }
        }

        var art = new UdpClient(new IPEndPoint(IPAddress.Any, c.ArtnetPort)) { EnableBroadcast = true };
        _ = Task.Run(async () =>
        {
            while (true)
            {
                var r = await art.ReceiveAsync(); var p = r.Buffer;
                if (p.Length < 18 || System.Text.Encoding.ASCII.GetString(p, 0, 7) != "Art-Net") continue;
                int op = p[8] | (p[9] << 8); if (op != 0x5000) continue;
                int uni = p[14] | (p[15] << 8); if (uni != c.Universe) continue;
                int len = (p[16] << 8) | p[17]; if (len > p.Length - 18) len = p.Length - 18;
                OnDmx(p[18..(18 + len)]);
            }
        });

        try
        {
            var sacn = new UdpClient(); sacn.Client.SetSocketOption(SocketOptionLevel.Socket, SocketOptionName.ReuseAddress, true);
            sacn.Client.Bind(new IPEndPoint(IPAddress.Any, c.SacnPort));
            int u = c.Universe + 1; sacn.JoinMulticastGroup(IPAddress.Parse($"239.255.{(u >> 8) & 0xFF}.{u & 0xFF}"));
            _ = Task.Run(async () =>
            {
                while (true)
                {
                    var r = await sacn.ReceiveAsync(); var p = r.Buffer;
                    if (p.Length < 126 || p[0] != 0 || p[1] != 0x10) continue;
                    int uni = (p[113] << 8) | p[114]; if (uni != u) continue;
                    int count = ((p[123] << 8) | p[124]) - 1; if (p[125] != 0) continue;
                    if (count > p.Length - 126) count = p.Length - 126;
                    OnDmx(p[126..(126 + count)]);
                }
            });
        }
        catch (Exception e) { Console.WriteLine($"sACN disabled: {e.Message}"); }

        Console.WriteLine("listening; Ctrl+C to stop");
        var lastSend = DateTime.MinValue;
        int next = 0;   // round-robin across fixtures so one busy bar can't starve the others
        while (true)
        {
            int idx = -1; State? s = null;
            lock (gate)
                for (int k = 0; k < n; k++)
                {
                    int i = (next + k) % n;
                    if (pending[i] != null) { idx = i; s = pending[i]; pending[i] = null; break; }
                }
            if (s == null) { Thread.Sleep(10); continue; }
            next = (idx + 1) % n;
            Synth.LightId = c.Fixtures[idx].Id;
            foreach (var pkt in Diff(last[idx], s))
            {
                var wait = c.MinSendIntervalMs - (int)(DateTime.UtcNow - lastSend).TotalMilliseconds;
                if (wait > 0) Thread.Sleep(wait);
                P.AdvRaw(pkt, c.AdvertiseMs); lastSend = DateTime.UtcNow;
            }
            last[idx] = s;
        }
    }

    // Packets for a state change. Order: power, arm + effect (or static color), dim.
    static IEnumerable<byte[]> Diff(State? o, State n)
    {
        bool first = o == null;
        if (n.Control is >= 10 and < 20 && (first || o!.Control is < 10 or >= 20)) yield return Synth.Power(false);
        if (n.Control is >= 20 and < 30 && (first || o!.Control is < 20 or >= 30)) yield return Synth.Power(true);

        var fx = n.Pattern ?? n.Mode;           // Pattern channel wins over Mode channel
        bool effectMode = fx != null;
        bool mainChanged = first || !Equals(o!.Pattern, n.Pattern) || !Equals(o.Mode, n.Mode) || o.Speed != n.Speed || o.Group != n.Group
                           || (!effectMode && (o.R != n.R || o.G != n.G || o.B != n.B || o.Dim != n.Dim));
        if (mainChanged)
        {
            if (effectMode)
            {
                yield return Synth.Arm();
                yield return Synth.Effect(fx!.Flag, fx.Code, n.Speed, fx.Palette, fx.Group ?? n.Group, fx.Tail);
            }
            else
            {
                double k = n.Dim / 255.0;
                yield return Synth.Color((byte)Math.Round(n.R * k), (byte)Math.Round(n.G * k), (byte)Math.Round(n.B * k));
            }
        }
        if (effectMode && (first || o!.Dim != n.Dim || mainChanged))
            yield return Synth.Dim(DimByte(n.Dim), true, n.Speed);
    }
}
