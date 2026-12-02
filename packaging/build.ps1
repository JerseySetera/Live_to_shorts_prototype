# Builds the Live Clip Studio beta installer.
#   powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# Output: dist\LiveClipStudio-Setup-<version>.exe  (and dist\LiveClipStudio\ portable folder)
# Needs: Python with requirements.txt + pyinstaller, FFmpeg installed, Inno Setup 6.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$version = (python -c "import sys; sys.path.insert(0, '.'); from app import config; print(config.APP_VERSION)").Trim()
Write-Host "Building Live Clip Studio $version" -ForegroundColor Yellow

# 1. Tests must pass before anything ships.
python -m pytest -q -p no:warnings
if ($LASTEXITCODE -ne 0) { throw "Tests failed - not building." }

# 2. Python app -> dist\LiveClipStudio\LiveClipStudio.exe
Remove-Item -Recurse -Force build, dist\LiveClipStudio -ErrorAction SilentlyContinue
python -m PyInstaller --noconfirm --clean --distpath dist --workpath build packaging\LiveClipStudio.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

# 3. Bundle FFmpeg next to the exe (the app looks in .\ffmpeg first).
$ffmpeg = (Get-Command ffmpeg -ErrorAction Stop).Source
$ffmpegReal = (Get-Item $ffmpeg).Target
if (-not $ffmpegReal) { $ffmpegReal = $ffmpeg }
if ($ffmpegReal -is [array]) { $ffmpegReal = $ffmpegReal[0] }
$ffBin = Split-Path -Parent $ffmpegReal
$ffRoot = Split-Path -Parent $ffBin
$dest = "dist\LiveClipStudio\ffmpeg"
New-Item -ItemType Directory -Force $dest | Out-Null
Copy-Item (Join-Path $ffBin "ffmpeg.exe"), (Join-Path $ffBin "ffprobe.exe") $dest
if (Test-Path (Join-Path $ffRoot "LICENSE")) { Copy-Item (Join-Path $ffRoot "LICENSE") (Join-Path $dest "LICENSE.txt") }
Copy-Item packaging\THIRD_PARTY_NOTICES.txt dist\LiveClipStudio\
Copy-Item packaging\TESTER_GUIDE.txt dist\LiveClipStudio\ -ErrorAction SilentlyContinue

# 4. Installer.
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 not found (winget install JRSoftware.InnoSetup)." }
& $iscc "/DAppVersion=$version" packaging\installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }

$setup = Get-Item "dist\LiveClipStudio-Setup-$version.exe"
Write-Host ("Done: {0}  ({1:N0} MB)" -f $setup.FullName, ($setup.Length / 1MB)) -ForegroundColor Green
