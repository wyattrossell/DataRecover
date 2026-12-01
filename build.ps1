# Builds DataRecover into .\dist:
#   DataRecover.exe               one file, runs without installing (portable)
#   DataRecover-Setup-<ver>.exe   installer (needs Inno Setup 6; skipped with a note if it is not installed)
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1 [-NoInstaller]
param([switch]$NoInstaller)
$ErrorActionPreference = 'Stop'
$here  = Split-Path -Parent $MyInvocation.MyCommand.Path
$venv  = Join-Path $env:USERPROFILE '.venvs\datarecover'
$py    = Join-Path $venv 'Scripts\python.exe'
$work  = Join-Path $env:LOCALAPPDATA 'DataRecoverBuild'     # build locally: much faster than a network share

if (-not (Test-Path $py)) {
    python -m venv $venv
    & $py -m pip install --quiet --upgrade pip
    & $py -m pip install --quiet PySide6-Essentials pyinstaller
}
New-Item -ItemType Directory -Force $work | Out-Null
robocopy $here "$work\src" /MIR /XD __pycache__ dist build tests .git /NFL /NDL /NJH /NJS /NP | Out-Null
$version = [regex]::Match((Get-Content "$work\src\datarecover\util.py" -Raw), 'APP_VERSION\s*=\s*"([^"]+)"').Groups[1].Value
if (-not $version) { throw 'Could not read APP_VERSION from datarecover\util.py' }
$dist = Join-Path $here 'dist'
New-Item -ItemType Directory -Force $dist | Out-Null

& $py "$work\src\make_icon.py" "$work\src\assets\DataRecover.ico"
$common = @('--noconfirm', '--clean', '--windowed', '--name', 'DataRecover',
            '--icon', "$work\src\assets\DataRecover.ico",
            '--add-data', "$work\src\tools;tools", '--add-data', "$work\src\assets;assets", '--specpath', $work)

# ---- portable: everything in one .exe -----------------------------------------------------------
& $py -m PyInstaller @common --onefile --distpath "$work\dist" --workpath "$work\build" "$work\src\DataRecover.pyw"
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed (portable build)' }
Copy-Item "$work\dist\DataRecover.exe" (Join-Path $dist 'DataRecover.exe') -Force
Copy-Item (Join-Path $here 'tools\THIRD_PARTY_NOTICES.txt') (Join-Path $dist 'THIRD_PARTY_NOTICES.txt') -Force

# ---- installer: a folder build (starts faster than the one-file build), packed by Inno Setup ------
if (-not $NoInstaller) {
    $iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
              "$env:ProgramFiles\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $iscc) {
        Write-Warning 'Inno Setup 6 was not found, so no installer was built. Install it with: winget install JRSoftware.InnoSetup'
    } else {
        & $py -m PyInstaller @common --onedir --distpath "$work\dist_app" --workpath "$work\build_app" "$work\src\DataRecover.pyw"
        if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed (installer build)' }
        Copy-Item "$work\src\tools\THIRD_PARTY_NOTICES.txt" "$work\dist_app\DataRecover\THIRD_PARTY_NOTICES.txt" -Force
        & $iscc /Qp "/DAppVersion=$version" "/DSourceDir=$work\dist_app\DataRecover" "/DOutputDir=$work\dist" `
            "/DIconFile=$work\src\assets\DataRecover.ico" "$work\src\installer\DataRecover.iss"
        if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed' }
        Copy-Item "$work\dist\DataRecover-Setup-$version.exe" (Join-Path $dist "DataRecover-Setup-$version.exe") -Force
    }
}
Get-ChildItem $dist -Filter *.exe | Select-Object Name, @{n='MB';e={[math]::Round($_.Length/1MB,1)}},
    @{n='SHA256';e={(Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLower()}} | Format-List
