$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "Не найдено .venv. Создайте venv и установите requirements-dev.txt"
}

$name = "VKMusicDesktop"

# Preserve portable userdata (config, DB, cache, logs) next to the built exe.
$userdataBackup = Join-Path $env:TEMP ("vkmusicplayer_userdata_" + [guid]::NewGuid().ToString("N"))
if (Test-Path "dist\$name\userdata") {
    Copy-Item "dist\$name\userdata" $userdataBackup -Recurse -Force
}

if (Test-Path dist) { Remove-Item dist -Recurse -Force }
if (Test-Path build) { Remove-Item build -Recurse -Force }

$args = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--windowed",
    "--onedir",
    "--name", $name,
    "--paths", ".",
    "--icon=assets/app_icon.ico",
    "--add-data", "assets;assets",
    "--add-data", "app/ui/styles;app/ui/styles",
    "--add-data", "app/ui/assets;app/ui/assets",
    "--hidden-import", "mpv",
    "--hidden-import", "PySide6.QtSvg",
    "--hidden-import", "keyring.backends.Windows",
    "run.py"
)

if (Test-Path "resources\bin\libmpv-2.dll") {
    $args += @("--add-binary", "resources/bin/libmpv-2.dll;.")
} elseif (Test-Path "resources\bin\mpv-2.dll") {
    $args += @("--add-binary", "resources/bin/mpv-2.dll;.")
} else {
    Write-Warning "libmpv-2.dll не найден в resources\bin. Сборка продолжится, но воспроизведение потребует DLL рядом с exe."
}

if (Test-Path "resources\bin\ffmpeg.exe") {
    $args += @("--add-binary", "resources/bin/ffmpeg.exe;.")
} else {
    Write-Warning "ffmpeg.exe не найден в resources\bin. Сборка продолжится, но кэширование URL-треков потребует ffmpeg рядом с exe."
}

& $py @args
if ($LASTEXITCODE -ne 0) { throw "PyInstaller завершился с кодом $LASTEXITCODE" }

if (Test-Path $userdataBackup) {
    if (-not (Test-Path "dist\$name\userdata")) { New-Item -ItemType Directory -Path "dist\$name\userdata" -Force | Out-Null }
    Copy-Item (Join-Path $userdataBackup "*") "dist\$name\userdata" -Recurse -Force
    Remove-Item $userdataBackup -Recurse -Force
}

Write-Host "Сборка готова: dist\$name\$name.exe"
