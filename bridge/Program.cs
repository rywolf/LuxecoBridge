using System.Text;
using Windows.Devices.Bluetooth.Advertisement;
using Windows.Storage.Streams;

static class P
{
    static string Hex(byte[] b) => BitConverter.ToString(b).Replace("-", " ");
    static byte[] Buf(IBuffer buf) { var r = DataReader.FromBuffer(buf); var b = new byte[buf.Length]; r.ReadBytes(b); return b; }
    static byte[] ParseHex(string s) => s.Replace("0x", "").Replace(",", " ").Replace("-", " ").Split(' ', StringSplitOptions.RemoveEmptyEntries).Select(x => Convert.ToByte(x, 16)).ToArray();

    static int Main(string[] a)
    {
        // Optional "--id N" anywhere on the command line targets a light ID (1 = Master, 2 = Slave, 255 = all; default 1).
        var args = a.ToList();
        int idAt = args.IndexOf("--id");
        if (idAt >= 0 && idAt + 1 < args.Count) { Synth.LightId = byte.Parse(args[idAt + 1]); args.RemoveRange(idAt, 2); }
        a = args.ToArray();
        if (a.Length == 0) { Console.WriteLine("usage: [--id N] color|pattern|segment|dim|power|arm ... | bridge <config> | scan [prefixhex] | adv <companyIdHex> <datahex> [ms] | loop <file> <ms> [gap] | selftest"); return 1; }
        switch (a[0])
        {
            case "scan": return Scan(a.Length > 1 ? ParseHex(a[1]) : Array.Empty<byte>());
            case "adv": return Adv(Convert.ToUInt16(a[1], 16), ParseHex(a[2]), a.Length > 3 ? int.Parse(a[3]) : 300);
            case "loop": return Loop(a[1], int.Parse(a[2]), a.Length > 3 ? int.Parse(a[3]) : 0);
            case "selftest": Synth.SelfTest(); return 0;
            case "color": return Send(Synth.Color(byte.Parse(a[1]), byte.Parse(a[2]), byte.Parse(a[3])), a.Length > 4 ? int.Parse(a[4]) : 600);
            case "arm": return Send(Synth.Arm(), 400);
            case "pattern": Send(Synth.Arm(), 400); return Send(Synth.Pattern(Convert.ToByte(a[1], 16), Convert.ToByte(a[2], 16)), a.Length > 3 ? int.Parse(a[3]) : 600);
            case "dim": return Send(a.Length > 4
                    ? Synth.Dim(byte.Parse(a[1]), false, 0x0F, byte.Parse(a[2]), byte.Parse(a[3]), byte.Parse(a[4]))
                    : Synth.Dim(byte.Parse(a[1]), a.Length > 2 && a[2] == "pattern"), 600);
            case "power": return Send(Synth.Power(a[1] == "on"), 600);
            case "segment": Send(Synth.Arm(), 400); return Send(Synth.Segment(Convert.ToByte(a[1], 16), Convert.ToByte(a[2], 16), byte.Parse(a[3])), 600);
            case "bridge": return Bridge.Run(a.Length > 1 ? a[1] : "config.json");
        }
        return 1;
    }

    static int Scan(byte[] prefix)
    {
        var w = new BluetoothLEAdvertisementWatcher { ScanningMode = BluetoothLEScanningMode.Passive };
        w.Received += (s, e) =>
        {
            var sb = new StringBuilder();
            bool hit = prefix.Length == 0;
            foreach (var sec in e.Advertisement.DataSections)
            {
                var d = Buf(sec.Data);
                if (prefix.Length > 0 && (d.Length >= prefix.Length && d.Take(prefix.Length).SequenceEqual(prefix) || d.Length >= prefix.Length + 2 && d.Skip(2).Take(prefix.Length).SequenceEqual(prefix))) hit = true;
                sb.Append($"  AD 0x{sec.DataType:X2} len={d.Length}: {Hex(d)}\n");
            }
            foreach (var m in e.Advertisement.ManufacturerData)
                sb.Append($"  MFR company=0x{m.CompanyId:X4} len={m.Data.Length}: {Hex(Buf(m.Data))}\n");
            if (!hit) return;
            Console.Write($"{e.Timestamp:HH:mm:ss.fff} addr={e.BluetoothAddress:X12} rssi={e.RawSignalStrengthInDBm} type={e.AdvertisementType}\n{sb}");
            Console.Out.Flush();
        };
        w.Stopped += (s, e) => Console.WriteLine($"watcher stopped: {e.Error}");
        w.Start();
        Console.WriteLine($"scanning (status={w.Status}); prefix={Hex(prefix)}; Ctrl+C to stop");
        Thread.Sleep(Timeout.Infinite);
        return 0;
    }

    static BluetoothLEAdvertisementPublisher MakePub(ushort company, byte[] data)
    {
        var pub = new BluetoothLEAdvertisementPublisher();
        var wr = new DataWriter(); wr.WriteBytes(data);
        pub.Advertisement.ManufacturerData.Add(new BluetoothLEManufacturerData(company, wr.DetachBuffer()));
        pub.StatusChanged += (s, e) => { if (e.Error != Windows.Devices.Bluetooth.BluetoothError.Success) Console.WriteLine($"  publisher status={e.Status} error={e.Error}"); };
        return pub;
    }

    // The 16-bit value in front of the payload (Android "company id") is a send sequence number. The bar drops a
    // packet whose sequence it has just seen, so it must change on every send and persist across runs.
    static readonly string SeqFile = Path.Combine(Path.GetTempPath(), "synkitt_seq.txt");
    static ushort NextSeq()
    {
        ushort s;
        try { s = ushort.Parse(File.ReadAllText(SeqFile).Trim()); } catch { s = (ushort)Random.Shared.Next(0x0C00, 0xF000); }
        s = (ushort)(s + 1 == 0 ? 0x0100 : s + 1);
        try { File.WriteAllText(SeqFile, s.ToString()); } catch { }
        return s;
    }
    public static int AdvRaw(byte[] data, int ms)
    {
        ushort seq = NextSeq();
        Console.WriteLine($"{DateTime.Now:HH:mm:ss.fff} tx {seq:X4}: {Hex(data)}");
        var pub = MakePub(seq, data);
        pub.Start(); Thread.Sleep(ms); pub.Stop();
        return 0;
    }
    static int Send(byte[] data, int ms) { Console.WriteLine($"synth: {Hex(data)}"); return AdvRaw(data, ms); }

    static int Adv(ushort company, byte[] data, int ms)
    {
        var pub = MakePub(company, data);
        pub.Start();
        Console.WriteLine($"advertising company=0x{company:X4} {data.Length} bytes for {ms} ms: {Hex(data)}");
        Thread.Sleep(ms);
        Console.WriteLine($"  status before stop: {pub.Status}");
        pub.Stop();
        return 0;
    }

    static int Loop(string file, int ms, int gap)
    {
        var lines = File.ReadAllLines(file).Where(l => l.Trim().Length > 0 && !l.StartsWith("#")).ToArray();
        Console.WriteLine($"looping {lines.Length} packets, {ms} ms each, gap {gap} ms; Ctrl+C to stop");
        while (true)
            foreach (var l in lines)
            {
                var parts = l.Split('|', 2);
                var company = Convert.ToUInt16(parts[0].Trim(), 16);
                var data = ParseHex(parts[1]);
                var pub = MakePub(company, data);
                pub.Start(); Thread.Sleep(ms); pub.Stop();
                if (gap > 0) Thread.Sleep(gap);
            }
    }
}
