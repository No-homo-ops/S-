#Requires -Version 5.1
<#
.SYNOPSIS
  Builds the Windows release of Sквиртл (VKMusicDesktop):
  1) PyInstaller onedir/windowed -> releases\win-unpacked\
  2) Inno Setup installer -> releases\VKMusicDesktop-Setup-<version>.exe (if ISCC.exe is found)
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Не найдено .venv. Создайте venv и установите requirements-dev.txt"
}
$spec = Join-Path $root "VKMusicPlayer.spec"
$iss = Join-Path $root "installer\setup.iss"
$releases = Join-Path $root "releases"
$unpacked = Join-Path $releases "win-unpacked"
$pyiDist = Join-Path $root "build\pyinstaller-dist"
$pyiWork = Join-Path $root "build\pyinstaller-work"

# ---- Version: single source of truth app/version.py -------------------------
$versionFile = Join-Path $root "app\version.py"
if (-not (Test-Path $versionFile)) { throw "Не найден $versionFile" }
$versionText = Get-Content -Raw -Encoding UTF8 $versionFile
$m = [regex]::Match($versionText, 'APP_VERSION\s*=\s*["'']([^"'']+)["'']')
if (-not $m.Success) { throw "В app\version.py не найдена константа APP_VERSION" }
$version = $m.Groups[1].Value
Write-Host "Sквиртл version: $version"

# ---- Preconditions -----------------------------------------------------------
$libmpv = Join-Path $root "resources\bin\libmpv-2.dll"
if (-not (Test-Path $libmpv)) {
    $alt = Join-Path $root "resources\bin\mpv-2.dll"
    if (Test-Path $alt) { $libmpv = $alt } else { throw "Не найден libmpv-2.dll / mpv-2.dll в resources\bin" }
}
$ffmpeg = Join-Path $root "resources\bin\ffmpeg.exe"
if (-not (Test-Path $ffmpeg)) { throw "Не найден ffmpeg.exe в resources\bin" }
$ico = Join-Path $root "assets\app_icon.ico"
$png = Join-Path $root "assets\app_icon.png"
if (-not (Test-Path $ico) -or -not (Test-Path $png)) { throw "Не найдены assets\app_icon.ico / app_icon.png" }
if (-not (Test-Path $spec)) { throw "Не найден $spec" }

# ---- 1. PyInstaller onedir/windowed build -----------------------------------
if (Test-Path $pyiDist) { Remove-Item $pyiDist -Recurse -Force }
if (Test-Path $pyiWork) { Remove-Item $pyiWork -Recurse -Force }
New-Item -ItemType Directory -Path $releases -Force | Out-Null

$pyiArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--distpath", $pyiDist,
    "--workpath", $pyiWork,
    $spec
)
Write-Host "PyInstaller: сборка onedir/windowed..."
$prevEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $py @pyiArgs 2>&1 | ForEach-Object { Write-Host $_ }
$pyiCode = $LASTEXITCODE
$ErrorActionPreference = $prevEap
if ($pyiCode -ne 0) { throw "PyInstaller завершился с кодом $pyiCode" }

$builtDir = Join-Path $pyiDist "VKMusicDesktop"
$builtExe = Join-Path $builtDir "VKMusicDesktop.exe"
if (-not (Test-Path $builtExe)) { throw "PyInstaller не создал $builtExe" }

# ---- 2. Publish portable build to releases\win-unpacked ----------------------
if (Test-Path $unpacked) { Remove-Item $unpacked -Recurse -Force }
New-Item -ItemType Directory -Path $unpacked -Force | Out-Null
Copy-Item (Join-Path $builtDir "*") $unpacked -Recurse -Force

# Sanity check bundled resources.
$required = @(
    (Join-Path $unpacked "VKMusicDesktop.exe"),
    (Join-Path $unpacked "_internal\assets\app_icon.ico"),
    (Join-Path $unpacked "_internal\assets\app_icon.png"),
    (Join-Path $unpacked "_internal\ffmpeg.exe"),
    (Join-Path $unpacked "_internal\libmpv-2.dll"),
    (Join-Path $unpacked "_internal\certifi\cacert.pem")
)
if (-not (Test-Path (Join-Path $unpacked "_internal\libmpv-2.dll"))) {
    $required += (Join-Path $unpacked "_internal\mpv-2.dll")
}
foreach ($req in $required) {
    if (-not (Test-Path $req)) { throw "В сборке отсутствует обязательный файл: $req" }
}
$styleSrc = Join-Path $root "app\ui\styles\theme.qss"
$styleDst = Join-Path $unpacked "_internal\app\ui\styles\theme.qss"
if ((Test-Path $styleSrc) -and -not (Test-Path $styleDst)) {
    throw "В сборке отсутствует theme.qss: $styleDst"
}
Write-Host "Portable build: $unpacked"

# ---- 3. Inno Setup installer (if ISCC.exe is available) ----------------------
function Find-Iscc {
    $cmd = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -and (Test-Path $cmd.Source)) { return $cmd.Source }
    $candidates = @(
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

$iscc = Find-Iscc
if ($iscc -and (Test-Path $iss)) {
    $setupExe = Join-Path $releases ("VKMusicDesktop-Setup-{0}.exe" -f $version)
    if (Test-Path $setupExe) { Remove-Item $setupExe -Force }
    Write-Host "Inno Setup: компиляция установщика ($iscc)..."
    $ErrorActionPreference = "Continue"
    & $iscc ("/DMyAppVersion={0}" -f $version) $iss 2>&1 | ForEach-Object { Write-Host $_ }
    $isccCode = $LASTEXITCODE
    $ErrorActionPreference = $prevEap
    if ($isccCode -ne 0) { throw "ISCC.exe завершился с кодом $isccCode" }
    if (-not (Test-Path $setupExe)) { throw "Установщик не найден: $setupExe" }
    Write-Host "Установщик готов: $setupExe"
} else {
    Write-Host ""
    Write-Host "Inno Setup 6 (ISCC.exe) не найден — установщик не скомпилирован."
    Write-Host "Готовый portable-билд остался в: releases\win-unpacked\"
    Write-Host "Установите Inno Setup и повторите сборку:"
    Write-Host "    winget install JRSoftware.InnoSetup"
}

Write-Host ""
Write-Host "Готово. Артефакты в папке: $releases"
Get-ChildItem $releases -Force | ForEach-Object {
    if ($_.PSIsContainer) { Write-Host ("  [dir]  {0}" -f $_.Name) }
    else { Write-Host ("  [file] {0} ({1:N0} байт)" -f $_.Name, $_.Length) }
}
