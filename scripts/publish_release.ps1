#Requires -Version 5.1
<#
.SYNOPSIS
  Publishes a clean source copy + Windows installer into github_release\.

.DESCRIPTION
  Run only for the user's command "публикуем" / "публикуем <версия>".
  1) Updates APP_VERSION in app\version.py (auto +1 last numeric segment when no version given).
  2) Verifies build_release.ps1, VKMusicPlayer.spec and installer\setup.iss pick up the version.
  3) Runs the full build via build_release.ps1 and locates releases\VKMusicDesktop-Setup-<version>.exe.
  4) Mirrors clean sources into github_release\ preserving .git\, README.md, .gitignore,
     .env.example, bin\README.txt and resources\bin\README.txt.
  5) Deletes old installers under github_release\, puts the new installer at
     github_release\VKMusicDesktop-Setup-<version>.exe and adds *.exe to github_release\.gitignore.
  6) Scans copied text files for token literals, VK token-prefix examples and personal paths
     (C:\Users\<user>\...) and prints a summary.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Version = "",
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location -LiteralPath $root

$versionFile = Join-Path $root "app\version.py"
$buildScript = Join-Path $root "build_release.ps1"
$specFile = Join-Path $root "VKMusicPlayer.spec"
$issFile = Join-Path $root "installer\setup.iss"
$githubDir = Join-Path $root "github_release"

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message"
}

function Read-TextFile {
    param([string]$Path)
    return [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
}

function Write-TextFileNoBom {
    param([string]$Path, [string]$Text)
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Text, $enc)
}

function Get-AppVersion {
    if (-not (Test-Path -LiteralPath $versionFile)) {
        throw "Не найден файл версии: $versionFile"
    }
    $text = Read-TextFile $versionFile
    $m = [regex]::Match($text, 'APP_VERSION\s*=\s*["'']([^"'']+)["'']')
    if (-not $m.Success) {
        throw "В app\version.py не найдена константа APP_VERSION"
    }
    return $m.Groups[1].Value.Trim()
}

function Get-NextVersion {
    param([string]$Current)
    $m = [regex]::Match($Current, '^(?<core>\d+(?:\.\d+)*)(?<suffix>.*)$')
    if (-not $m.Success) {
        throw "Не удалось автоматически увеличить версию '$Current': ожидается формат вроде 1.0.0 или 0.0.1.Beta"
    }
    $parts = $m.Groups["core"].Value.Split('.')
    $lastIndex = $parts.Length - 1
    $parts[$lastIndex] = [string]([int]$parts[$lastIndex] + 1)
    return (($parts -join '.') + $m.Groups["suffix"].Value)
}

function Set-AppVersion {
    param([string]$NewVersion)
    $text = Read-TextFile $versionFile
    $rx = [regex]'(APP_VERSION\s*=\s*["''])([^"'']*)(["''])'
    if (-not $rx.IsMatch($text)) {
        throw "Не удалось обновить APP_VERSION в app\version.py"
    }
    $updated = $rx.Replace($text, ('${1}' + $NewVersion + '${3}'), 1)
    Write-TextFileNoBom $versionFile $updated
    $check = Get-AppVersion
    if ($check -ne $NewVersion) {
        throw "Проверка версии после записи не прошла: '$check' != '$NewVersion'"
    }
}

function Update-SetupIssVersion {
    param([string]$NewVersion)
    if (-not (Test-Path -LiteralPath $issFile)) {
        throw "Не найден installer\setup.iss"
    }
    $text = Read-TextFile $issFile
    $text = [regex]::Replace(
        $text,
        '(?m)^(\s*#define\s+MyAppVersion\s+")[^"]*(")',
        ('${1}' + $NewVersion + '${2}')
    )
    $text = [regex]::Replace(
        $text,
        '(?m)^(;\s*Build with:\s*ISCC\.exe\s+/DMyAppVersion=)[^\r\n]*',
        ('${1}"' + $NewVersion + '" installer\setup.iss')
    )
    Write-TextFileNoBom $issFile $text
}

function Copy-CleanTree {
    param(
        [string]$SourceDir,
        [string]$DestDir
    )
    if (-not (Test-Path -LiteralPath $SourceDir)) {
        return
    }
    if (Test-Path -LiteralPath $DestDir) {
        Remove-Item -LiteralPath $DestDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    $srcFull = (Resolve-Path -LiteralPath $SourceDir).Path
    $excludedDirs = @(
        "__pycache__", ".venv", "venv", "build", "dist", "releases",
        "userdata", "github_release", ".git", "cache", "logs"
    )
    $excludedFiles = @(
        "*.pyc", "*.pyo", "*.db*", "*.sqlite*",
        "config.json", "portable.flag", ".env", ".env.*", "*.dll", "*.exe",
        "*.tmp", "*.log"
    )
    $files = Get-ChildItem -LiteralPath $srcFull -Recurse -File -Force
    foreach ($file in $files) {
        $rel = $file.FullName.Substring($srcFull.Length).TrimStart('\')
        $segments = @($rel -split '[\\/]')
        $skip = $false
        if ($segments.Length -gt 1) {
            $dirs = $segments[0..($segments.Length - 2)]
            foreach ($seg in $dirs) {
                if ($excludedDirs -contains $seg) {
                    $skip = $true
                    break
                }
            }
        }
        if ($skip) { continue }
        $name = $segments[$segments.Length - 1]
        foreach ($pattern in $excludedFiles) {
            if ($name -like $pattern) {
                $skip = $true
                break
            }
        }
        if ($name -eq "new_icon.png") { $skip = $true }  # draft asset, never publish
        if ($skip) { continue }
        $destFile = Join-Path $DestDir $rel
        $destParent = Split-Path -Parent $destFile
        if ($destParent -and -not (Test-Path -LiteralPath $destParent)) {
            New-Item -ItemType Directory -Path $destParent -Force | Out-Null
        }
        Copy-Item -LiteralPath $file.FullName -Destination $destFile -Force
        $script:copiedFiles += $rel
    }
}

function Get-DirSnapshot {
    param([string]$Dir)
    $map = @{}
    if (-not (Test-Path -LiteralPath $Dir)) {
        return ,$map
    }
    $rootLen = $Dir.TrimEnd('\').Length
    $files = Get-ChildItem -LiteralPath $Dir -Recurse -File -Force
    foreach ($file in $files) {
        $rel = $file.FullName.Substring($rootLen).TrimStart('\')
        if ($rel -eq ".git" -or $rel -like ".git\*" -or $rel -like "*\.git\*") {
            continue
        }
        $map[$rel] = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash
    }
    return ,$map
}

# ---------------------------------------------------------------- version
$Version = ([string]$Version).Trim()
if ($Version -match '^\s*публикуем\s*$') {
    $Version = ""
} elseif ($Version -match '^\s*публикуем\s+(.+)$') {
    $Version = $Matches[1].Trim()
}
$currentVersion = Get-AppVersion
if (-not $Version) {
    $Version = Get-NextVersion $currentVersion
    Write-Step "Версия не указана: $currentVersion -> $Version"
} else {
    if ($Version -notmatch '^[0-9A-Za-z][0-9A-Za-z0-9._ -]*$' -or $Version -match '[\. ]$') {
        throw "Некорректная версия '$Version': допустимы цифры, буквы, точки, дефис и пробел, без недопустимых символов пути"
    }
    Write-Step "Версия из команды: $Version (текущая в app\version.py: $currentVersion)"
}
if ($Version.IndexOfAny([System.IO.Path]::GetInvalidFileNameChars()) -ge 0) {
    throw "Версия содержит недопустимые для имени файла символы: '$Version'"
}

Write-Step "Обновляю единственный источник версии app\version.py"
Set-AppVersion $Version
Write-Step "Синхронизирую fallback-версию в installer\setup.iss"
Update-SetupIssVersion $Version

# Verify the version chain: build_release.ps1, PyInstaller spec, installer script.
$buildText = Read-TextFile $buildScript
$specText = Read-TextFile $specFile
$issText = Read-TextFile $issFile
if ($buildText -notmatch 'APP_VERSION' -or $buildText -notmatch 'app\\version\.py' -or $buildText -notmatch 'MyAppVersion') {
    throw "build_release.ps1 не подхватывает APP_VERSION / MyAppVersion"
}
if ($specText -notmatch 'APP_VERSION' -or $specText -notmatch 'app[\\/]version\.py') {
    throw "VKMusicPlayer.spec не читает APP_VERSION из app\version.py"
}
if ($issText -notmatch ('#define\s+MyAppVersion\s+"' + [regex]::Escape($Version) + '"')) {
    throw "installer\setup.iss не содержит актуальную версию $Version"
}
Write-Host "Проверка цепочки версии: app\version.py -> build_release.ps1 / VKMusicPlayer.spec / installer\setup.iss OK"

# ---------------------------------------------------------------- build
$rootInstaller = Join-Path $root ("releases\VKMusicDesktop-Setup-{0}.exe" -f $Version)
if (-not $SkipBuild) {
    Write-Step "Запускаю полную сборку build_release.ps1"
    & $buildScript
    if (-not (Test-Path -LiteralPath $rootInstaller)) {
        throw "После сборки не найден установщик: $rootInstaller"
    }
} else {
    Write-Host "SkipBuild: используется существующий установщик $rootInstaller"
}
if (-not (Test-Path -LiteralPath $rootInstaller)) {
    throw "Не найден установщик для публикации: $rootInstaller"
}

# ---------------------------------------------------------------- sync source copy
Write-Step "Синхронизирую чистую копию в github_release\"
if (-not (Test-Path -LiteralPath $githubDir)) {
    New-Item -ItemType Directory -Path $githubDir -Force | Out-Null
}
$beforeSnapshot = Get-DirSnapshot $githubDir
$script:copiedFiles = @()

# Preserve resources\bin\README.txt while replacing resources\ (root bin\README.txt is untouched).
$resourcesBinReadme = Join-Path $githubDir "resources\bin\README.txt"
$tmpPreservedReadme = $null
$hadResourcesReadme = Test-Path -LiteralPath $resourcesBinReadme
if ($hadResourcesReadme) {
    $tmpPreservedReadme = Join-Path $env:TEMP ("vkm_publish_readme_" + [guid]::NewGuid().ToString("N") + ".txt")
    Copy-Item -LiteralPath $resourcesBinReadme -Destination $tmpPreservedReadme -Force
}

foreach ($dirName in @("app", "assets", "resources", "scripts", "tests", "installer")) {
    Copy-CleanTree (Join-Path $root $dirName) (Join-Path $githubDir $dirName)
}
if ($hadResourcesReadme -and $tmpPreservedReadme -and (Test-Path -LiteralPath $tmpPreservedReadme)) {
    $restoreDir = Join-Path $githubDir "resources\bin"
    if (-not (Test-Path -LiteralPath $restoreDir)) {
        New-Item -ItemType Directory -Path $restoreDir -Force | Out-Null
    }
    Copy-Item -LiteralPath $tmpPreservedReadme -Destination (Join-Path $restoreDir "README.txt") -Force
    Remove-Item -LiteralPath $tmpPreservedReadme -Force -ErrorAction SilentlyContinue
}

$rootSyncFiles = @(
    "run.py",
    "requirements.txt",
    "requirements-dev.txt",
    "build_release.ps1",
    "VKMusicPlayer.spec"
)
foreach ($rel in $rootSyncFiles) {
    $src = Join-Path $root $rel
    if (-not (Test-Path -LiteralPath $src)) {
        throw "Не найден обязательный файл для публикации: $rel"
    }
    Copy-Item -LiteralPath $src -Destination (Join-Path $githubDir $rel) -Force
    $script:copiedFiles += $rel
}

# Clean copied Python files: strip UTF-8 BOM and neutralize example token prefixes in the copy only.
$vkPrefix = "vk1" + ".a."
$pythonFiles = Get-ChildItem -LiteralPath $githubDir -Recurse -File -Force -Filter "*.py"
foreach ($py in $pythonFiles) {
    $rel = $py.FullName.Substring($githubDir.Length).TrimStart('\').Replace('\', '/')
    if ($rel -like ".git/*") { continue }
    $text = [System.IO.File]::ReadAllText($py.FullName, [System.Text.Encoding]::UTF8)
    $text = $text.TrimStart([char]0xFEFF)
    if ($rel -eq "app/ui/ui_i18n.py" -or $rel -eq "app/ui/widgets/settings_view.py") {
        $text = $text.Replace(($vkPrefix + "***...1a2b"), "***...1a2b")
        $text = $text.Replace(("(" + $vkPrefix + "..)"), "(VK access token)")
    }
    Write-TextFileNoBom $py.FullName $text
}

# ---------------------------------------------------------------- gitignore
$githubGitignore = Join-Path $githubDir ".gitignore"
if (Test-Path -LiteralPath $githubGitignore) {
    $giText = Read-TextFile $githubGitignore
    if ($giText -notmatch '(?m)^\*\.exe\s*$') {
        $giText = $giText.TrimEnd() + "`r`n`r`n# Installer assets stay local (GitHub branch file limit: 100 MB)`r`n*.exe`r`n"
        Write-TextFileNoBom $githubGitignore $giText
    }
}

# ---------------------------------------------------------------- secret/personal-path scan
Write-Step "Сканирую текстовые файлы github_release\ на секреты и личные пути"
$textExtensions = @(
    ".py", ".md", ".txt", ".qss", ".ps1", ".iss", ".spec", ".json",
    ".ini", ".toml", ".yml", ".yaml", ".example", ".gitignore"
)
$leakFindings = @()
$technicalAccessRefs = 0
$technicalRemixRefs = 0
$vkPrefix = "vk1" + ".a."
$accessName = "access" + "_token"
$remixName = "remix" + "sid"
$personalPathRx = 'C:[\\/]+Users[\\/]+Admin'
$scanFiles = Get-ChildItem -LiteralPath $githubDir -Recurse -File -Force
foreach ($file in $scanFiles) {
    $rel = $file.FullName.Substring($githubDir.Length).TrimStart('\').Replace('\', '/')
    if ($rel -like ".git/*" -or $rel -like "*.exe" -or $rel -like "releases/*" -or $rel -like "release/*" -or $rel -like "installer_output/*") { continue }
    if (($textExtensions -notcontains $file.Extension.ToLower()) -and ($file.Name -ne ".gitignore") -and ($file.Name -ne ".env.example")) {
        continue
    }
    $content = [System.IO.File]::ReadAllText($file.FullName, [System.Text.Encoding]::UTF8)
    $technicalAccessRefs += ([regex]::Matches($content, ($accessName + '='), [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)).Count
    $technicalRemixRefs += ([regex]::Matches($content, ($remixName + '='), [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)).Count
    $checks = @(
        @{ Name = "VK token prefix"; Pattern = 'vk1\.a\.' },
        @{ Name = "personal user profile path"; Pattern = $personalPathRx },
        @{ Name = "access token literal"; Pattern = ('(?i)' + $accessName + '\s*=\s*["''][A-Za-z0-9._~%-]{12,}["'']') },
        @{ Name = "remixsid literal"; Pattern = ('(?i)' + $remixName + '\s*=\s*["''][A-Za-z0-9._~%-]{12,}["'']') },
        @{ Name = "long token literal"; Pattern = '(?i)(?:token|secret)\s*=\s*["''][A-Za-z0-9._~%-]{24,}["'']' }
    )
    foreach ($chk in $checks) {
        foreach ($m in [regex]::Matches($content, $chk.Pattern)) {
            $lineNo = $content.Substring(0, $m.Index).Split("`n").Count
            $leakFindings += ("{0}:{1}: {2}" -f $rel, $lineNo, $chk.Name)
        }
    }
}
if ($leakFindings.Count -gt 0) {
    Write-Host "НАЙДЕНЫ ПОТЕНЦИАЛЬНЫЕ УТЕЧКИ:"
    $leakFindings | Select-Object -First 20 | ForEach-Object { Write-Host ("  {0}" -f $_) }
    throw "Публикация остановлена: в github_release\ найдены секреты/личные пути ($($leakFindings.Count) шт.)"
}
Write-Host ("Проверка утечек: OK (VK token prefix=0, личных путей=0, токен-литералов=0; технические упоминания полей в коде: {0}= {1}, {2}= {3})" -f $accessName, $technicalAccessRefs, $remixName, $technicalRemixRefs)

# ---------------------------------------------------------------- installer relocation
Write-Step "Удаляю старые установщики и служебные папки внутри github_release\"
$oldInstallers = Get-ChildItem -LiteralPath $githubDir -Recurse -File -Force -Filter "VKMusicDesktop-Setup-*.exe" -ErrorAction SilentlyContinue
foreach ($old in $oldInstallers) {
    Remove-Item -LiteralPath $old.FullName -Force
    Write-Host ("  удалён старый установщик: {0}" -f $old.FullName.Substring($githubDir.Length).TrimStart('\'))
}
foreach ($legacyDir in @("installer_output", "release", "releases")) {
    $p = Join-Path $githubDir $legacyDir
    if (Test-Path -LiteralPath $p) {
        Remove-Item -LiteralPath $p -Recurse -Force
        Write-Host ("  удалена устаревшая папка: {0}" -f $legacyDir)
    }
}
$githubBin = Join-Path $githubDir "bin"
if (Test-Path -LiteralPath $githubBin) {
    Get-ChildItem -LiteralPath $githubBin -File -Force | Where-Object { $_.Extension -in @(".dll", ".exe") } | ForEach-Object {
        Remove-Item -LiteralPath $_.FullName -Force
    }
}
$destInstaller = Join-Path $githubDir ("VKMusicDesktop-Setup-{0}.exe" -f $Version)
Copy-Item -LiteralPath $rootInstaller -Destination $destInstaller -Force

# ---------------------------------------------------------------- summary
$afterSnapshot = Get-DirSnapshot $githubDir
$changedFiles = @()
$allKeys = @($beforeSnapshot.Keys) + @($afterSnapshot.Keys) | Sort-Object -Unique
foreach ($key in $allKeys) {
    $inBefore = $beforeSnapshot.ContainsKey($key)
    $inAfter = $afterSnapshot.ContainsKey($key)
    if (-not $inBefore) {
        $changedFiles += ("+ {0}" -f $key)
    } elseif (-not $inAfter) {
        $changedFiles += ("- {0}" -f $key)
    } elseif ($beforeSnapshot[$key] -ne $afterSnapshot[$key]) {
        $changedFiles += ("~ {0}" -f $key)
    }
}

$finalInstaller = Get-Item -LiteralPath $destInstaller
$sizeBytes = [int64]$finalInstaller.Length
$sizeMb = [math]::Round($sizeBytes / 1MB, 2)
Write-Host ""
Write-Host "==================== ПУБЛИКАЦИЯ ГОТОВА ===================="
Write-Host ("Новая версия: {0}" -f $Version)
Write-Host ("Новый установщик: {0}" -f $finalInstaller.FullName)
Write-Host ("Точный размер: {0} байт ({1} МБ)" -f $sizeBytes, $sizeMb)
Write-Host ("Файлов синхронизировано/проверено: {0}; изменений в github_release: {1}" -f $script:copiedFiles.Count, $changedFiles.Count)
Write-Host "Обновлённые файлы в github_release\:"
foreach ($entry in $changedFiles) {
    Write-Host ("  {0}" -f $entry)
}
Write-Host "==========================================================="
