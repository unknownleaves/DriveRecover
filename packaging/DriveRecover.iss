; Inno Setup script - builds dist\DriveRecover-Setup.exe (per-user install, no admin needed to install)
#define AppVer GetEnv("DR_VERSION")
#if AppVer == ""
  #define AppVer "0.0.0"
#endif

[Setup]
AppId={{8D2F4C1A-6B1E-4B8E-9C55-2E7A0D3F1B90}
AppName=DriveRecover
AppVersion={#AppVer}
AppVerName=DriveRecover {#AppVer}
AppPublisher=DriveRecover
AppPublisherURL=https://github.com/unknownleaves/driverecover
DefaultDirName={localappdata}\Programs\DriveRecover
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=DriveRecover-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\app\DriveRecover.exe
UninstallDisplayName=DriveRecover
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"

[InstallDelete]
; replace the previous build completely; remove files from the old PowerShell installer
Type: filesandordirs; Name: "{app}\app"
Type: files; Name: "{app}\DriveRecover.exe"
Type: files; Name: "{app}\uninstall.ps1"

[Files]
Source: "..\dist\DriveRecover\*"; DestDir: "{app}\app"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "..\assets\icon.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\DriveRecover"; Filename: "{app}\app\DriveRecover.exe"; WorkingDir: "{app}\app"; IconFilename: "{app}\icon.ico"; Comment: "Recover deleted files and securely wipe drives"
Name: "{userdesktop}\DriveRecover"; Filename: "{app}\app\DriveRecover.exe"; WorkingDir: "{app}\app"; IconFilename: "{app}\icon.ico"; Tasks: desktopicon

[Run]
; shellexec lets Windows show the administrator prompt the app needs
Filename: "{app}\app\DriveRecover.exe"; WorkingDir: "{app}\app"; Description: "Open DriveRecover"; Flags: nowait postinstall skipifsilent shellexec
; after an in-app update (/UPDATE=1), reopen DriveRecover automatically
Filename: "{app}\app\DriveRecover.exe"; WorkingDir: "{app}\app"; Flags: nowait shellexec; Check: IsUpdate

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
Type: filesandordirs; Name: "{localappdata}\DriveRecover"

[Code]
function InitializeSetup(): Boolean;
var
  i, rc: Integer;
begin
  { Never replace files while DriveRecover is still running (an in-app update starts this
    installer just before the app closes). Wait up to 30 s, then end it. }
  i := 0;
  while CheckForMutexes('Local\DriveRecover.App') and (i < 60) do
  begin
    Sleep(500);
    i := i + 1;
  end;
  if CheckForMutexes('Local\DriveRecover.App') then
    Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /T /IM DriveRecover.exe', '', SW_HIDE, ewWaitUntilTerminated, rc);
  { anything else still running from the app folder (e.g. a video encoder left behind) }
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -Command "Get-Process | Where-Object { $_.Path -like ''' +
    ExpandConstant('{localappdata}') + '\Programs\DriveRecover\*'' } | Stop-Process -Force"',
    '', SW_HIDE, ewWaitUntilTerminated, rc);
  Sleep(1000);
  Result := True;
end;

function IsUpdate: Boolean;
begin
  Result := ExpandConstant('{param:UPDATE|0}') = '1';
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    { entry left by the old PowerShell installer }
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Uninstall\DriveRecover');
end;
