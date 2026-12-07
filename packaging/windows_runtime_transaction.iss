function GetFileAttributes(Path: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall';

// Retain only package runtime/launchers. Never move the app root, operator
// subdirectories, or external profiles. Inno's rollback cannot restore replaced
// files; compensation runs after its own rollback, in DeinitializeSetup.
function IsUninstallMetadata(Name: String): Boolean;
begin
  Result := (Length(Name) = 12) and (Copy(Lowercase(Name), 1, 5) = 'unins');
  if not Result then exit;
  Result := (Name[6] >= '0') and (Name[6] <= '9') and
    (Name[7] >= '0') and (Name[7] <= '9') and (Name[8] >= '0') and (Name[8] <= '9') and
    ((CompareText(ExtractFileExt(Name), '.exe') = 0) or
     (CompareText(ExtractFileExt(Name), '.dat') = 0) or
     (CompareText(ExtractFileExt(Name), '.msg') = 0));
end;

function IsPackageRootFile(Name: String): Boolean;
begin
  Result := (CompareText(Name, 'CommsPlan.exe') = 0) or (CompareText(Name, 'FreqInOut.exe') = 0) or
    (CompareText(Name, 'CommsPlan.ico') = 0) or (CompareText(Name, 'FreqInOut.ico') = 0) or IsUninstallMetadata(Name);
end;

function PayloadVerified: Boolean;
begin
  Result := Verified;
end;

procedure Require(Condition: Boolean; MessageText: String);
begin
  if not Condition then RaiseException(MessageText);
end;

function MenuPath: String;
begin
  Result := ExpandConstant('{autoprograms}\CommsPlan.lnk');
end;

function DesktopPath: String;
begin
  Result := ExpandConstant('{commondesktop}\CommsPlan.lnk');
end;

procedure RejectReparseTree(Path: String);
var
  F: TFindRec;
begin
  Require((GetFileAttributes(Path) and $400) = 0, 'Reparse points are not supported: ' + Path);
  if FindFirst(AddBackslash(Path) + '*', F) then
  try
    repeat
      if (F.Name <> '.') and (F.Name <> '..') then begin
        Require((F.Attributes and $400) = 0, 'Reparse point in application tree: ' + F.Name);
        if (F.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
          RejectReparseTree(AddBackslash(Path) + F.Name);
      end;
    until not FindNext(F);
  finally
    FindClose(F);
  end;
end;

function TransactionBlockReason: String;
var Locator, Services, Processes: Variant;
begin
  Result := StationProcessBlockReason;
  if Result <> '' then exit;
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Services := Locator.ConnectServer('', 'root\CIMV2');
    Processes := Services.ExecQuery('SELECT ProcessId FROM Win32_Process WHERE Name LIKE ''unins%.exe''');
    if Processes.Count <> 0 then Result := 'Close the running uninstaller before changing this installation.';
  except
    Result := 'Could not verify running uninstallers. No runtime changes are permitted.';
  end;
end;

function ValidateTarget: String;
var
  RegisteredDir, ConfigDir: String;
begin
  Result := TransactionBlockReason;
  if Result <> '' then exit;
  try
    AppDir := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
    ConfigDir := GetEnv('FREQINOUT_CONFIG_DIR');
    if ConfigDir <> '' then Require(Pos(Lowercase(AddBackslash(AppDir + '\_internal')), Lowercase(AddBackslash(ExpandFileName(ConfigDir)))) <> 1, 'Operator configuration is inside the runtime; relocate it before upgrading.');
    Require(ExtractFileDir(AppDir) <> AppDir, 'A drive root cannot be an application directory.');
    if FileExists(AppDir + '.commsplan-transaction') then
      RaiseException('An interrupted installation needs recovery. Read ' + AppDir + '.commsplan-transaction before retrying.');
    RegisteredDir := AppDir;
    while True do begin
      if DirExists(RegisteredDir) then Require((GetFileAttributes(RegisteredDir) and $400) = 0, 'Reparse application path: ' + RegisteredDir);
      if ExtractFileDir(RegisteredDir) = RegisteredDir then break;
      RegisteredDir := ExtractFileDir(RegisteredDir);
    end;
    if DirExists(AppDir) then RejectReparseTree(AppDir);
    Require(not RegKeyExists(HKCU64, UninstallKey) and not RegKeyExists(HKCU32, UninstallKey) and not RegKeyExists(HKLM32, UninstallKey), 'Conflicting installation registry view; resolve before upgrading.');
    if RegKeyExists(HKLM64, UninstallKey) then begin
      Require(RegQueryStringValue(HKLM64, UninstallKey, 'InstallLocation', RegisteredDir), 'Registered installation has no path.');
      Require(CompareText(RemoveBackslashUnlessRoot(RegisteredDir), AppDir) = 0, 'Target differs from the registered installation.');
    end;
    if DirExists(AppDir + '\_internal') or FileExists(AppDir + '\CommsPlan.exe') or FileExists(AppDir + '\FreqInOut.exe') then begin
      Require(RegQueryStringValue(HKLM64, UninstallKey, 'InstallLocation', RegisteredDir),
        'Existing runtime is not a registered installation. Retain it and choose a clean installation directory.');
      Require(CompareText(RemoveBackslashUnlessRoot(RegisteredDir), AppDir) = 0,
        'Existing runtime does not match the registered installation directory.');
      Require(DirExists(AppDir + '\_internal') and
        (FileExists(AppDir + '\CommsPlan.exe') or FileExists(AppDir + '\FreqInOut.exe')),
        'Incomplete existing runtime; recover the previous installation before retrying.');
    end;
  except
    Result := GetExceptionMessage;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := ValidateTarget;
end;

procedure Journal(State: String);
begin
  Require(SaveStringToFile(RecoveryDir + '\transaction.txt',
    State + #13#10 + 'Application=' + AppDir + #13#10, False), 'Cannot write recovery journal.');
  Log('CommsPlan runtime transaction: ' + State + '; recovery=' + RecoveryDir);
end;

procedure BeginRuntimeReplacement;
var
  I, ExitCode: Integer;
  F: TFindRec;
  Reason: String;
begin
  Reason := ValidateTarget;
  Require(Reason = '', Reason);
  AppDir := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  RecoveryDir := AppDir + '.commsplan-recovery-' + GetDateTimeString('yyyymmdd-hhnnss', #0, #0);
  I := 0;
  while DirExists(RecoveryDir) do begin
    I := I + 1;
    RecoveryDir := AppDir + '.commsplan-recovery-' + GetDateTimeString('yyyymmdd-hhnnss', #0, #0) + '-' + IntToStr(I);
  end;
  Require(CreateDir(RecoveryDir), 'Cannot exclusively create runtime recovery directory.');
  Require(Exec(ExpandConstant('{sys}\icacls.exe'), '"' + RecoveryDir + '" /inheritance:r /grant:r *S-1-5-18:(OI)(CI)F *S-1-5-32-544:(OI)(CI)F', '', SW_HIDE, ewWaitUntilTerminated, ExitCode) and (ExitCode = 0), 'Cannot protect runtime recovery directory.');
  Require(CreateDir(RecoveryDir + '\root-files'), 'Cannot create retained root files directory.');
  RegistrySnapshot := ExpandConstant('{tmp}\CommsPlan-original-uninstall.reg');
  HadRegistration := RegKeyExists(HKLM64, UninstallKey);
  if HadRegistration then
    Require(Exec(ExpandConstant('{sys}\reg.exe'), 'export "HKLM\' + UninstallKey + '" "' + RegistrySnapshot + '" /y /reg:64', '', SW_HIDE, ewWaitUntilTerminated, ExitCode) and (ExitCode = 0), 'Cannot retain uninstall registration.');
  if HadRegistration then Require(FileCopy(RegistrySnapshot, RecoveryDir + '\uninstall.reg', False), 'Cannot retain registry recovery evidence.');
  HadMenu := FileExists(MenuPath);
  if HadMenu then Require(FileCopy(MenuPath, RecoveryDir + '\menu.lnk', False), 'Cannot retain Start menu shortcut.');
  HadDesktop := FileExists(DesktopPath);
  if HadDesktop then Require(FileCopy(DesktopPath, RecoveryDir + '\desktop.lnk', False), 'Cannot retain desktop shortcut.');
  // Copy root metadata before any changes. Other subdirectories stay in place.
  if FindFirst(AppDir + '\*', F) then
  try
    repeat
      if ((F.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) and IsPackageRootFile(F.Name) then
        Require(FileCopy(AppDir + '\' + F.Name, RecoveryDir + '\root-files\' + F.Name, False), 'Cannot retain root file: ' + F.Name);
    until not FindNext(F);
  finally FindClose(F); end;
  Require(SaveStringToFile(AppDir + '.commsplan-transaction', RecoveryDir + #13#10, False), 'Cannot write transaction marker.');
  Started := True;
  Journal('retiring');
  Reason := TransactionBlockReason;
  Require(Reason = '', Reason);
  if FileExists(AppDir + '\CommsPlan.exe') then begin
    Require(RenameFile(AppDir + '\CommsPlan.exe', RecoveryDir + '\CommsPlan.exe'), 'Cannot retire CommsPlan launcher.');
    CanonicalMoved := True;
    Journal('canonical launcher retained');
  end;
  if FileExists(AppDir + '\FreqInOut.exe') then begin
    Require(RenameFile(AppDir + '\FreqInOut.exe', RecoveryDir + '\FreqInOut.exe'), 'Cannot retire historical launcher.');
    LegacyMoved := True;
    Journal('both launchers retained');
  end;
#ifdef QualificationFailRetirement
  RaiseException('Qualification-only failure after launcher retirement');
#endif
  if DirExists(AppDir + '\_internal') then begin
    Require(RenameFile(AppDir + '\_internal', RecoveryDir + '\_internal'), 'Cannot retain previous runtime.');
    OldRuntimeMoved := True;
    Journal('runtime retained');
  end;
  Journal('retired');
#ifdef QualificationFailCopy
  Require(SaveStringToFile(AppDir + '\_internal', 'qualification-only copy obstruction', False), 'Cannot inject copy failure.');
#endif
  NativeInstallBegun := True;
end;

procedure CheckTree(Directory, Prefix: String; Names: TStringList);
  var F: TFindRec; Name: String;
  begin
    if FindFirst(Directory + '\*', F) then
    try
      repeat
        if (F.Name <> '.') and (F.Name <> '..') then begin
          Name := Prefix + F.Name;
          Require((F.Attributes and $400) = 0, 'Unexpected reparse point: ' + Name);
          if (F.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
            CheckTree(Directory + '\' + F.Name, Name + '/', Names)
          else if Names.IndexOf(Lowercase(Name)) < 0 then
            Require((Prefix = '') and ((CompareText(F.Name, 'CommsPlan.ico') = 0) or
              (CompareText(F.Name, 'FreqInOut.ico') = 0) or
              IsUninstallMetadata(F.Name)), 'Unexpected installed file: ' + Name);
        end;
      until not FindNext(F);
    finally FindClose(F); end;
  end;

procedure VerifyPayload;
var
  Lines: TArrayOfString;
  Names: TStringList;
  I: Integer;
  RelativeName, Digest: String;


begin
  ExtractTemporaryFile('windows-payload.sha256');
  Require(LoadStringsFromFile(ExpandConstant('{tmp}\windows-payload.sha256'), Lines), 'Cannot read payload manifest.');
  Names := TStringList.Create;
  try
    Require(GetArrayLength(Lines) > 0, 'Empty payload manifest.');
    for I := 0 to GetArrayLength(Lines) - 1 do begin
      Require((Length(Lines[I]) > 65) and (Copy(Lines[I], 65, 1) = '|'), 'Invalid payload manifest.');
      Digest := Copy(Lines[I], 1, 64);
      RelativeName := Copy(Lines[I], 66, MaxInt);
      Require((Pos('..', RelativeName) = 0) and (Pos(':', RelativeName) = 0) and
        (Copy(RelativeName, 1, 1) <> '/') and (Copy(RelativeName, 1, 1) <> '\'), 'Unsafe payload path.');
      Require(Names.IndexOf(Lowercase(RelativeName)) < 0, 'Duplicate payload path.');
      Names.Add(Lowercase(RelativeName));
      StringChangeEx(RelativeName, '/', '\', True);
      Require(CompareText(GetSHA256OfFile(AppDir + '\' + RelativeName), Digest) = 0,
        'Installed payload verification failed: ' + RelativeName);
    end;
    CheckTree(AppDir, '', Names);
#ifdef QualificationFailVerification
    RaiseException('Qualification-only failure after payload verification');
#endif
  finally Names.Free; end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then BeginRuntimeReplacement;
  if CurStep = ssPostInstall then begin
    try
      VerifyPayload;
      Journal('verified; previous runtime retained for recovery');
      Require(DeleteFile(AppDir + '.commsplan-transaction'), 'Cannot clear transaction marker.');
      Verified := True;
    except
      Log('CommsPlan verification FAILED: ' + GetExceptionMessage);
      if not WizardSilent then MsgBox('Installation verification failed. Setup will restore the previous runtime when it closes. Recovery files: ' + RecoveryDir, mbError, MB_OK);
      WizardForm.FinishedLabel.Caption := 'Installation verification failed. Close Setup to restore the previous runtime. Recovery files: ' + RecoveryDir;
    end;
  end;
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if Started and not Verified then Result := 10;
end;

procedure DeinitializeSetup;
var
  F: TFindRec;
  ExitCode: Integer;
  FailedDir: String;
begin
  if not Started or Verified then exit;
  try
    Require(TransactionBlockReason = '', 'Station process prevents recovery; retain the recovery directory.');
    RejectReparseTree(RecoveryDir);
    Log('Recovering previous runtime; retained files=' + RecoveryDir);
    SaveStringToFile(RecoveryDir + '\transaction.txt', 'recovering' + #13#10 + 'Application=' + AppDir + #13#10, False);
    if not NativeInstallBegun then begin
      if OldRuntimeMoved then Require(RenameFile(RecoveryDir + '\_internal', AppDir + '\_internal'), 'Cannot restore retained runtime.');
      if LegacyMoved then Require(RenameFile(RecoveryDir + '\FreqInOut.exe', AppDir + '\FreqInOut.exe'), 'Cannot restore historical launcher.');
      if CanonicalMoved then Require(RenameFile(RecoveryDir + '\CommsPlan.exe', AppDir + '\CommsPlan.exe'), 'Cannot restore canonical launcher.');
      Journal('recovered before native install');
      Require(DeleteFile(AppDir + '.commsplan-transaction'), 'Cannot clear recovered transaction marker.');
      exit;
    end;
    FailedDir := RecoveryDir + '\failed-new';
    Require(ForceDirectories(FailedDir), 'Cannot retain failed new files.');
    // Root files created by this installer are package-owned. Preserve failed
    // copies before restoring the exact originals (including uninstall records).
    if FindFirst(AppDir + '\*', F) then
    try
      repeat
        if (F.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0 then
          if IsPackageRootFile(F.Name) then
            Require(RenameFile(AppDir + '\' + F.Name, FailedDir + '\' + F.Name), 'Cannot retain failed root file: ' + F.Name);
      until not FindNext(F);
    finally FindClose(F); end;
    if OldRuntimeMoved then begin
      if DirExists(AppDir + '\_internal') or FileExists(AppDir + '\_internal') then
        Require(RenameFile(AppDir + '\_internal', FailedDir + '\_internal'), 'Cannot retire incomplete new runtime.');
      Require(RenameFile(RecoveryDir + '\_internal', AppDir + '\_internal'), 'Cannot restore previous runtime.');
    end else if not DirExists(RecoveryDir + '\root-files\_internal') and not FileExists(RecoveryDir + '\root-files\CommsPlan.exe') and not FileExists(RecoveryDir + '\root-files\FreqInOut.exe') then begin
      // Fresh install failure: quarantine only the new package runtime.
      if DirExists(AppDir + '\_internal') or FileExists(AppDir + '\_internal') then Require(RenameFile(AppDir + '\_internal', FailedDir + '\_internal'), 'Cannot retain failed fresh runtime.');
    end;
    if FindFirst(RecoveryDir + '\root-files\*', F) then
    try
      repeat
        if ((F.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) and
          not (CanonicalMoved and (CompareText(F.Name, 'CommsPlan.exe') = 0)) and
          not (LegacyMoved and (CompareText(F.Name, 'FreqInOut.exe') = 0)) then
          Require(FileCopy(RecoveryDir + '\root-files\' + F.Name, AppDir + '\' + F.Name, False), 'Cannot restore root file: ' + F.Name);
      until not FindNext(F);
    finally FindClose(F); end;
    Require(RegDeleteKeyIncludingSubkeys(HKLM64, UninstallKey) or not RegKeyExists(HKLM64, UninstallKey), 'Cannot remove failed uninstall registration.');
    if HadRegistration then
      Require(Exec(ExpandConstant('{sys}\reg.exe'), 'import "' + RegistrySnapshot + '" /reg:64', '', SW_HIDE, ewWaitUntilTerminated, ExitCode) and (ExitCode = 0), 'Cannot restore uninstall registration.')
    else RegDeleteKeyIncludingSubkeys(HKLM64, UninstallKey);
    if HadMenu then Require(FileCopy(RecoveryDir + '\menu.lnk', MenuPath, False), 'Cannot restore Start menu shortcut.')
    else Require(not FileExists(MenuPath) or DeleteFile(MenuPath), 'Cannot remove new Start menu shortcut.');
    if HadDesktop then Require(FileCopy(RecoveryDir + '\desktop.lnk', DesktopPath, False), 'Cannot restore desktop shortcut.')
    else Require(not FileExists(DesktopPath) or DeleteFile(DesktopPath), 'Cannot remove new desktop shortcut.');
    if CanonicalMoved then Require(RenameFile(RecoveryDir + '\CommsPlan.exe', AppDir + '\CommsPlan.exe'), 'Cannot restore canonical launcher.');
    if LegacyMoved then Require(RenameFile(RecoveryDir + '\FreqInOut.exe', AppDir + '\FreqInOut.exe'), 'Cannot restore historical launcher.');
    Journal('recovered; installation failed');
    Require(DeleteFile(AppDir + '.commsplan-transaction'), 'Cannot clear recovered transaction marker.');
  except
    Log('RECOVERY INCOMPLETE; retained files at ' + RecoveryDir + ': ' + GetExceptionMessage);
    if not WizardSilent then MsgBox('Recovery needs attention. Retained files: ' + RecoveryDir + #13#10 + GetExceptionMessage, mbError, MB_OK);
  end;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID = wpFinished) and Started and not Verified then
    WizardForm.FinishedLabel.Caption := 'Installation verification failed. Close Setup to restore the previous runtime. Recovery files: ' + RecoveryDir;
end;
