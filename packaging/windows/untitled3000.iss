; Inno Setup script for Untitled 3000 (Windows x64, per-user, no admin rights).
;
; Built by packaging\build_windows.ps1, which passes:
;   /DAppVersion=<semver>  /DAppVersionQuad=<a.b.c.d>  /DSourceDir=<PyInstaller onedir>
;   /DOutputDir=<dist>     /DOutputBaseFilename=<file name without .exe>
;
; Update in place: every release installs over the previous one — same AppId, same folder,
; one Start-menu entry, one uninstaller, one row in "Installed apps". Installing an older
; version over a newer one is refused (InitializeSetup below; /ALLOWDOWNGRADE overrides);
; the same version reinstalls (repair).
;
; User data (settings, keymap, sessions, hot exit, plugins) lives in %APPDATA%\Untitled3000,
; never in the install folder: neither an update nor the uninstaller touches it. Do not add
; [UninstallDelete] / [InstallDelete] entries or code outside {app}
; (tests\test_packaging.py checks this).

#ifndef AppVersion
  #error AppVersion is not defined: build with packaging\build_windows.ps1
#endif
#ifndef AppVersionQuad
  #define AppVersionQuad "0.0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\build\pyinstaller\dist\untitled3000"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "untitled3000-" + AppVersion + "-win-x64-setup"
#endif

#define AppName "Untitled 3000"
#define AppExe "untitled3000.exe"
; !!! NEVER CHANGE AppGuid !!! It is how Windows and this installer recognise an existing
; installation. A new GUID means a second, side-by-side installation for every user.
#define AppGuid "5DE9F773-1987-4EA1-8451-EA42A1DCD859"
; Held by the running editor (untitled3000.platform.APP_MUTEX) — never change either.
#define AppMutexName "Untitled3000.Running"
; Where Windows keeps this installation's uninstall entry (per user: under HKCU).
#define UninstallRegKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\{" + AppGuid + "}_is1"

; File associations (task "associations", per user, HKCU): the editor is OFFERED in Explorer's
; "Open with" list and in Settings > Default apps for these extensions; it is never made the
; default program (no value under .ext itself, no UserChoice). The list is core.file_associations
; .associated_extensions(): the extensions of core/syntax.py without what Windows runs on a
; double click; tests\test_packaging.py keeps the two equal. Never edit it by hand without that.
#define AssocExts "bash,c,cc,cfg,cjs,code-workspace,conf,containerfile,cpp,csproj,css,cts,cxx,diff,dockerfile,editorconfig,h,hh,hpp,htm,html,hxx,ini,ino,j2,jinja,js,json,json5,jsonc,jsx,less,log,mak,markdown,md,mdown,mjs,mk,mts,neon,patch,properties,py,pyi,scss,sh,sql,sublime-keymap,sublime-settings,svg,toml,ts,tsx,txt,xhtml,xlf,xliff,xml,xsd,xsl,yaml,yml,zsh"
#define ProgId "Untitled3000.File"
; the name in HKCU\Software\RegisteredApplications (Windows' Default apps page takes it as
; registeredAppUser=) and the key it points to
#define RegisteredName "Untitled3000"
#define CapabilitiesKey "Software\Untitled3000\Capabilities"

; One [Registry] block per extension (called from [Registry]; Rest and Ext are loop variables).
#define Rest ""
#sub AssocOpenWithProgids
  #define Ext Copy(Rest, 1, Pos(",", Rest) - 1)
Root: HKA; Subkey: "Software\Classes\.{#Ext}\OpenWithProgids"; ValueType: string; ValueName: "{#ProgId}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: associations
Root: HKA; Subkey: "{#CapabilitiesKey}\FileAssociations"; ValueType: string; ValueName: ".{#Ext}"; ValueData: "{#ProgId}"; Tasks: associations
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}\SupportedTypes"; ValueType: string; ValueName: ".{#Ext}"; ValueData: ""; Flags: uninsdeletevalue; Tasks: associations
#endsub
[Setup]
AppId={{{#AppGuid}}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Marcin Staniszczak
VersionInfoVersion={#AppVersionQuad}
VersionInfoProductVersion={#AppVersionQuad}
VersionInfoProductTextVersion={#AppVersion}
VersionInfoDescription={#AppName} Setup
; Per-user install, no UAC prompt: {autopf} = %LOCALAPPDATA%\Programs. Deliberately no
; "install for all users" override: a per-user and an all-users copy would be two
; installations.
PrivilegesRequired=lowest
; Inno Setup 6.7+ turns Windows' RedirectionGuard on for Setup by default, and a Setup that
; did not elevate passes it on to everything it starts — including the editor launched from
; the last page. That editor (and every program it starts: language servers, terminals,
; debuggers) then cannot follow junctions the user made, e.g. uv's Python links, so a project
; .venv's basedpyright dies at once. Setup never runs elevated here (nothing to protect
; against an unprivileged user's links), so it stays off. smoke_windows.ps1 checks it.
RedirectionGuard=no
DefaultDirName={autopf}\{#AppName}
UsePreviousAppDir=yes
DisableDirPage=auto
DisableProgramGroupPage=yes
DefaultGroupName={#AppName}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
AppMutex={#AppMutexName}
CloseApplications=yes
#ifdef SignSetup
; build_windows.ps1 -SignThumbprint: ISCC /Su3ksign=... (packaging\windows\sign_files.ps1) signs
; the setup and the uninstaller it embeds
SignTool=u3ksign
SignedUninstaller=yes
#endif
RestartApplications=no
SetupIconFile=..\icons\untitled3000.ico
UninstallDisplayIcon={app}\{#AppExe}
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
ChangesAssociations=yes
; the "shellcommand" task edits the user PATH: Setup and the uninstaller broadcast the change
ChangesEnvironment=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "openwith"; Description: "Add ""Open with {#AppName}"" to the context menu of files"; GroupDescription: "Explorer integration:"; Flags: unchecked
; Open with / Default apps for text and code files (see AssocExts); checked by default, also
; when updating an installation that did not have the task yet (Setup remembers ticked AND
; unticked tasks, a task it has never seen gets its default). Unticked on an update:
; RemoveAssociations in [Code].
Name: "associations"; Description: "Offer {#AppName} for text and code files (Open with, Default apps)"; GroupDescription: "Explorer integration:"
; "u3k ." / "u3k file.py" in any terminal: {app}\bin\u3k.cmd and {app}\bin on the user PATH
; (CurStepChanged / CurUninstallStepChanged in [Code]). Checked by default.
Name: "shellcommand"; Description: "Add the ""u3k"" command to PATH (open files and folders from a terminal)"; GroupDescription: "Command line:"

[InstallDelete]
; The previous version's program files: modules removed in this release must not linger.
Type: filesandordirs; Name: "{app}\_internal"
; The u3k launcher: installed again below only with the task (unticked on an update: gone).
Type: files; Name: "{app}\bin\u3k.cmd"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; "start" in it returns to the shell at once; the editor resolves relative paths itself
Source: "u3k.cmd"; DestDir: "{app}\bin"; Flags: ignoreversion; Tasks: shellcommand

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; "Open with" for any file (Explorer's context menu) and the Applications entry Windows uses
; for its "Open with" list. Only with the task; removed by the uninstaller.
Root: HKA; Subkey: "Software\Classes\*\shell\Untitled3000"; ValueType: string; ValueName: ""; ValueData: "Open with {#AppName}"; Flags: uninsdeletekey; Tasks: openwith
Root: HKA; Subkey: "Software\Classes\*\shell\Untitled3000"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\{#AppExe}"",0"; Tasks: openwith
Root: HKA; Subkey: "Software\Classes\*\shell\Untitled3000\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""; Tasks: openwith
; Applications\untitled3000.exe is shared by the tasks "openwith" and "associations": either one
; writes it, the uninstaller deletes the key, and RemoveApplicationsEntry removes it when
; neither is ticked (SupportedTypes below belongs to "associations" alone).
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}"; ValueType: string; ValueName: "FriendlyAppName"; ValueData: "{#AppName}"; Flags: uninsdeletekey; Tasks: openwith associations
Root: HKA; Subkey: "Software\Classes\Applications\{#AppExe}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""; Tasks: openwith associations

; Task "associations": one ProgId, the extensions' OpenWithProgids, Capabilities +
; RegisteredApplications (what Settings > Default apps lists), SupportedTypes.
Root: HKA; Subkey: "Software\Classes\{#ProgId}"; ValueType: string; ValueName: ""; ValueData: "{#AppName} file"; Flags: uninsdeletekey; Tasks: associations
Root: HKA; Subkey: "Software\Classes\{#ProgId}"; ValueType: string; ValueName: "FriendlyTypeName"; ValueData: "{#AppName} file"; Tasks: associations
Root: HKA; Subkey: "Software\Classes\{#ProgId}\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"",0"; Tasks: associations
Root: HKA; Subkey: "Software\Classes\{#ProgId}\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#AppExe}"" ""%1"""; Tasks: associations
Root: HKA; Subkey: "Software\Untitled3000"; Flags: uninsdeletekey; Tasks: associations
Root: HKA; Subkey: "{#CapabilitiesKey}"; ValueType: string; ValueName: "ApplicationName"; ValueData: "{#AppName}"; Tasks: associations
Root: HKA; Subkey: "{#CapabilitiesKey}"; ValueType: string; ValueName: "ApplicationDescription"; ValueData: "Text and code editor"; Tasks: associations
Root: HKA; Subkey: "Software\RegisteredApplications"; ValueType: string; ValueName: "{#RegisteredName}"; ValueData: "{#CapabilitiesKey}"; Flags: uninsdeletevalue; Tasks: associations
#for {Rest = AssocExts + ","; Rest != ""; Rest = Copy(Rest, Pos(",", Rest) + 1)} AssocOpenWithProgids

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
; Release checks only (smoke_windows.ps1 passes /U3KSELFTEST=1 with /LOG): the installed app's
; --self-test started by Setup itself — the way "Launch Untitled 3000" starts it — so the
; log shows what an editor started by Setup inherits.
Filename: "{app}\{#AppExe}"; Parameters: "--self-test"; Flags: runhidden waituntilterminated logoutput; Check: SelfTestRequested

[UninstallDelete]
; Byte-code caches Python writes next to the bundled debugger sources at run time (inside
; the install folder only).
Type: filesandordirs; Name: "{app}\_internal"

[Code]
const
  UninstallKey = '{#UninstallRegKey}';
  EnvironmentKey = 'Environment';

{ /U3KSELFTEST=1: run the installed app's --self-test from Setup (see [Run]). }
function SelfTestRequested: Boolean;
begin
  Result := ExpandConstant('{param:U3KSELFTEST|0}') = '1';
end;

{ Semantic versions: MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]; build metadata is ignored and a
  pre-release sorts before its release (1.0.0-rc.1 < 1.0.0). }

function IsDigits(S: String): Boolean;
var
  I: Integer;
begin
  Result := Length(S) > 0;
  for I := 1 to Length(S) do
    if (S[I] < '0') or (S[I] > '9') then
    begin
      Result := False;
      Exit;
    end;
end;

function NextPart(var S: String; Sep: Char): String;
var
  P: Integer;
begin
  P := Pos(Sep, S);
  if P = 0 then
  begin
    Result := S;
    S := '';
  end
  else
  begin
    Result := Copy(S, 1, P - 1);
    S := Copy(S, P + 1, Length(S));
  end;
end;

function CompareInts(A, B: Integer): Integer;
begin
  if A < B then Result := -1
  else if A > B then Result := 1
  else Result := 0;
end;

function CompareIdent(A, B: String): Integer;
begin
  if IsDigits(A) and IsDigits(B) then
    Result := CompareInts(StrToIntDef(A, 0), StrToIntDef(B, 0))
  else if IsDigits(A) then
    Result := -1  { numeric identifiers sort before alphanumeric ones }
  else if IsDigits(B) then
    Result := 1
  else
    Result := CompareStr(A, B);
  if Result < 0 then Result := -1;
  if Result > 0 then Result := 1;
end;

function CompareSemVer(A, B: String): Integer;
var
  RestA, RestB, CoreA, CoreB, PreA, PreB, PartA, PartB: String;
  I: Integer;
begin
  { Never pass a variable to NextPart and assign its result to the same variable: Pascal
    Script copies "var" arguments back after the call, overwriting the result. }
  RestA := A;
  PreA := NextPart(RestA, '+');  { drop +build }
  RestB := B;
  PreB := NextPart(RestB, '+');
  CoreA := NextPart(PreA, '-');  { PreA keeps the pre-release (or '') }
  CoreB := NextPart(PreB, '-');
  for I := 1 to 3 do
  begin
    PartA := NextPart(CoreA, '.');
    PartB := NextPart(CoreB, '.');
    Result := CompareInts(StrToIntDef(PartA, 0), StrToIntDef(PartB, 0));
    if Result <> 0 then Exit;
  end;
  if (PreA = '') and (PreB = '') then begin Result := 0; Exit; end;
  if PreA = '' then begin Result := 1; Exit; end;
  if PreB = '' then begin Result := -1; Exit; end;
  while (PreA <> '') or (PreB <> '') do
  begin
    if PreA = '' then begin Result := -1; Exit; end;
    if PreB = '' then begin Result := 1; Exit; end;
    PartA := NextPart(PreA, '.');
    PartB := NextPart(PreB, '.');
    Result := CompareIdent(PartA, PartB);
    if Result <> 0 then Exit;
  end;
  Result := 0;
end;

function HasParam(Name: String): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), Name) = 0 then
    begin
      Result := True;
      Exit;
    end;
end;

function InstalledVersion(): String;
begin
  Result := '';
  if not RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', Result) then
    RegQueryStringValue(HKLM, UninstallKey, 'DisplayVersion', Result);
end;

{ The "shellcommand" task: the install folder's bin on the user PATH (HKCU\Environment), once.
  Entries compare case-insensitively, with or without quotes / a trailing backslash; the
  other entries stay as they are. Removed again when the task is unticked on an update and
  by the uninstaller. Mirrors untitled3000.core.shell_command.path_with / path_without. }

function ShellCommandDir(): String;
begin
  Result := ExpandConstant('{app}\bin');
end;

function SamePathEntry(Entry, Folder: String): Boolean;
var
  A, B: String;
begin
  A := RemoveBackslash(RemoveQuotes(Trim(Entry)));
  B := RemoveBackslash(RemoveQuotes(Trim(Folder)));
  Result := (A <> '') and (CompareText(A, B) = 0);
end;

procedure AddToUserPath(Folder: String);
var
  Paths, Rest, Entry: String;
begin
  if not RegQueryStringValue(HKCU, EnvironmentKey, 'Path', Paths) then
    Paths := '';
  Rest := Paths;
  while Rest <> '' do
  begin
    Entry := NextPart(Rest, ';');
    if SamePathEntry(Entry, Folder) then
    begin
      Log('User PATH already has ' + Folder);
      Exit;
    end;
  end;
  if (Paths <> '') and (Paths[Length(Paths)] <> ';') then
    Paths := Paths + ';';
  Paths := Paths + Folder;
  if RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Paths) then
    Log('Added to the user PATH: ' + Folder)
  else
    Log('Could not add to the user PATH: ' + Folder);
end;

procedure RemoveFromUserPath(Folder: String);
var
  Paths, Rest, Entry, Kept: String;
  Found, First: Boolean;
begin
  if not RegQueryStringValue(HKCU, EnvironmentKey, 'Path', Paths) then
    Exit;
  Rest := Paths;
  Kept := '';
  Found := False;
  First := True;
  while Rest <> '' do
  begin
    Entry := NextPart(Rest, ';');
    if SamePathEntry(Entry, Folder) then
      Found := True
    else
    begin
      if not First then
        Kept := Kept + ';';
      Kept := Kept + Entry;
      First := False;
    end;
  end;
  if not Found then
    Exit;
  if Kept = '' then
    RegDeleteValue(HKCU, EnvironmentKey, 'Path')
  else
    RegWriteExpandStringValue(HKCU, EnvironmentKey, 'Path', Kept);
  Log('Removed from the user PATH: ' + Folder);
end;

{ The "associations" task unticked on an update: remove what an earlier Setup wrote for it
  (Setup only ever adds). Exactly our own values and keys: the extensions' OpenWithProgids
  values one by one and our RegisteredApplications value, never those shared keys; the
  ProgId and Capabilities keys are ours alone. Nothing here touches the default program of
  a type (no value under .ext, no UserChoice). Uninstalling needs none of this: [Registry]
  flags do it. }
procedure RemoveAssociations;
var
  Rest: String;
begin
  Rest := '{#AssocExts},';
  while Rest <> '' do
    RegDeleteValue(HKCU, 'Software\Classes\.' + NextPart(Rest, ',') + '\OpenWithProgids',
      '{#ProgId}');
  RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\{#ProgId}');
  RegDeleteValue(HKCU, 'Software\RegisteredApplications', '{#RegisteredName}');
  RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Untitled3000');
  RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\Applications\{#AppExe}\SupportedTypes');
  Log('Removed the file associations');
end;

{ Neither "openwith" nor "associations" is ticked: remove Applications\untitled3000.exe, but
  only one that an earlier Setup wrote (it alone sets FriendlyAppName). Windows makes the same
  key when the user picks the editor with "Choose another app": deleting that one would break
  the user's own choice of default program. }
procedure RemoveApplicationsEntry;
var
  Name: String;
begin
  if RegQueryStringValue(HKCU, 'Software\Classes\Applications\{#AppExe}', 'FriendlyAppName', Name)
     and (Name = '{#AppName}') then
    RegDeleteKeyIncludingSubkeys(HKCU, 'Software\Classes\Applications\{#AppExe}');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if WizardIsTaskSelected('shellcommand') then
      AddToUserPath(ShellCommandDir())
    else
      RemoveFromUserPath(ShellCommandDir());
    if not WizardIsTaskSelected('associations') then
      RemoveAssociations();
    if not WizardIsTaskSelected('associations') and not WizardIsTaskSelected('openwith') then
      RemoveApplicationsEntry();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RemoveFromUserPath(ShellCommandDir());
end;

function InitializeSetup(): Boolean;
var
  Installed: String;
begin
  Result := True;
  Installed := InstalledVersion();
  Log('Installed version: "' + Installed + '", this setup: {#AppVersion}');
  if (Installed <> '') and (CompareSemVer('{#AppVersion}', Installed) < 0)
     and not HasParam('/ALLOWDOWNGRADE') then
  begin
    SuppressibleMsgBox(
      '{#AppName} ' + Installed + ' is already installed, which is newer than this setup ('
      + '{#AppVersion}).' + #13#10#13#10
      + 'Installing an older version over a newer one is not supported. Uninstall '
      + '{#AppName} first (your settings are kept), or run this setup with /ALLOWDOWNGRADE.',
      mbError, MB_OK, IDOK);
    Result := False;
  end;
end;
