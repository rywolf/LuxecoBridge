// Packet synthesizer for Synkitt Sync Lights (company 0x0A4A, 23-byte manufacturer data).
// Layout: [0..6] header, [7] counter 0x80-0x83, [8] type, [9..20] payload XOR per-counter keystream, [21..22] CRC.
static class Synth
{
    // Bytes 0..5 fixed; byte 6 = light ID XOR 0x04 (Master 1 -> 05, Slave 2 -> 06, All 255 -> FB).
    public static readonly byte[] Header = { 0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E, 0x05 };
    public static byte LightId = 1;           // set per fixture before building packets; 255 = all lights
    // Keystream for bytes 9..20, per counter, taken from captured static-color packets with the color XORed out.
    static readonly Dictionary<byte, byte[]> K = new()
    {
        [0x80] = new byte[] { 0x0E, 0x88, 0x15, 0x1B, 0x6B, 0x80, 0x79, 0xF0, 0xD4, 0x0C, 0xB6, 0x2E },
        [0x81] = new byte[] { 0x29, 0xED, 0xCE, 0xFD, 0xB0, 0xBA, 0x1E, 0x2A, 0xD4, 0x0C, 0xB6, 0x2E },
        [0x82] = new byte[] { 0xB0, 0xB5, 0x28, 0xFA, 0x36, 0x3D, 0x60, 0xAB, 0xD4, 0x0C, 0xB6, 0x2E },
        [0x83] = new byte[] { 0x6B, 0x53, 0xF3, 0xC0, 0x51, 0xE7, 0xA3, 0x33, 0xD4, 0x0C, 0xB6, 0x2E },
    };
    static readonly string CounterFile = Path.Combine(Path.GetTempPath(), "synkitt_counter.txt");
    public static byte NextCounter()
    {
        byte c = 0x83;
        try { c = Convert.ToByte(File.ReadAllText(CounterFile).Trim(), 16); } catch { }
        c = (byte)(c == 0x80 ? 0x83 : c - 1);
        File.WriteAllText(CounterFile, c.ToString("X2"));
        return c;
    }
    public static ushort Crc(byte[] p)
    {
        // CRC-16 reflected poly 0x1021, init 0, over bytes 0..20 (header incl. the ID byte), XOR 0x0E5E, little-endian.
        ushort c = 0;
        for (int i = 0; i <= 20; i++) { c ^= p[i]; for (int k = 0; k < 8; k++) c = (ushort)((c & 1) != 0 ? (c >> 1) ^ 0x8408 : c >> 1); }
        return (ushort)(c ^ 0x0E5E);
    }
    public static byte[] Build(byte counter, byte type, byte[] plain12)
    {
        var p = new byte[23];
        Header.CopyTo(p, 0); p[6] = (byte)(LightId ^ 0x04); p[7] = counter; p[8] = type;
        var k = K[counter];
        for (int i = 0; i < 12; i++) p[9 + i] = (byte)(plain12[i] ^ k[i]);
        ushort crc = Crc(p); p[21] = (byte)(crc & 0xFF); p[22] = (byte)(crc >> 8);
        return p;
    }
    public static byte[] Color(byte r, byte g, byte b) => Build(NextCounter(), 0xE1, new byte[] { 0, 0, 0, 0, 0, 0, r, g, b, 0, 0, 0 });
    // Arm packet (type E4): the app sends this before every effect select; the bar ignores pattern/segment packets without it.
    public static byte[] Arm() => Build(NextCounter(), 0xE4, new byte[] { 0, 0x3B, 6, 1, 1, 0, 0, 0, 0, 0, 0, 0 });
    public static byte[] Pattern(byte id, byte speed) => Build(NextCounter(), 0xE1, new byte[] { 1, id, speed, 0x86, 0, 8, 0, 1, 2, 3, 4, 5 });
    // Brightness packet. In static mode it must carry the current color (the bar applies both).
    public static byte[] Dim(byte level, bool patternMode, byte speed = 0x0F, byte r = 0xFF, byte g = 0xFF, byte b = 0xFF) => patternMode
        ? Build(NextCounter(), 0xEE, new byte[] { 0, level, speed, 0x86, 0, 8, 0, 1, 2, 3, 4, 5 })
        : Build(NextCounter(), 0xEE, new byte[] { 0, level, 0, 0, 0, 0, r, g, b, 0, 0, 0 });
    // Segment/motion family: byte10 = effect id, byte11 = speed, byte12 = 0x82, byte14 = LEDs per group, tail 00 02 04.
    public static byte[] Segment(byte id, byte speed, byte group) => Build(NextCounter(), 0xE1, new byte[] { 0, id, speed, 0x82, 0, group, 0, 2, 4, 0, 0, 0 });
    // Generic effect template: [flag, code, speed, palette, 00, group, tail(6)].
    //   flag    = byte 9  (01 for 7-color palettes, else 00)
    //   code    = byte 10 (motion + direction, e.g. Rainbow 90/10/21/A1)
    //   palette = byte 12 (82 = RGB triple, 83 = two-color pair, 86 = seven colors)
    //   group   = byte 14 (LEDs per group for segment effects; 08 as captured for most)
    //   tail    = bytes 15..20 (palette color indices R=0 G=2 B=4, or 00 01 02 03 04 05 for seven colors)
    public static byte[] Effect(byte flag, byte code, byte speed, byte palette, byte group, byte[] tail)
    {
        var p = new byte[12]; p[0] = flag; p[1] = code; p[2] = speed; p[3] = palette; p[4] = 0; p[5] = group;
        for (int i = 0; i < 6 && i < tail.Length; i++) p[6 + i] = tail[i];
        return Build(NextCounter(), 0xE1, p);
    }
    public static byte[] Power(bool on) => Build(NextCounter(), 0xE2, new byte[] { 3, 0, 0, (byte)(on ? 0 : 3), 1, 0, 0x1F, 0x6F, 0xF8, 0, 0, 0 });

    // Self-check against captured packets: CRC must reproduce, and blue must rebuild exactly.
    public static void SelfTest()
    {
        var blue = new byte[] { 0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E, 0x05, 0x82, 0xE1, 0xB0, 0xB5, 0x28, 0xFA, 0x36, 0x3D, 0x60, 0xAB, 0x2B, 0x0C, 0xB6, 0x2E, 0xB3, 0x5C };
        var crc = Crc(blue);
        Console.WriteLine($"crc check: {crc & 0xFF:X2} {crc >> 8:X2} (expect B3 5C)  [light id {LightId}]");
        var rebuilt = Build(0x82, 0xE1, new byte[] { 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0, 0, 0 });
        Console.WriteLine($"rebuild blue: {(rebuilt.SequenceEqual(blue) ? "OK" : "MISMATCH " + BitConverter.ToString(rebuilt))}");
        var rb = new byte[] { 0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E, 0x05, 0x80, 0xE1, 0x0F, 0x18, 0x1A, 0x9D, 0x6B, 0x88, 0x79, 0xF1, 0xD6, 0x0F, 0xB2, 0x2B, 0xF1, 0xF9 };
        var rb2 = Build(0x80, 0xE1, new byte[] { 1, 0x90, 0x0F, 0x86, 0, 8, 0, 1, 2, 3, 4, 5 });
        Console.WriteLine($"rebuild rainbow: {(rb2.SequenceEqual(rb) ? "OK" : "MISMATCH " + BitConverter.ToString(rb2))}");
        // ID addressing: red sent by the app to Slave (ID 2) and All (ID 255).
        var slave = new byte[] { 0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E, 0x06, 0x81, 0xE1, 0x29, 0xED, 0xCE, 0xFD, 0xB0, 0xBA, 0xE1, 0x2A, 0xD4, 0x0C, 0xB6, 0x2E, 0xAC, 0xBF };
        var all = new byte[] { 0x6D, 0xB6, 0x43, 0xD5, 0xAE, 0x0E, 0xFB, 0x83, 0xE1, 0x6B, 0x53, 0xF3, 0xC0, 0x51, 0xE7, 0x5C, 0x33, 0xD4, 0x0C, 0xB6, 0x2E, 0xEE, 0x7C };
        byte keep = LightId;
        LightId = 2;   var s2 = Build(0x81, 0xE1, new byte[] { 0, 0, 0, 0, 0, 0, 0xFF, 0, 0, 0, 0, 0 });
        LightId = 255; var s255 = Build(0x83, 0xE1, new byte[] { 0, 0, 0, 0, 0, 0, 0xFF, 0, 0, 0, 0, 0 });
        LightId = keep;
        Console.WriteLine($"rebuild slave red: {(s2.SequenceEqual(slave) ? "OK" : "MISMATCH " + BitConverter.ToString(s2))}");
        Console.WriteLine($"rebuild all red:   {(s255.SequenceEqual(all) ? "OK" : "MISMATCH " + BitConverter.ToString(s255))}");
    }
}
