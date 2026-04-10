#define MyAppName "Eagle Engineering Toolkit"
#define MyAppVersion "1.2.0"
#define MyAppPublisher "Honeywell Inc."
#define MyAppSupportOwner "Ranjay Kumar Shandilya"
#define MyAppDepartment "HBT instrusion"
#define MyAppExeName "DataAnalysisViewer.exe"

[Setup]
AppId={{4B8FE92B-07E8-42E7-9A8A-E5B79645D18F}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppComments=Owner: {#MyAppSupportOwner} | Department: {#MyAppDepartment}
AppPublisherURL=https://www.honeywell.com
AppSupportURL=https://www.honeywell.com
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName}
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
DefaultDirName={autopf}\DataAnalysisViewer
DefaultGroupName={#MyAppName}
OutputDir=..\dist-installer
OutputBaseFilename=DataAnalysisViewer-Setup
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
PrivilegesRequired=lowest

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"; Flags: unchecked

[Files]
Source: "..\dist\DataAnalysisViewer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{#MyAppName} (LAN Server)"; Filename: "{app}\Run-Server.bat"; WorkingDir: "{app}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
