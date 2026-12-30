; Inno Setup 6 script for Sквиртл (VKMusicDesktop)
; Build with: ISCC.exe /DMyAppVersion="0.0.1 Beta" installer\setup.iss
; (build_release.ps1 passes the version from app\version.py automatically.)

#ifndef MyAppVersion
  #define MyAppVersion "0.0.1 Beta"
#endif

#define MyAppName "Sквиртл"
#define MyAppExeName "VKMusicDesktop.exe"
#define MyAppPublisher "VKMusicDesktop"
#define MyAppId "{{8E3B2C1A-7D4F-4A6B-9C2D-5E8F1A3B6C9D}"
#define MyAppDataFolder "VKMusicDesktop"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
; No administrator rights required: {autopf} resolves to {localappdata}\Programs for lowest privileges.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={autopf}\VKMusicDesktop
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
OutputDir=..\releases
OutputBaseFilename=VKMusicDesktop-Setup-{#MyAppVersion}
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\assets\app_icon.ico
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
SetupLogging=yes
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll
RestartApplications=no
; Must match APP_MUTEX_NAME in app/main.py (CreateMutexW).
AppMutex=VKMusicDesktop_SingleInstance_Mutex

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\releases\win-unpacked\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\assets\app_icon.ico"; DestDir: "{app}\assets"; Flags: ignoreversion
Source: "..\assets\app_icon.png"; DestDir: "{app}\assets"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\app_icon.ico"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"; IconFilename: "{app}\assets\app_icon.ico"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\assets\app_icon.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
Type: filesandordirs; Name: "{localappdata}\VKMusicDesktop"
Type: filesandordirs; Name: "{userappdata}\VKMusicDesktop"
Type: filesandordirs; Name: "{tmp}\vkmusic_*"
Type: filesandordirs; Name: "{tmp}\vk_auth_*"
Type: filesandordirs; Name: "{tmp}\vkm_vk_profile_*"
Type: filesandordirs; Name: "{tmp}\vkm_cookie_*"

[Registry]
; Autostart is managed by the app (Settings toggle). Do not create it at install
; time; only make sure the value is removed during uninstallation.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "VKMusicDesktop"; Flags: uninsdeletevalue

[Code]
var
  UninstallCleanupDone: Boolean;

function PsQuote(const Value: String): String;
var
  S: String;
begin
  S := Value;
  StringChangeEx(S, '''', '''''', True);
  Result := '''' + S + '''';
end;

function BoolResult(const Value: Boolean): Boolean;
begin
  Result := Value;
end;

procedure KillAppProcesses();
var
  ResultCode: Integer;
  AppDir, PsExe, PsCmd: String;
begin
  // Soft close first, then force-kill the app tree (including child ffmpeg.exe).
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/IM VKMusicDesktop.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM VKMusicDesktop.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  // Clean up a legacy executable name if upgrading from an older build.
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM VKMusicPlayer.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(400);

  // Force-stop ffmpeg.exe only when it was launched from our {app} directory.
  AppDir := ExpandConstant('{app}');
  PsExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  if not FileExists(PsExe) then
    PsExe := 'powershell.exe';
  PsCmd := '$app = ' + PsQuote(AppDir + '\') + '; ' +
    'Get-CimInstance Win32_Process -Filter ' + PsQuote('Name=''ffmpeg.exe''') + ' -ErrorAction SilentlyContinue | ' +
    'ForEach-Object { $p = $_.ExecutablePath; ' +
    'if ($p -and $p.StartsWith($app, [System.StringComparison]::OrdinalIgnoreCase)) { ' +
    'Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue } }';
  Exec(
    PsExe,
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "' + PsCmd + '"',
    '',
    SW_HIDE,
    ewWaitUntilTerminated,
    ResultCode
  );
  Sleep(400);
end;

procedure RunUserDataCleanup();
var
  ExePath: String;
  ResultCode: Integer;
begin
  ExePath := ExpandConstant('{app}\VKMusicDesktop.exe');
  if FileExists(ExePath) then
    Exec(ExePath, '--cleanup-userdata', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure DeleteTempMaskInDir(const BaseDir, Mask: String);
var
  Path: String;
  FindRec: TFindRec;
begin
  if not DirExists(BaseDir) then
    Exit;
  if FindFirst(BaseDir + '\' + Mask, FindRec) then
  begin
    repeat
      Path := BaseDir + '\' + FindRec.Name;
      if DirExists(Path) then
        DelTree(Path, True, True, True)
      else
        DeleteFile(Path);
    until not FindNext(FindRec);
    FindClose(FindRec);
  end;
end;

procedure DeleteTempMask(const Mask: String);
var
  TempDir: String;
begin
  TempDir := GetEnv('TEMP');
  if TempDir <> '' then
    DeleteTempMaskInDir(TempDir, Mask);
  TempDir := GetEnv('TMP');
  if TempDir <> '' then
    DeleteTempMaskInDir(TempDir, Mask);
  DeleteTempMaskInDir(ExpandConstant('{localappdata}\Temp'), Mask);
  DeleteTempMaskInDir(ExpandConstant('{tmp}'), Mask);
end;

procedure CleanupTempProfiles();
var
  PsExe, PsCmd: String;
  ResultCode: Integer;
begin
  PsExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  if not FileExists(PsExe) then
    PsExe := 'powershell.exe';
  PsCmd := '$roots = @($env:TEMP, $env:TMP, ' + PsQuote(ExpandConstant('{localappdata}\Temp')) + ') ' +
    '| Where-Object { $_ } | Select-Object -Unique; ' +
    'foreach ($r in $roots) { if (Test-Path -LiteralPath $r) { ' +
    'Get-ChildItem -LiteralPath $r -Force -ErrorAction SilentlyContinue | ' +
    'Where-Object { $_.Name -like ''vkmusic_*'' -or $_.Name -like ''vk_auth_*'' -or ' +
    '$_.Name -like ''vkm_vk_profile_*'' -or $_.Name -like ''vkm_cookie_*'' } | ' +
    'Remove-Item -Recurse -Force -ErrorAction SilentlyContinue } }';
  Exec(
    PsExe,
    '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "' + PsCmd + '"',
    '',
    SW_HIDE,
    ewWaitUntilTerminated,
    ResultCode
  );
end;

procedure CleanupShortcutsAndAutostart();
var
  GroupDir: String;
  FindRec: TFindRec;
  Ignored: Boolean;
begin
  // Remove possible autostart values (no-op if app never created them).
  Ignored := BoolResult(RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'VKMusicDesktop'));
  Ignored := BoolResult(RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', 'VKMusicPlayer'));
  Ignored := BoolResult(RegDeleteValue(HKEY_CURRENT_USER, 'Software\Microsoft\Windows\CurrentVersion\Run', '{#MyAppName}'));

  // Remove desktop shortcut explicitly (Start Menu icons are also removed by Inno).
  DeleteFile(ExpandConstant('{autodesktop}\{#MyAppName}.lnk'));

  GroupDir := ExpandConstant('{group}');
  if FindFirst(GroupDir + '\*.lnk', FindRec) then
  begin
    repeat
      DeleteFile(GroupDir + '\' + FindRec.Name);
    until not FindNext(FindRec);
    FindClose(FindRec);
  end;
  RemoveDir(GroupDir);
end;

procedure FinalCleanup();
begin
  // Exec/Shell is not reliable during usPostUninstall; only pure Pascal cleanup here.
  DelTree(ExpandConstant('{app}'), True, True, True);
  DelTree(ExpandConstant('{localappdata}\VKMusicDesktop'), True, True, True);
  DelTree(ExpandConstant('{userappdata}\VKMusicDesktop'), True, True, True);
  DeleteTempMask('vkmusic_*');
  DeleteTempMask('vk_auth_*');
  DeleteTempMask('vkm_vk_profile_*');
  DeleteTempMask('vkm_cookie_*');
  CleanupShortcutsAndAutostart();
end;

function InitializeUninstall(): Boolean;
begin
  UninstallCleanupDone := False;
  KillAppProcesses();
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    if not UninstallCleanupDone then
    begin
      KillAppProcesses();
      RunUserDataCleanup();
      CleanupTempProfiles();
      UninstallCleanupDone := True;
    end;
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    FinalCleanup();
  end;
end;
