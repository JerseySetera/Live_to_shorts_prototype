; Inno Setup script: wraps dist\LiveClipStudio into one Setup.exe.
; Built by packaging\build.ps1 (which passes the version).

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6F4B7C2E-8A51-4D2B-9C3E-5B1A2D7F9E40}
AppName=Live Clip Studio
AppVersion={#AppVersion}
AppPublisher=Live Clip Studio (beta)
DefaultDirName={localappdata}\Programs\Live Clip Studio
DefaultGroupName=Live Clip Studio
; Installs for the current user only: no admin password needed.
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=LiveClipStudio-Setup-{#AppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\LiveClipStudio.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\LiveClipStudio\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Live Clip Studio"; Filename: "{app}\LiveClipStudio.exe"
Name: "{group}\Uninstall Live Clip Studio"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Live Clip Studio"; Filename: "{app}\LiveClipStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\LiveClipStudio.exe"; Description: "Open Live Clip Studio now"; Flags: nowait postinstall skipifsilent

[Messages]
FinishedLabel=Live Clip Studio is installed. It opens in your web browser; keep its small black window open while you use it.

; Projects live in %LOCALAPPDATA%\LiveClipStudio and are kept on uninstall,
; so reinstalling or updating never loses a tester's work.
