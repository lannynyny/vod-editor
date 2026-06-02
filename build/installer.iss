; Inno Setup script for VOD Editor
; Wraps the PyInstaller onedir output (dist\VOD Editor\) into a Windows installer.
;
; Build steps (on Windows):
;   1. powershell -ExecutionPolicy Bypass -File build\fetch_ffmpeg.ps1
;   2. pyinstaller build\vod_editor.spec
;   3. "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" build\installer.iss
; Output: build\Output\VODEditor-Setup.exe

#define AppName "VOD Editor"
#define AppVersion "1.0.0"
#define AppPublisher "VOD Editor"
#define AppExeName "VOD Editor.exe"

[Setup]
; AppId is a stable GUID — never change it between versions. Inno Setup uses it to
; locate and silently uninstall the previous installation before writing new files.
AppId={{8E6F2C1A-2B3D-4E5F-9A7B-VODEDITOR0001}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=Output
OutputBaseFilename=VODEditor-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Automatically uninstall any previously-installed version (same AppId) before
; installing, so users never end up with two copies or stale files.
CloseApplications=yes
CloseApplicationsFilter=*.exe
RestartApplications=no
; No admin rights needed if installed per-user; use lowest and let DefaultDirName decide.
PrivilegesRequiredOverridesAllowed=dialog
LicenseFile=..\dist\{#AppName}\_internal\ffmpeg\ffmpeg-LICENSE.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked

[Files]
; The entire PyInstaller onedir output (exe + _internal with Python, Flask, ffmpeg).
Source: "..\dist\{#AppName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

[Code]
{ Silently uninstall any previous version before installing new files.
  Inno Setup's built-in upgrade path handles same-dir overwrites fine, but running
  the old uninstaller first removes files that no longer ship (e.g. renamed DLLs)
  and ensures a clean slate on every update. }
function GetUninstallString(): String;
var
  sUnInstPath: String;
  sUnInstallString: String;
begin
  sUnInstPath := ExpandConstant('Software\Microsoft\Windows\CurrentVersion\Uninstall\{#emit SetupSetting("AppId")}_is1');
  sUnInstallString := '';
  if not RegQueryStringValue(HKLM, sUnInstPath, 'UninstallString', sUnInstallString) then
    RegQueryStringValue(HKCU, sUnInstPath, 'UninstallString', sUnInstallString);
  Result := sUnInstallString;
end;

function IsUpgrade(): Boolean;
begin
  Result := (GetUninstallString() <> '');
end;

function UnInstallOldVersion(): Integer;
var
  sUnInstallString: String;
  iResultCode: Integer;
begin
  Result := 0;
  sUnInstallString := GetUninstallString();
  if sUnInstallString <> '' then begin
    sUnInstallString := RemoveQuotes(sUnInstallString);
    if Exec(sUnInstallString, '/SILENT /NORESTART /SUPPRESSMSGBOXES', '', SW_HIDE,
            ewWaitUntilTerminated, iResultCode) then
      Result := iResultCode
    else
      Result := 1;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssInstall) then begin
    if IsUpgrade() then
      UnInstallOldVersion();
  end;
end;
