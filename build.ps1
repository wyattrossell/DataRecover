# Builds DataRecover.exe (one file, no installation needed) into .\dist
# Usage:  powershell -ExecutionPolicy Bypass -File build.ps1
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

& $py "$work\src\make_icon.py" "$work\src\assets\DataRecover.ico"
& $py -m PyInstaller --noconfirm --clean --onefile --windowed --name DataRecover `
    --icon "$work\src\assets\DataRecover.ico" `
    --add-data "$work\src\tools;tools" `
    --add-data "$work\src\assets;assets" `
    --distpath "$work\dist" --workpath "$work\build" --specpath $work `
    "$work\src\DataRecover.pyw"
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

New-Item -ItemType Directory -Force (Join-Path $here 'dist') | Out-Null
Copy-Item "$work\dist\DataRecover.exe" (Join-Path $here 'dist\DataRecover.exe') -Force
Copy-Item (Join-Path $here 'tools\THIRD_PARTY_NOTICES.txt') (Join-Path $here 'dist\THIRD_PARTY_NOTICES.txt') -Force
Get-Item (Join-Path $here 'dist\DataRecover.exe') | Select-Object FullName, @{n='MB';e={[math]::Round($_.Length/1MB,1)}}
