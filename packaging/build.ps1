# Builds dist\AutoMarker, a folder that runs without Python being installed, and the single-file installer.
# -InstallerOnly packs the existing folder again, -FolderOnly leaves the installer out.
param([switch]$InstallerOnly, [switch]$FolderOnly, [string]$Dist = 'dist')
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot
$py = Join-Path $root '.venv\Scripts\python.exe'
Set-Location $root
foreach ($need in 'tools\ffmpeg', 'tools\innosetup\ISCC.exe', 'models\hub') {
    if (-not (Test-Path (Join-Path $root $need))) { throw "$need is missing. README.md, section Build, says where it comes from" }
}

if (-not $InstallerOnly) {
$env:QT_QPA_PLATFORM = 'offscreen'
@'
import sys
from PySide6.QtWidgets import QApplication
app = QApplication([])
from automarker.ui.app import icon
assert icon().pixmap(64, 64).save(sys.argv[1], "ICO")
'@ | & $py - (Join-Path $PSScriptRoot 'automarker.ico')
if ($LASTEXITCODE) { throw 'The icon could not be created' }
Remove-Item env:QT_QPA_PLATFORM

& $py -m PyInstaller --noconfirm --log-level WARN --distpath $Dist --workpath build (Join-Path $PSScriptRoot 'automarker.spec')
if ($LASTEXITCODE) { throw 'PyInstaller failed' }

$out = Join-Path $root "$Dist\AutoMarker"
Get-ChildItem (Join-Path $root 'tools\ffmpeg') -Recurse -Include ffmpeg.exe, ffprobe.exe | Copy-Item -Destination $out
Copy-Item (Join-Path $root 'models') $out -Recurse -Force
$license = Get-ChildItem (Join-Path $root 'tools\ffmpeg') -Recurse -Filter LICENSE | Select-Object -First 1
Copy-Item $license.FullName (Join-Path $out 'FFmpeg LICENSE.txt')
$size = (Get-ChildItem $out -Recurse -File | Measure-Object Length -Sum).Sum / 1GB
"Built $out ({0:N1} GB)" -f $size
if ($FolderOnly) { return }
}

$version = (& $py -c 'import automarker; print(automarker.__version__)').Trim()
& (Join-Path $root 'tools\innosetup\ISCC.exe') /Qp "/DAppVersion=$version" (Join-Path $PSScriptRoot 'installer.iss')
if ($LASTEXITCODE) { throw 'The installer could not be built' }
$setup = Get-Item (Join-Path $root "dist\AutoMarker-Setup-$version.exe")
"Built $($setup.FullName) ({0:N2} GB)" -f ($setup.Length / 1GB)
