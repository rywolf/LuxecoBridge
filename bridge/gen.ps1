# Generate bridge config "modes" entries and GDTF ChannelSets from captures\submodes.tsv.
# Usage: powershell -File gen.ps1   (run from the bridge folder; writes config.json and ..\gdtf\src\description.xml in place)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$tsv = Join-Path $here '..\captures\submodes.tsv'
$cfgPath = Join-Path $here 'config.json'
$xmlPath = Join-Path $here '..\gdtf\src\description.xml'

$Keys = @{ '80' = '0E 88 15 1B 6B 80 79 F0 D4 0C B6 2E'; '81' = '29 ED CE FD B0 BA 1E 2A D4 0C B6 2E';
        '82' = 'B0 B5 28 FA 36 3D 60 AB D4 0C B6 2E'; '83' = '6B 53 F3 C0 51 E7 A3 33 D4 0C B6 2E' }
$motionOrder = 'Rainbow','Running','Wave','Tailing','Stretch','Meteor','Pull-Close','Stack','Stack-Pop','Fade','Flash','Smooth','Strobe'

# 1. Read and decode, keeping the first row with a packet per (mode, submode)
$seen = @{}; $entries = @()
foreach ($line in (Get-Content $tsv | Select-Object -Skip 1)) {
    $f = $line -split "`t"; if ($f.Count -lt 4 -or -not $f[3]) { continue }
    $key = "$($f[0])|$($f[1])"; if ($seen.ContainsKey($key)) { continue }
    $b = $f[3].Trim() -split ' '; if ($b.Count -lt 23 -or $b[8] -ne 'E1') { continue }
    $kk = $Keys[$b[7]] -split ' '
    $p = 0..11 | ForEach-Object { '{0:X2}' -f ([Convert]::ToInt32($b[9 + $_], 16) -bxor [Convert]::ToInt32($kk[$_], 16)) }
    $seen[$key] = $true
    $entries += [pscustomobject]@{ Mode = $f[0]; Name = $f[1]; Flag = $p[0]; Code = $p[1]; Speed = $p[2]; Palette = $p[3]; Group = $p[5]; Tail = ($p[6..11] -join ' ') }
}
$entries = $entries | Sort-Object { [array]::IndexOf($motionOrder, $_.Mode) }, { $entries.IndexOf($_) }
"decoded $($entries.Count) sub-modes"

# 2. Assign 16-bit DMX values: 256 + 128*i (coarse byte = i/2 + 1 ... keeps 0-255 free for 'off')
$i = 0; $cfgModes = @(); $sets = @()
foreach ($e in $entries) {
    $v = 256 + 128 * $i; $i++
    $name = "$($e.Name)"
    $cfgModes += [ordered]@{ dmxFrom = $v; name = $name; motion = $e.Mode; flag = $e.Flag; code = $e.Code; palette = $e.Palette; tail = $e.Tail }
    $sets += "                <ChannelSet Name=""$([System.Security.SecurityElement]::Escape($name))"" DMXFrom=""$v/2""/>"
}

# 3. Write config.json (preserve everything except modes)
$cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json
$out = [ordered]@{}
foreach ($prop in $cfg.PSObject.Properties) { if ($prop.Name -ne 'modes') { $out[$prop.Name] = $prop.Value } }
$out['modes'] = $cfgModes
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText($cfgPath, ($out | ConvertTo-Json -Depth 6), $utf8)
"wrote $($cfgModes.Count) modes to config.json"

# 4. Splice ChannelSets into description.xml between the markers
$xml = [IO.File]::ReadAllText($xmlPath, $utf8)
$start = $xml.IndexOf('<!-- MODE-SETS-START -->'); $end = $xml.IndexOf('<!-- MODE-SETS-END -->')
if ($start -lt 0 -or $end -lt 0) { throw 'markers not found in description.xml' }
$block = "<!-- MODE-SETS-START -->`n" + ($sets -join "`n") + "`n                "
$xml = $xml.Substring(0, $start) + $block + $xml.Substring($end)
[IO.File]::WriteAllText($xmlPath, $xml, $utf8)
"wrote $($sets.Count) ChannelSets to description.xml"
