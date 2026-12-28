# Regenerate modes from captures, recompile the single-file bridge, package the GDTF, and save to Dropbox.
param([string]$Version = 'v0.5')
$ErrorActionPreference = 'Stop'
$proj = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$bridge = Join-Path $proj 'bridge'
$src = Join-Path $env:LOCALAPPDATA 'Temp\claude\63a88e3876d93194\4cc4a715-d3bc-43b6-b8e4-729ef795c04b\scratchpad\blebridge'
if (-not (Test-Path (Join-Path $src 'blebridge.csproj'))) { $src = $bridge }   # fall back to the project copy of the source
$dist = Join-Path $bridge 'dist'
$dropbox = $env:SYNCLIGHTS_BACKUP_DIR   # folder to copy the finished project to (for example a Dropbox folder)
if (-not $dropbox) { throw 'Set SYNCLIGHTS_BACKUP_DIR to the folder the finished project should be copied to.' }

"[1/5] regenerate"
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bridge 'gen.ps1')
$x = [xml](Get-Content (Join-Path $proj 'gdtf\src\description.xml') -Raw)
"  profile ok: $($x.GDTF.FixtureType.DMXModes.DMXMode.Name)"

"[2/5] compile"
Push-Location $src
dotnet publish -c Release -r win-x64 --self-contained true -p:PublishSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true -o $dist -nologo -v q 2>&1 | Select-String 'error' | ForEach-Object { throw "publish failed: $_" }
Pop-Location
Copy-Item (Join-Path $bridge 'config.json') $dist -Force

"[3/5] verify bridge loads config"
$log = Join-Path $env:TEMP 'bridge_final.log'
$p = Start-Process -FilePath (Join-Path $dist 'blebridge.exe') -ArgumentList 'bridge', (Join-Path $dist 'config.json') -RedirectStandardOutput $log -WindowStyle Hidden -PassThru
Start-Sleep 3; Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
$loaded = (Get-Content $log | Select-String 'config:').ToString()
"  $loaded"

"[4/5] package GDTF $Version"
$g = Join-Path $proj 'gdtf'
Remove-Item (Join-Path $g '*.gdtf'), (Join-Path $g '*.zip') -Force -ErrorAction SilentlyContinue
$zip = Join-Path $g "Synkitt@Sync_Lights_Bar@$Version.zip"
Compress-Archive -Path (Join-Path $g 'src\description.xml') -DestinationPath $zip
Rename-Item $zip "Synkitt@Sync_Lights_Bar@$Version.gdtf"
$readme = Join-Path $proj 'README.md'
$utf8 = New-Object System.Text.UTF8Encoding($false)   # read and write as UTF-8 without BOM (PS 5.1 defaults garble non-ASCII)
[IO.File]::WriteAllText($readme, ([IO.File]::ReadAllText($readme, $utf8) -replace 'Synkitt@Sync_Lights_Bar@v[0-9.]+\.gdtf', "Synkitt@Sync_Lights_Bar@$Version.gdtf"), $utf8)

"[5/5] save to Dropbox"
Remove-Item (Join-Path $dropbox 'gdtf\*.gdtf') -Force -ErrorAction SilentlyContinue
robocopy $proj $dropbox /E /NFL /NDL /NJH /NJS /NP /XF bridge_test.log | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE)" }
$saved = Get-ChildItem $dropbox -Recurse -File
"  saved $($saved.Count) files to $dropbox"
"FINALIZE OK: $loaded, GDTF $Version"
