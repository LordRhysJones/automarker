; Single-file installer.  Built by packaging\build.ps1, which passes AppVersion.
#ifndef AppVersion
  #error Run packaging\build.ps1
#endif
#define Name "AutoMarker"
#define OldName "RadioBOSS AutoMarker"     ; name of version 1.0

[Setup]
AppId={{6B0E6B5C-3D0B-4F5E-9C55-7A1E6C2F4D18}
AppName={#Name}
AppVersion={#AppVersion}
AppVerName={#Name} {#AppVersion}
AppPublisher={#Name}
VersionInfoVersion={#AppVersion}
; For the current user: no administrator rights, and playout programs keep settings per user as well
PrivilegesRequired=lowest
DefaultDirName={autopf}\{#Name}
DisableProgramGroupPage=yes
DisableDirPage=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
AppMutex=AutoMarkerRunning,RadioBOSSAutoMarkerRunning
SetupMutex=AutoMarkerSetup
CloseApplications=no
WizardStyle=modern dynamic
SetupIconFile=automarker.ico
UninstallDisplayIcon={app}\{#Name}.exe
OutputDir=..\dist
OutputBaseFilename=AutoMarker-Setup-{#AppVersion}
SolidCompression=yes
Compression=lzma2/max
LZMAUseSeparateProcess=yes
LZMANumBlockThreads=6

[Tasks]
Name: desktopicon; Description: "{cm:CreateDesktopIcon}"

[InstallDelete]
; an update must not leave program parts of the previous version behind
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\{#OldName}.exe"
Type: files; Name: "{autoprograms}\{#OldName}.lnk"
Type: files; Name: "{autodesktop}\{#OldName}.lnk"

[Files]
Source: "..\dist\{#Name}\*"; DestDir: "{app}"; Excludes: "\data,\data-folder.txt"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#Name}"; Filename: "{app}\{#Name}.exe"
Name: "{autodesktop}\{#Name}"; Filename: "{app}\{#Name}.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\{#Name}.exe"; Description: "{cm:LaunchProgram,{#Name}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: files; Name: "{app}\data-folder.txt"

[Code]
var
  DataPage: TInputDirWizardPage;

function DefaultData: String;
begin
  Result := ExpandConstant('{localappdata}\{#OldName}');
  if not FileExists(Result + '\automarker.db') then
    Result := ExpandConstant('{localappdata}\{#Name}');
end;

procedure InitializeWizard;
begin
  DataPage := CreateInputDirPage(wpSelectDir, 'Settings and history',
    'Where should AutoMarker keep its settings, change log and backups?',
    'Updating or uninstalling AutoMarker does not touch this folder.' + #13#10#13#10 +
    'If you have used AutoMarker before, choose the data folder you already have. Otherwise it would treat the ' +
    'markers it has written as markers you set by hand, and would not change them.', False, '');
  DataPage.Add('');
  DataPage.Values[0] := ExpandConstant('{param:DATADIR|}');
  if DataPage.Values[0] = '' then
    DataPage.Values[0] := GetPreviousData('DataDir', DefaultData);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Data, App: String;
begin
  Result := True;
  if CurPageID = DataPage.ID then begin
    Data := AddBackslash(Lowercase(DataPage.Values[0]));
    App := AddBackslash(Lowercase(WizardDirValue));
    if Pos(App, Data) = 1 then begin
      SuppressibleMsgBox('Please choose a folder outside the program folder.', mbError, MB_OK, IDOK);
      Result := False;
    end;
  end;
end;

procedure RegisterPreviousData(PreviousDataKey: Integer);
begin
  SetPreviousData(PreviousDataKey, 'DataDir', DataPage.Values[0]);
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo, MemoComponentsInfo,
  MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := MemoDirInfo + NewLine + NewLine + 'Settings and history:' + NewLine + Space + DataPage.Values[0];
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Lines: TArrayOfString;
begin
  if CurStep = ssPostInstall then begin
    SetArrayLength(Lines, 1);
    Lines[0] := DataPage.Values[0];
    if not SaveStringsToUTF8File(ExpandConstant('{app}\data-folder.txt'), Lines, False) then
      RaiseException('The data folder setting could not be saved.');
  end;
end;
