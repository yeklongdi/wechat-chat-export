; 微信聊天导出工具 · 当前用户安装包（Inno Setup 6）
; 构建：packaging\build_windows.ps1 调用 ISCC.exe，并传入 /DMyAppVersion 等宏。
; 默认安装到 %LOCALAPPDATA%\Programs\WeChatChatExport，无需管理员权限。
; 卸载默认保留 %LOCALAPPDATA%\wechat-chat-export 下的资料库、配置、模型与工具。

#ifndef MyAppVersion
  #define MyAppVersion "5.3.0"
#endif
#ifndef MyAppVersionTuple
  #define MyAppVersionTuple "5.3.0.0"
#endif
#ifndef DistDir
  #define DistDir "..\..\_v5_work\v52\dist\WeChatChatExport"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\_v5_work\v52\release"
#endif

#define MyAppName "微信聊天导出工具"
#define MyAppPublisher "叶智帝文化有限公司"
#define MyAppExeName "WeChatChatExport.exe"
#define MyAppId "{{B7E2C6A4-5D3F-4A8E-9C1B-2F6D8E0A7C34}"

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
VersionInfoVersion={#MyAppVersionTuple}
VersionInfoProductVersion={#MyAppVersionTuple}
VersionInfoDescription={#MyAppName} 安装程序
DefaultDirName={localappdata}\Programs\WeChatChatExport
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableReadyPage=no
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=WeChatChatExport-Setup-{#MyAppVersion}-x64
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
SetupLogging=yes
UninstallDisplayName={#MyAppName} {#MyAppVersion}
UninstallDisplayIcon={app}\{#MyAppExeName}
LicenseFile=..\LICENSE
InfoBeforeFile=install_notice.txt
AppComments=本地资料库、媒体归档、只读阅读器与可选本地 AI；测试构建，未做正式代码签名。
AppCopyright=Copyright (c) 2026 叶智帝文化有限公司
MinVersion=10.0
; 测试包未签名：不启用自动更新，也不声称已签名。
SignedUninstaller=no

[Languages]
Name: "chinesesimplified"; MessagesFile: "languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: unchecked
Name: "quicklaunchicon"; Description: "创建快速启动栏快捷方式"; GroupDescription: "附加任务："; Flags: unchecked; OnlyBelowVersion: 6.3

[Files]
Source: "{#DistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\使用说明"; Filename: "{app}\README_使用说明.txt"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
Name: "{userappdata}\Microsoft\Internet Explorer\Quick Launch\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: quicklaunchicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 仅清理安装目录内的缓存；用户资料在 %LOCALAPPDATA%\wechat-chat-export，默认保留。
Type: filesandordirs; Name: "{app}\__pycache__"
Type: files; Name: "{app}\*.log"
