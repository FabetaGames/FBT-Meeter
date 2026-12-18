; Inno Setup 6: iscc /DMyAppVersion=1.2.2 installer\fbtmeeter.iss
#ifndef MyAppVersion
  #define MyAppVersion "1.2.2"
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
Name: "vbcable"; Description: "Baixar e instalar o VB-CABLE (cabo de audio virtual da VB-Audio, gratuito) - pede permissao de administrador"; GroupDescription: "Componentes opcionais:"; Check: not VBCableInstalled

[Files]
Source: "..\dist\FBTMeeter\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\FBT Meeter"; Filename: "{app}\FBTMeeter.exe"
Name: "{autodesktop}\FBT Meeter"; Filename: "{app}\FBTMeeter.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\FBTMeeter.exe"; Description: "Abrir o FBT Meeter"; Flags: nowait postinstall skipifsilent

[Code]
const
  VBCABLE_URL = 'https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack43.zip';

var
  DownloadPage: TDownloadWizardPage;
  VBCableZipOk: Boolean;

{ Ja existe um VB-CABLE? Procura o driver em System32\drivers (so para nao oferecer de novo). }
function VBCableInstalled: Boolean;
begin
  Result := FileExists(ExpandConstant('{sys}\drivers\vbaudio_cable64_win10.sys'))
         or FileExists(ExpandConstant('{sys}\drivers\vbaudio_cable64_win7.sys'));
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(SetupMessage(msgWizardPreparing), SetupMessage(msgPreparingDesc), nil);
end;

{ Baixa o pacote do site oficial da VB-Audio (o driver nao e redistribuido aqui). Se falhar, o FBT Meeter instala igual. }
function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = wpReady then
  begin
    VBCableZipOk := False;
    if WizardIsTaskSelected('vbcable') then
    begin
      DownloadPage.Clear;
      DownloadPage.Add(VBCABLE_URL, 'VBCABLE_Driver_Pack43.zip', '');
      DownloadPage.Show;
      try
        try
          DownloadPage.Download;
          VBCableZipOk := True;
        except
          if not DownloadPage.AbortedByUser then
            SuppressibleMsgBox('Nao consegui baixar o VB-CABLE (' + GetExceptionMessage + '). O FBT Meeter sera instalado normalmente; instale o cabo depois em vb-audio.com/Cable.', mbInformation, MB_OK, IDOK);
        end;
      finally
        DownloadPage.Hide;
      end;
    end;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Zip, Dir, Exe, Args: String;
  Code: Integer;
begin
  if (CurStep = ssPostInstall) and VBCableZipOk then
  begin
    Zip := ExpandConstant('{tmp}\VBCABLE_Driver_Pack43.zip');
    Dir := ExpandConstant('{tmp}\vbcable');
    Exe := Dir + '\VBCABLE_Setup_x64.exe';
    WizardForm.StatusLabel.Caption := 'Instalando o VB-CABLE...';
    Args := '-NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath ''' + Zip + ''' -DestinationPath ''' + Dir + ''' -Force"';
    Exec('powershell.exe', Args, '', SW_HIDE, ewWaitUntilTerminated, Code);
    if FileExists(Exe) then
    begin
      { o driver exige administrador e este instalador roda sem: pede a elevacao so para este passo }
      if not ShellExec('runas', Exe, '-i -h', Dir, SW_SHOWNORMAL, ewWaitUntilTerminated, Code) then
        SuppressibleMsgBox('O VB-CABLE nao foi instalado (permissao negada ou cancelada). Instale depois em vb-audio.com/Cable.', mbInformation, MB_OK, IDOK);
    end
    else
      SuppressibleMsgBox('Nao consegui abrir o pacote do VB-CABLE. Instale depois em vb-audio.com/Cable.', mbInformation, MB_OK, IDOK);
  end;
end;
