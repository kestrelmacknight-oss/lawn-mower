<#
  Builds the Lawn Mower installer: build\installer\output\LawnMower-Setup-<version>.exe

  Used by .github/workflows/installer.yml, and works the same on your own PC:
    powershell -ExecutionPolicy Bypass -File tools\installer\build.ps1

  Needs: Windows, a 64-bit Python 3.14 to run pip (-Python, default "python"), and Inno Setup 6
  (winget install JRSoftware.InnoSetup, or -Iscc <path to ISCC.exe>). -NoCompile stops after
  staging, for checking the staged app without Inno Setup.

  Steps: the embeddable Python from python.org, the packages from requirements.txt minus the
  NVIDIA GPU libraries (the installer downloads those only if wanted), ffmpeg, the app files,
  the launchers, the pinned optional downloads, then Inno Setup.
#>
param(
    [string]$Python = 'python',
    [string]$Iscc = '',
    [switch]$NoCompile
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar

$PyVersion  = '3.14.3'   # bundled Python; the pip Python must be the same 3.14 minor version
$FfmpegUrl  = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'

$Root  = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$Build = Join-Path $Root 'build\installer'
$Stage = Join-Path $Build 'stage'
$Dl    = Join-Path $Build 'downloads'
$Out   = Join-Path $Build 'output'

function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Check-Exit($what) { if ($LASTEXITCODE) { throw "$what failed (exit code $LASTEXITCODE)" } }

function Get-File($url, $name) {
    $path = Join-Path $Dl $name
    if (-not (Test-Path $path)) {
        Write-Host "    downloading $url"
        Invoke-WebRequest -Uri $url -OutFile "$path.part" -UseBasicParsing
        Move-Item "$path.part" $path
    }
    $path
}

# ---- version ----
$m = Select-String -Path (Join-Path $Root 'lawnmower.py') -Pattern '^VERSION = "([^"]+)"'
if (-not $m) { throw 'Could not find VERSION in lawnmower.py' }
$Version = $m.Matches[0].Groups[1].Value
Step "Lawn Mower $Version"

$pyMinor = (& $Python -c "import sys, struct; print('%d.%d %d' % (sys.version_info[0], sys.version_info[1], struct.calcsize('P') * 8))").Trim()
Check-Exit "Running $Python"
$want = ($PyVersion -split '\.')[0..1] -join '.'
if ($pyMinor -ne "$want 64") { throw "The pip Python is '$pyMinor'; it must be 64-bit Python $want to match the bundled $PyVersion." }

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Force $Stage, $Dl, $Out | Out-Null

# ---- Python ----
Step "Embeddable Python $PyVersion"
$zip = Get-File "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip" "python-$PyVersion-embed-amd64.zip"
$PyDir = Join-Path $Stage 'python'
Expand-Archive $zip $PyDir
$pth = Get-ChildItem $PyDir -Filter 'python3*._pth' | Select-Object -First 1
if (-not $pth) { throw 'The embeddable Python has no ._pth file' }
$zipName = (Get-ChildItem $PyDir -Filter 'python3*.zip' | Select-Object -First 1).Name
# The ._pth file puts Python in isolated mode, where a script's own folder isn't on the path,
# so list it: .. is the app folder (lawnmower.py imports its sibling modules), site-packages the
# bundled packages, ..\gpu the NVIDIA libraries the installer may add.
# No "import site": it would also load packages from the user's own Python folder
# (AppData\Roaming\Python), which could clash. None of the bundled packages need .pth files.
Set-Content -Path $pth.FullName -Encoding Ascii -Value @($zipName, '.', '..', 'Lib\site-packages', '..\gpu')

# ---- packages ----
Step 'Packages (everything in requirements.txt except the nvidia-* GPU libraries)'
$core = Join-Path $Build 'core-requirements.txt'
Get-Content (Join-Path $Root 'requirements.txt') | Where-Object { $_ -notmatch '^\s*nvidia-' } | Set-Content $core -Encoding Ascii
$site = Join-Path $PyDir 'Lib\site-packages'
& $Python -m pip install --disable-pip-version-check --no-warn-script-location --target $site -r $core
Check-Exit 'pip install'
# Precompile so the first start isn't slow. A few packages ship files that don't compile; that's fine.
& (Join-Path $PyDir 'python.exe') -m compileall -q -j 0 $site | Out-Null

# ---- ffmpeg ----
Step 'ffmpeg (gyan.dev release essentials build)'
$ffZip = Get-File $FfmpegUrl 'ffmpeg-release-essentials.zip'
$ffSha = (Invoke-WebRequest -Uri "$FfmpegUrl.sha256" -UseBasicParsing).Content
if ($ffSha -is [byte[]]) { $ffSha = [Text.Encoding]::ASCII.GetString($ffSha) }
$ffSha = ($ffSha.Trim() -split '\s+')[0]
if ((Get-FileHash $ffZip -Algorithm SHA256).Hash -ne $ffSha.ToUpper()) {
    Remove-Item $ffZip   # probably a newer release than the cached zip; the next run downloads it again
    throw 'ffmpeg zip does not match its published SHA-256 (deleted the download; run again)'
}
$ffTmp = Join-Path $Build 'ffmpeg-unpacked'
if (Test-Path $ffTmp) { Remove-Item $ffTmp -Recurse -Force }
Expand-Archive $ffZip $ffTmp
$ffRoot = (Get-ChildItem $ffTmp -Directory | Select-Object -First 1).FullName
$FfDir = Join-Path $Stage 'ffmpeg'
New-Item -ItemType Directory -Force $FfDir | Out-Null
Copy-Item (Join-Path $ffRoot 'bin\ffmpeg.exe'), (Join-Path $ffRoot 'bin\ffprobe.exe') $FfDir
foreach ($f in 'LICENSE', 'README.txt') { if (Test-Path (Join-Path $ffRoot $f)) { Copy-Item (Join-Path $ffRoot $f) $FfDir } }
Set-Content -Path (Join-Path $FfDir 'SOURCE.txt') -Encoding Ascii -Value @(
    'ffmpeg and ffprobe here are the "release essentials" build from https://www.gyan.dev/ffmpeg/builds/',
    'licensed under the GNU GPL version 3 (see LICENSE). They are separate programs that Lawn Mower runs;',
    'the source code for this build is linked from that page and at https://ffmpeg.org/download.html')
Remove-Item $ffTmp -Recurse -Force

# ---- app ----
Step 'App files and launchers'
Get-ChildItem $Root -Filter '*.py' | Copy-Item -Destination $Stage
Copy-Item (Join-Path $Root 'lawnmower.html'), (Join-Path $Root 'config.example.toml'), (Join-Path $Root 'LICENSE'), (Join-Path $Root 'README.md') $Stage
Copy-Item (Join-Path $Root 'assets') (Join-Path $Stage 'assets') -Recurse
New-Item -ItemType Directory -Force (Join-Path $Stage 'installer') | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'setup_extras.py') (Join-Path $Stage 'installer')
& (Join-Path $Root 'build-launchers.ps1') -OutDir $Stage

# ---- optional downloads ----
Step 'Pinning the optional downloads (GPU libraries, caption model)'
$extras = Join-Path $Build 'extras.iss'
& $Python (Join-Path $PSScriptRoot 'resolve_extras.py') (Join-Path $Root 'requirements.txt') $extras
Check-Exit 'resolve_extras.py'

$size = (Get-ChildItem $Stage -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
Step ("Staged {0:N0} MB in {1}" -f $size, $Stage)
if ($NoCompile) { return }

# ---- Inno Setup ----
if (-not $Iscc) {
    $cands = @((Get-Command ISCC.exe -ErrorAction SilentlyContinue | ForEach-Object Source),
               "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
               "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")
    $Iscc = $cands | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    if (-not $Iscc) { throw 'Inno Setup 6 not found: winget install JRSoftware.InnoSetup, or pass -Iscc <path to ISCC.exe>' }
}
Step 'Compiling the installer'
& $Iscc /Q "/DAppVersion=$Version" "/DStageDir=$Stage" "/DExtras=$extras" "/O$Out" (Join-Path $PSScriptRoot 'LawnMower.iss')
Check-Exit 'Inno Setup'
$exe = Join-Path $Out "LawnMower-Setup-$Version.exe"
Step ("Built {0} ({1:N0} MB)" -f $exe, ((Get-Item $exe).Length / 1MB))
