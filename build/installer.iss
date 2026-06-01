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
