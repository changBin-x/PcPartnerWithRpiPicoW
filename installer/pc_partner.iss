; 电脑桌面伴侣 Inno Setup 6 安装脚本（简体中文）。
;
; 前置条件：
;   1. 先运行 companion\build_installer.ps1 生成 dist\PcPartnerDesk 目录；
;   2. 安装 Inno Setup 6，并安装简体中文语言文件
;      Languages\ChineseSimplified.isl（官方语言包之外的社区翻译）；
;   3. 运行 ISCC.exe installer\pc_partner.iss，或直接运行 build_installer.ps1。
;
; 安装策略：
;   * 当前用户安装（PrivilegesRequired=lowest），目录位于
;     %LOCALAPPDATA%\Programs\PcPartnerDesk，无需管理员权限；
;   * 主界面依赖 Microsoft Edge WebView2 运行时，缺失时引导用户前往微软
;     官方页面下载，安装完成后重新运行本安装程序；
;   * 安装包未使用商业代码签名证书，欢迎页明确提示 SmartScreen 可能出现
;     “未知发布者”，请用户核对来源后选择“仍要运行”。

#define AppName "电脑桌面伴侣"
#define AppVersion "1.0.0"
#define AppExeName "PcPartnerDesk.exe"

[Setup]
AppId={{3C1D2B7A-9E4F-4A68-B5C2-7D8E1F0A6B93}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=pc_partner
DefaultDirName={localappdata}\Programs\PcPartnerDesk
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
MinVersion=10.0.19041
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 与应用的单实例互斥量同名；安装/卸载时若程序仍在运行会提示先关闭。
AppMutex=Local\PcPartnerDesk.SingleInstance
OutputDir=..\dist\installer
OutputBaseFilename=PcPartnerDesk-{#AppVersion}-setup
SetupIconFile=..\companion\data\app.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Messages]
WelcomeLabel2=即将在你的电脑上安装 [name/ver]。%n%n本安装包未使用商业代码签名证书，首次运行时 Windows SmartScreen 可能提示“未知发布者”，请核对安装包来源后选择“仍要运行”。%n%n建议先关闭正在运行的“电脑桌面伴侣”，安装完成后再重新启动。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务:"
Name: "autostart"; Description: "开机时自动启动电脑桌面伴侣"; GroupDescription: "附加任务:"

[Files]
Source: "..\dist\PcPartnerDesk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "PcPartnerDesk"; ValueData: """{app}\{#AppExeName}"""; Flags: uninsdeletevalue; Tasks: autostart

[UninstallDelete]
; 设置、IPC 状态与日志均位于 %APPDATA%\PcPartner；卸载时一并清理。
Type: filesandordirs; Name: "{userappdata}\PcPartner"

[Run]
Filename: "{app}\{#AppExeName}"; Description: "启动电脑桌面伴侣"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[Code]
const
  { WebView2 Evergreen Runtime 的 EdgeUpdate 客户端键（不含根键与视图前缀）。 }
  WebView2ClientKey = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}';
  { 微软官方 WebView2 下载与说明页面。 }
  WebView2DownloadUrl = 'https://developer.microsoft.com/microsoft-edge/webview2/';

{ 检查 WebView2 运行时是否已安装。
  EdgeUpdate 客户端键通常位于 32 位注册表视图的 WOW6432Node 下；每机器
  安装写 HKLM，每用户安装写 HKCU。同时检查 32/64 位视图可覆盖两种安装
  方式，只有 pv 值非空才视为已安装（空值代表残留的占位键）。 }
function HasWebView2Runtime(): Boolean;
var
  Version: String;
begin
  Result := False;

  if RegQueryStringValue(HKLM32, 'SOFTWARE\' + WebView2ClientKey, 'pv', Version) and (Version <> '') then
  begin
    Result := True;
    Exit;
  end;

  if IsWin64 and RegQueryStringValue(HKLM64, 'SOFTWARE\WOW6432Node\' + WebView2ClientKey, 'pv', Version) and (Version <> '') then
  begin
    Result := True;
    Exit;
  end;

  if RegQueryStringValue(HKCU32, 'Software\' + WebView2ClientKey, 'pv', Version) and (Version <> '') then
  begin
    Result := True;
    Exit;
  end;

  if IsWin64 and RegQueryStringValue(HKCU64, 'Software\' + WebView2ClientKey, 'pv', Version) and (Version <> '') then
  begin
    Result := True;
  end;
end;

{ 安装开始前检查 WebView2；缺失时打开微软官方下载页并中止安装，
  避免装出一个主界面无法启动的程序。安装运行时后重新运行本安装程序即可。 }
function InitializeSetup(): Boolean;
var
  ErrorCode: Integer;
begin
  Result := True;
  if HasWebView2Runtime() then
    Exit;

  if MsgBox(
       '未检测到 Microsoft Edge WebView2 运行时。' + #13#10 + #13#10 +
       '电脑桌面伴侣的主界面依赖该运行时。请先安装 WebView2，然后重新运行本安装程序。' + #13#10 + #13#10 +
       '是否现在打开微软官方 WebView2 下载页面？',
       mbConfirmation, MB_YESNO) = IDYES then
  begin
    ShellExec('open', WebView2DownloadUrl, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
  end;

  Result := False;
end;

{ 卸载收尾时无条件删除 HKCU Run 自启动键，覆盖后来在托盘中开启的自启动。 }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
  begin
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'PcPartnerDesk');
  end;
end;
