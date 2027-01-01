; Lawn Mower installer (Inno Setup 6). Built by tools/installer/build.ps1, which passes:
;   /DAppVersion=1.6.0  /DStageDir=<folder with everything to install>  /DExtras=<extras.iss>
;
; Installs per user (no admin needed) into %LOCALAPPDATA%\Programs\Lawn Mower, because Lawn Mower
; keeps config.toml, its logs and the Twitch token next to itself.
; Bundled: Python, every package except the NVIDIA GPU libraries, ffmpeg, and the launchers.
; Downloaded while installing, only if needed or ticked:
;   Microsoft Edge WebView2 (the window; Windows 11 already has it),
;   NVIDIA GPU support for captions, and the caption model.

#ifndef AppVersion
  #error Pass /DAppVersion=x.y.z (build.ps1 does this)
#endif
#ifndef StageDir
  #error Pass /DStageDir=<stage folder> (build.ps1 does this)
#endif
#ifndef Extras
  #error Pass /DExtras=<extras.iss> (build.ps1 does this)
#endif
#include Extras

[Setup]
AppId={{6F3B2A4E-8C1D-4E7A-9B52-1D0C7E3F8A61}
AppName=Lawn Mower
AppVersion={#AppVersion}
AppVerName=Lawn Mower {#AppVersion}
AppPublisher=GryphonHeart LLC
AppCopyright=Copyright (c) 2026 GryphonHeart LLC. All rights reserved.
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Lawn Mower
DefaultGroupName=Lawn Mower
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
LicenseFile={#StageDir}\LICENSE
SetupIconFile={#StageDir}\assets\lawnmower.ico
UninstallDisplayIcon={app}\Lawn Mower.exe
UninstallDisplayName=Lawn Mower
OutputBaseFilename=LawnMower-Setup-{#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=no

[Tasks]
Name: "gpu"; Description: "NVIDIA GPU support for captions (downloads about {#GpuMB} MB; captions run much faster)"; Check: HasNvidiaGpu
Name: "model"; Description: "Download the caption model now (about {#ModelMB} MB). Otherwise it downloads the first time a clip is captioned."
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "startup"; Description: "Start Lawn Mower in the tray when I sign in to Windows"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; Replace the bundled runtime wholesale on updates, so no stale packages are left behind.
; The GPU libraries (gpu\) and the caption model (models\) are kept and reused.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\ffmpeg"
Type: filesandordirs; Name: "{app}\installer"
Type: filesandordirs; Name: "{app}\__pycache__"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Lawn Mower"; Filename: "{app}\Lawn Mower.exe"
Name: "{autodesktop}\Lawn Mower"; Filename: "{app}\Lawn Mower.exe"; Tasks: desktopicon
Name: "{userstartup}\Lawn Mower"; Filename: "{app}\Auto Clipper.exe"; Comment: "Starts Lawn Mower in the tray"; Tasks: startup

[Run]
Filename: "{app}\Lawn Mower.exe"; Description: "Start Lawn Mower"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
; Your settings (config.toml), Twitch sign-in, logs and history stay, in case you reinstall.
; Your clips are in your OBS recordings folder and are never touched.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\gpu"
Type: filesandordirs; Name: "{app}\models"
Type: filesandordirs; Name: "{app}\installer"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: files; Name: "{app}\install-extras.log"
Type: dirifempty; Name: "{app}"

[Code]
const
  WebView2Id = '{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  WebView2Url = 'https://go.microsoft.com/fwlink/p/?LinkId=2124703';

var
  DownloadPage: TDownloadWizardPage;
  NeedWebView, NeedGpu, NeedModel: Boolean;

function HasNvidiaGpu: Boolean;
begin
  // The NVIDIA driver installs the CUDA driver library; without it the GPU libraries are useless.
  Result := FileExists(ExpandConstant('{sys}\nvcuda.dll'));
end;

function WebView2VersionIn(Root: Integer; Key: String): Boolean;
var
  V: String;
begin
  Result := RegQueryStringValue(Root, Key, 'pv', V) and (V <> '') and (V <> '0.0.0.0');
end;

function WebView2Installed: Boolean;
begin
  Result := WebView2VersionIn(HKLM32, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\' + WebView2Id);
  if not Result then
    Result := WebView2VersionIn(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\' + WebView2Id);
end;

function AlreadyInstalled(Marker, Key: String): Boolean;
var
  S: AnsiString;
begin
  Result := LoadStringFromFile(ExpandConstant(Marker), S) and (Trim(String(S)) = Key);
end;

function OnDownloadProgress(const Url, FileName: String; const Progress, ProgressMax: Int64): Boolean;
begin
  Result := True;
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(SetupMessage(msgWizardPreparing), 'Downloading what Lawn Mower needs...', @OnDownloadProgress);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID <> wpReady then Exit;

  NeedWebView := not WebView2Installed;
  NeedGpu := WizardIsTaskSelected('gpu') and not AlreadyInstalled('{app}\gpu\installed.txt', '{#GpuKey}');
  NeedModel := WizardIsTaskSelected('model') and not AlreadyInstalled('{app}\models\{#ModelName}\installed.txt', '{#ModelKey}');
  if not (NeedWebView or NeedGpu or NeedModel) then Exit;

  DownloadPage.Clear;
  if NeedWebView then DownloadPage.Add(WebView2Url, 'MicrosoftEdgeWebview2Setup.exe', '');
  if NeedGpu then AddGpuDownloads(DownloadPage);
  if NeedModel then AddModelDownloads(DownloadPage);
  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
    except
      if DownloadPage.AbortedByUser then
        Result := False
      else begin
        Result := MsgBox('A download failed:' + #13#10 + GetExceptionMessage + #13#10#13#10 +
          'Install Lawn Mower without the downloads? You can run this installer again later to add them.' +
          ' (Without WebView2 the Lawn Mower window can''t open; captions still work without the GPU support and the model downloads on first use.)',
          mbConfirmation, MB_YESNO) = IDYES;
        NeedWebView := False;
        NeedGpu := False;
        NeedModel := False;
      end;
    end;
  finally
    DownloadPage.Hide;
  end;
end;

// Lawn Mower runs windowless (pythonw), so close any copy running from the install folder first.
procedure StopRunningApp;
var
  R: Integer;
begin
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -ExecutionPolicy Bypass -Command "Get-Process python,pythonw -ErrorAction SilentlyContinue | ' +
    'Where-Object { $_.Path -like ''' + ExpandConstant('{app}') + '\*'' } | Stop-Process -Force"',
    '', SW_HIDE, ewWaitUntilTerminated, R);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopRunningApp;
  Result := '';
end;

procedure RunExtras(Status, Args: String);
var
  R: Integer;
begin
  WizardForm.StatusLabel.Caption := Status;
  if not Exec(ExpandConstant('{app}\python\python.exe'), AddQuotes(ExpandConstant('{app}\installer\setup_extras.py')) + ' ' + Args,
              ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, R) or (R <> 0) then
    MsgBox(Status + ' failed. Details are in install-extras.log in the Lawn Mower folder. Lawn Mower will still run.', mbError, MB_OK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  R: Integer;
begin
  if CurStep <> ssPostInstall then Exit;
  if NeedWebView then begin
    WizardForm.StatusLabel.Caption := 'Installing Microsoft Edge WebView2...';
    if not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, R) or (R <> 0) then
      MsgBox('Installing Microsoft Edge WebView2 failed (code ' + IntToStr(R) + '). Lawn Mower''s window needs it: get it from https://developer.microsoft.com/microsoft-edge/webview2/', mbError, MB_OK);
  end;
  if NeedGpu then
    RunExtras('Unpacking NVIDIA GPU support', 'gpu ' + AddQuotes(ExpandConstant('{app}\gpu')) + ' ' + AddQuotes('{#GpuKey}') + ' ' + GpuWheelArgs);
  if NeedModel then
    RunExtras('Adding the caption model', 'model ' + AddQuotes(ExpandConstant('{app}\models\{#ModelName}')) + ' ' + AddQuotes('{#ModelKey}') + ' ' + ModelFileArgs);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then StopRunningApp;
end;
