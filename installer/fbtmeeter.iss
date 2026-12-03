; Inno Setup 6: iscc /DMyAppVersion=1.0.41 installer\fbtmeeter.iss
#ifndef MyAppVersion
  #define MyAppVersion "1.0.41"
#endif

[Setup]
AppId={{7C1B7C5E-3F2A-4B8E-9E55-FB7E0A1D2C41}
AppName=FBT Meeter
AppVersion={#MyAppVersion}
AppPublisher=FBT
DefaultDirName={autopf}\FBT Meeter
DefaultGroupName=FBT Meeter
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist_installer
OutputBaseFilename=FBTMeeter-Setup-{#MyAppVersion}
SetupIconFile=..\assets\fbtmeeter.ico
UninstallDisplayIcon={app}\FBTMeeter.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "Criar atalho na area de trabalho"; Flags: unchecked

[Files]
Source: "..\dist\FBTMeeter\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\FBT Meeter"; Filename: "{app}\FBTMeeter.exe"
Name: "{autodesktop}\FBT Meeter"; Filename: "{app}\FBTMeeter.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FBTMeeter.exe"; Description: "Abrir o FBT Meeter"; Flags: nowait postinstall skipifsilent
