; Inno Setup script for the Gstore Windows installer.
;
; Compiled by the release workflow with:
;
;     iscc /DMyAppVersion=0.1.10 packaging\gstore.iss
;
; producing dist\Gstore-windows-x64-setup.exe from the PyInstaller output in
; dist\Gstore.
;
; Why an installer at all. Gstore shipped as a zip, so it lived wherever the
; user happened to unpack it: one install ended up in Downloads under the name
; a browser gives a second copy, "Gstore-windows-x64 (1)", and another inside
; OneDrive\Documents where every file is synced to the cloud and locked while
; it syncs. Both broke updating, and neither is the user's mistake -- an
; application with no proper place to live ends up in the wrong one.
;
; PrivilegesRequired=lowest keeps this a per-user install under
; %LOCALAPPDATA%\Programs, so there is no admin prompt, nothing lands in
; Program Files, and nothing is inside a synced folder.

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

#define MyAppName "Gstore"
#define MyAppPublisher "PKB"
#define MyAppURL "https://gstore.iampkb.dev"
#define MyAppExeName "Gstore.exe"

[Setup]
AppId={{8C5A1F42-3E7B-4D19-9A6C-2F8E5B7D4C13}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}/release-notes/

; Per-user: no admin prompt, and well away from OneDrive and Downloads.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={localappdata}\Programs\{#MyAppName}
DisableProgramGroupPage=yes
DefaultGroupName={#MyAppName}

OutputDir=..\dist
OutputBaseFilename=Gstore-windows-x64-setup
SetupIconFile=..\assets\Gstore.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}

Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

; Closes a running Gstore before replacing it, which is the whole reason the
; zip needed a helper script that waited on a process id.
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; \
    GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
; The whole PyInstaller output, Gstore.exe and its _internal folder together.
Source: "..\dist\Gstore\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{userdesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; \
    Tasks: desktopicon

[Run]
; nowait without skipifsilent, so an update installed in the background still
; brings the app back; the user pressed a button and expects it to return.
Filename: "{app}\{#MyAppExeName}"; Description: "Start {#MyAppName}"; \
    Flags: nowait postinstall

[UninstallDelete]
; Only what the installer put here. The index, the linked accounts and the
; share records live in %LOCALAPPDATA%\Gstore and are deliberately left --
; removing the application must not throw away the only record of which
; account each file is stored on.
Type: filesandordirs; Name: "{app}\_internal"
