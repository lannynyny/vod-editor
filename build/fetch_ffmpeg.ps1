<#
  fetch_ffmpeg.ps1 — download a static Windows ffmpeg build and stage ffmpeg.exe +
  ffprobe.exe (and its LICENSE) into build/ffmpeg/ for bundling by PyInstaller.

  Uses the gyan.dev "release-essentials" build: self-contained, includes the standard
  filter set we rely on (loudnorm, freezedetect, silencedetect) and libx264. It is a
  GPL build, so the bundled LICENSE must ship with the installer.

  Run from the repo root in PowerShell:
      powershell -ExecutionPolicy Bypass -File build\fetch_ffmpeg.ps1
#>

$ErrorActionPreference = "Stop"
$dest = Join-Path $PSScriptRoot "ffmpeg"
$tmp  = Join-Path $env:TEMP ("ffmpeg_dl_" + [guid]::NewGuid().ToString("N"))
$zip  = Join-Path $tmp "ffmpeg.zip"
$url  = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

New-Item -ItemType Directory -Force -Path $dest, $tmp | Out-Null

Write-Host "Downloading ffmpeg from $url ..."
Invoke-WebRequest -Uri $url -OutFile $zip

Write-Host "Extracting ..."
Expand-Archive -Path $zip -DestinationPath $tmp -Force

# The zip extracts to ffmpeg-*-essentials_build\bin\{ffmpeg,ffprobe}.exe
$bin = Get-ChildItem -Path $tmp -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
if (-not $bin) { throw "ffmpeg.exe not found in the downloaded archive." }
$buildRoot = Split-Path (Split-Path $bin.FullName)   # ...\ffmpeg-*-essentials_build

Copy-Item (Join-Path $buildRoot "bin\ffmpeg.exe")  (Join-Path $dest "ffmpeg.exe")  -Force
Copy-Item (Join-Path $buildRoot "bin\ffprobe.exe") (Join-Path $dest "ffprobe.exe") -Force
$lic = Join-Path $buildRoot "LICENSE"
if (Test-Path $lic) { Copy-Item $lic (Join-Path $dest "ffmpeg-LICENSE.txt") -Force }

Remove-Item -Recurse -Force $tmp

Write-Host "`nStaged into $dest :"
Get-ChildItem $dest | Format-Table Name, Length
& (Join-Path $dest "ffmpeg.exe") -hide_banner -version | Select-Object -First 1
