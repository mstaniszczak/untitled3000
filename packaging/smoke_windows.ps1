<#
.SYNOPSIS
  Smoke-test the Windows installer: install, self-test, update, downgrade guard, uninstall.

.DESCRIPTION
      powershell -ExecutionPolicy Bypass -File packaging\smoke_windows.ps1 `
          -Setup dist\untitled3000-0.1.0-win-x64-setup.exe `
          [-UpgradeSetup dist\untitled3000-0.0.2-win-x64-setup.exe]

  Installs silently for the current user into a temporary folder, runs the installed app's
  --bench-startup and --self-test with a temporary U3K_HOME (your real settings in
  %APPDATA%\Untitled3000 are never used) - the self-test a second time with a PATH of
  System32 only, where the language servers, the Python for basedpyright and git must come
  from the bundled tools - and uninstalls at the end. With -UpgradeSetup
  (a build of a newer version, e.g. made with U3K_BUILD_VERSION=0.0.2) it also checks that
  the update lands in the same folder with one uninstall entry, that files of the old
  version are gone, that the older setup then refuses to downgrade, and that re-running the
  same version (repair) works. It also installs the same version again with the file
  associations task ticked / unticked and with the Open with task alone, in every
  combination, and checks the registry each time (nothing is ever made a default program).

  Refuses to run when Untitled 3000 is already installed for this user (it would be
  replaced and removed).

  The installed app's first idle (--bench-startup) must come within U3K_STARTUP_LIMIT_MS
  (default 4500 ms: three times the 1.5 s budget, for a cold start on a CI runner).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Setup,
    [string]$UpgradeSetup = ""
)

$ErrorActionPreference = "Stop"
$StartupLimitMs = if ($env:U3K_STARTUP_LIMIT_MS) { [int]$env:U3K_STARTUP_LIMIT_MS } else { 4500 }
$AppGuid = "5DE9F773-1987-4EA1-8451-EA42A1DCD859"
$UninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{$AppGuid}_is1"
$StartMenuLink = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Untitled 3000.lnk"
$UserData = Join-Path $env:APPDATA "Untitled3000"
$OpenWithKey = "HKCU:\Software\Classes\*\shell\Untitled3000"
$AppsKey = "HKCU:\Software\Classes\Applications\untitled3000.exe"
$ProgIdKey = "HKCU:\Software\Classes\Untitled3000.File"
$CapabilitiesKey = "HKCU:\Software\Untitled3000\Capabilities"
$RegisteredAppsKey = "HKCU:\Software\RegisteredApplications"
$AssocProgId = "Untitled3000.File"
# types the "associations" task offers / must never offer (core.file_associations)
$AssocOffered = @(".py", ".md", ".json", ".txt", ".toml", ".yaml", ".cpp", ".html")
$AssocNever = @(".pyw", ".bat", ".cmd", ".ps1", ".psm1", ".psd1", ".js")

function Get-RegValue([string]$Key, [string]$Name) {
    # $null when the key or the value is missing (-LiteralPath: no wildcards in key names)
    if (-not (Test-Path -LiteralPath $Key)) { return $null }
    return (Get-Item -LiteralPath $Key).GetValue($Name, $null)
}

function Test-HasValue([string]$Key, [string]$Name) {
    return ($null -ne (Get-Item -LiteralPath $Key -ErrorAction SilentlyContinue)) -and
        ((Get-Item -LiteralPath $Key).GetValueNames() -contains $Name)
}

function Test-Associations([bool]$On, [bool]$AppsKeyExpected, [string]$When) {
    # $On: the "associations" task is ticked; $AppsKeyExpected: Applications\untitled3000.exe exists
    # (either task). Never the default program: no default value under .ext, no UserChoice.
    Write-Host "  ($When)"
    foreach ($ext in $AssocOffered) {
        $owp = "HKCU:\Software\Classes\$ext\OpenWithProgids"
        Check ((Test-HasValue $owp $AssocProgId) -eq $On) "$ext OpenWithProgids $(if ($On) { 'offers' } else { 'does not offer' }) the editor"
        Check ((Test-HasValue "$AppsKey\SupportedTypes" $ext) -eq $On) "SupportedTypes $(if ($On) { 'lists' } else { 'does not list' }) $ext"
        Check ((Get-RegValue "$CapabilitiesKey\FileAssociations" $ext) -eq $(if ($On) { $AssocProgId } else { $null })) "Capabilities FileAssociations for $ext"
    }
    foreach ($ext in $AssocNever) {
        Check (-not (Test-HasValue "HKCU:\Software\Classes\$ext\OpenWithProgids" $AssocProgId)) "$ext is never offered"
    }
    Check ((Test-Path -LiteralPath $ProgIdKey) -eq $On) "ProgId key $(if ($On) { 'present' } else { 'absent' })"
    if ($On) {
        $cmd = Get-RegValue "$ProgIdKey\shell\open\command" ""
        Check ($cmd -like "*untitled3000.exe`" `"%1`"") "ProgId open command runs the installed exe ($cmd)"
        Check ($null -ne (Get-RegValue "$ProgIdKey\DefaultIcon" "")) "ProgId has an icon"
        Check ((Get-RegValue $CapabilitiesKey "ApplicationName") -eq "Untitled 3000") "Capabilities ApplicationName"
    }
    Check ((Get-RegValue $RegisteredAppsKey "Untitled3000") -eq $(if ($On) { "Software\Untitled3000\Capabilities" } else { $null })) "RegisteredApplications value $(if ($On) { 'present' } else { 'absent' })"
    Check ((Test-Path -LiteralPath $AppsKey) -eq $AppsKeyExpected) "Applications\untitled3000.exe $(if ($AppsKeyExpected) { 'present' } else { 'absent' })"
    # never the default program of a type
    foreach ($ext in $AssocOffered + $AssocNever) {
        $default = Get-RegValue "HKCU:\Software\Classes\$ext" ""
        Check ($default -ne $AssocProgId) "$ext default program is not ours"
        $choice = Get-RegValue "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\$ext\UserChoice" "ProgId"
        Check ($choice -ne $AssocProgId) "$ext has no UserChoice of ours"
    }
    # shared keys stay: only our own values are ever removed
    Check (Test-Path -LiteralPath $RegisteredAppsKey) "RegisteredApplications key itself still there"
}

function Test-UserPathHas([string]$Folder) {
    # the "u3k" task: {app}\bin on the user PATH (HKCU\Environment, read unexpanded)
    $value = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $value) { return $false }
    foreach ($entry in $value.Split(";")) {
        if ($entry.Trim().Trim('"').TrimEnd("\") -ieq $Folder.TrimEnd("\")) { return $true }
    }
    return $false
}

$failures = New-Object System.Collections.Generic.List[string]
function Check([bool]$Condition, [string]$What) {
    if ($Condition) { Write-Host "  ok    $What" -ForegroundColor Green }
    else { Write-Host "  FAIL  $What" -ForegroundColor Red; $failures.Add($What) }
}

function Get-Installed {
    if (Test-Path $UninstallKey) { return Get-ItemProperty $UninstallKey }
    return $null
}

function Get-OurUninstallEntries {
    $all = @()
    foreach ($root in @("HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall", "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall")) {
        if (Test-Path $root) {
            $all += Get-ChildItem $root | ForEach-Object { Get-ItemProperty $_.PSPath } |
                Where-Object { $_.PSObject.Properties["DisplayName"] -and $_.DisplayName -like "Untitled 3000*" }
        }
    }
    return ,$all
}

function Invoke-Setup([string]$Exe, [string[]]$Extra) {
    $log = Join-Path $Work ("setup-" + [guid]::NewGuid().ToString("N").Substring(0, 8) + ".log")
    $script:LastSetupLog = $log
    $argList = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/LOG=`"$log`"") + $Extra
    $p = Start-Process -FilePath $Exe -ArgumentList $argList -PassThru
    if (-not $p.WaitForExit(180000)) {
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        return -999  # hung (e.g. waiting for an answer that never comes)
    }
    return $p.ExitCode
}

function Invoke-App([string]$Exe, [string[]]$Arguments) {
    $home3k = Join-Path $Work ("home-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory -Force $home3k | Out-Null
    $saved = $env:U3K_HOME
    try {
        $env:U3K_HOME = $home3k
        $out = & $Exe @Arguments | Out-String
        return @($LASTEXITCODE, $out)
    } finally {
        $env:U3K_HOME = $saved
    }
}

function Test-InstalledApp([string]$Dir, [string]$ExpectVersion) {
    $exe = Join-Path $Dir "untitled3000.exe"
    Check (Test-Path $exe) "installed exe exists ($exe)"
    $reg = Get-Installed
    Check ($null -ne $reg -and $reg.DisplayVersion -eq $ExpectVersion) "uninstall entry shows version $ExpectVersion"
    Check ((Get-OurUninstallEntries).Count -eq 1) "exactly one 'Untitled 3000' entry in Installed apps"
    Check (Test-Path $StartMenuLink) "Start menu shortcut"
    $r = Invoke-App $exe @("--bench-startup")
    $started = $r[1] -match "startup_to_idle_ms (\d+)"
    $ms = if ($started) { [int]$Matches[1] } else { -1 }
    Check $started "starts (bench: $ms ms)"
    Check ($started -and $ms -le $StartupLimitMs) "first idle within $StartupLimitMs ms (U3K_STARTUP_LIMIT_MS)"
    $r = Invoke-App $exe @("--self-test")
    $r[1].Trim().Split("`n") | ForEach-Object { Write-Host "        $_" }
    Check ($r[0] -eq 0 -and $r[1] -match "SELFTEST RESULT ok") "self-test (docs viewer, Markdown preview, edit/save, git gutter, language servers)"
    # Once more with a PATH that has no developer tools: everything must come from the bundle
    # (core.bundled): ruff + basedpyright, the Python for basedpyright, MinGit for the gutter.
    $savedPath = $env:PATH
    try {
        $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\Wbem"
        $r = Invoke-App $exe @("--self-test")
    } finally {
        $env:PATH = $savedPath
    }
    $r[1].Trim().Split("`n") | ForEach-Object { Write-Host "        $_" }
    Check ($r[0] -eq 0 -and $r[1] -match "SELFTEST RESULT ok") "self-test with no tools on PATH"
    Check ($r[1] -match "SELFTEST bundled ok") "bundled ruff, Node.js, Python, ripgrep, uv, MinGit run"
    Check ($r[1] -match "SELFTEST lsp ok .*basedpyright running \(bundled\).*ruff running \(bundled\)") "bundled basedpyright + ruff: running, diagnostics, hover"
    Check ($r[1] -match "SELFTEST git ok .*\(git: bundled\)") "git gutter with the bundled MinGit"
}

function Get-SetupVersion([string]$Exe) {
    return (Get-Item $Exe).VersionInfo.ProductVersion.Trim()
}

if (Get-Installed) {
    throw "Untitled 3000 is already installed for this user: uninstall it first (this test installs and removes it)"
}
$Setup = (Resolve-Path $Setup).Path
$Work = Join-Path ([System.IO.Path]::GetTempPath()) ("u3k-smoke-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$Dir = Join-Path $Work "Untitled 3000"
New-Item -ItemType Directory -Force $Work | Out-Null
$userDataBefore = if (Test-Path $UserData) { (Get-ChildItem -Recurse -Force $UserData | Measure-Object).Count } else { -1 }
Write-Host "work dir $Work"

try {
    Write-Host "`n== install $Setup"
    $v1 = Get-SetupVersion $Setup
    # /U3KSELFTEST=1: Setup itself runs the installed app's --self-test (logged), the way its
    # "Launch Untitled 3000" checkbox starts the editor: what Setup passes on (Windows'
    # RedirectionGuard, Inno Setup 6.7+) breaks junctions in everything the editor starts.
    $rc = Invoke-Setup $Setup @("/DIR=`"$Dir`"", "/U3KSELFTEST=1")
    Check ($rc -eq 0) "setup exit code 0 (got $rc)"
    $setupLog = if (Test-Path $script:LastSetupLog) { Get-Content -Raw $script:LastSetupLog } else { "" }
    $setupLog.Split("`n") | Where-Object { $_ -match "RedirectionGuard|SELFTEST" } |
        ForEach-Object { Write-Host "        $($_.TrimEnd())" }
    Check ($setupLog -notmatch "RedirectionGuard status for current process: Enabled") "Setup does not enable RedirectionGuard (RedirectionGuard=no)"
    Check ($setupLog -match "SELFTEST redirection_guard ok") "the editor started by Setup runs without RedirectionGuard"
    Check ($setupLog -match "SELFTEST RESULT ok") "self-test started by Setup"
    Test-InstalledApp $Dir $v1

    Write-Host "`n== the u3k command (task on by default)"
    $u3k = Join-Path $Dir "bin\u3k.cmd"
    Check (Test-Path $u3k) "bin\u3k.cmd installed"
    Check (Test-UserPathHas (Join-Path $Dir "bin")) "bin folder on the user PATH"
    $saved = $env:U3K_HOME
    $env:U3K_HOME = Join-Path $Work "home-u3k"  # inherited by the editor u3k starts
    $sw = [Diagnostics.Stopwatch]::StartNew()
    Push-Location $Work
    & $u3k .
    Pop-Location
    $returned = $sw.Elapsed.TotalSeconds
    $env:U3K_HOME = $saved
    Check ($returned -lt 10) "u3k returns to the shell at once ($([int]$returned) s)"
    $exe = Join-Path $Dir "untitled3000.exe"
    $deadline = (Get-Date).AddSeconds(30)
    $started = $null
    while (-not $started -and (Get-Date) -lt $deadline) {
        $started = Get-Process untitled3000 -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe }
        if (-not $started) { Start-Sleep -Milliseconds 200 }
    }
    Check ($null -ne $started) "u3k started the installed editor"
    $started | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1

    if ($UpgradeSetup) {
        $UpgradeSetup = (Resolve-Path $UpgradeSetup).Path
        $v2 = Get-SetupVersion $UpgradeSetup
        Write-Host "`n== update to $v2 (no /DIR: must reuse the previous folder)"
        $stale = Join-Path $Dir "_internal\stale-file-from-old-version.txt"
        Set-Content -Path $stale -Value "x" -Encoding ascii
        $rc = Invoke-Setup $UpgradeSetup @()
        Check ($rc -eq 0) "update exit code 0 (got $rc)"
        $reg = Get-Installed
        Check ($null -ne $reg -and $reg.InstallLocation.TrimEnd("\") -eq $Dir) "same install folder ($($reg.InstallLocation))"
        Check (-not (Test-Path $stale)) "files of the previous version removed"
        Test-InstalledApp $Dir $v2

        Write-Host "`n== downgrade to $v1 must be refused"
        $rc = Invoke-Setup $Setup @()
        Check ($rc -ne 0) "older setup refused (exit code $rc)"
        Check ((Get-Installed).DisplayVersion -eq $v2) "still version $v2"

        Write-Host "`n== reinstall $v2 (repair) with the optional Explorer integration"
        $rc = Invoke-Setup $UpgradeSetup @("/MERGETASKS=`"openwith`"")
        Check ($rc -eq 0) "same-version setup exit code 0 (got $rc)"
        Check ((Get-OurUninstallEntries).Count -eq 1) "still one entry"
        Check (Test-Path -LiteralPath $OpenWithKey) "'Open with Untitled 3000' context menu entry"
    }

    Write-Host "`n== file associations (task on by default, then ticked / unticked on updates)"
    Test-Associations $true $true "after the install: task on by default"
    $rc = Invoke-Setup $Setup @("/MERGETASKS=`"!associations`"")
    Check ($rc -eq 0) "update with the task unticked: exit code 0 (got $rc)"
    Test-Associations $false $false "task unticked, 'openwith' not ticked either"
    $rc = Invoke-Setup $Setup @("/MERGETASKS=`"openwith,!associations`"")
    Check ($rc -eq 0) "openwith alone: exit code 0 (got $rc)"
    Test-Associations $false $true "'openwith' alone"
    Check (Test-Path -LiteralPath $OpenWithKey) "'Open with Untitled 3000' context menu entry (openwith alone)"
    $rc = Invoke-Setup $Setup @("/MERGETASKS=`"associations,!openwith`"")
    Check ($rc -eq 0) "associations alone: exit code 0 (got $rc)"
    Test-Associations $true $true "'associations' alone"
    $rc = Invoke-Setup $Setup @("/MERGETASKS=`"associations,openwith`"")
    Check ($rc -eq 0) "both tasks: exit code 0 (got $rc)"
    Test-Associations $true $true "both tasks"

    Write-Host "`n== a running editor blocks the setup (AppMutex)"
    $saved = $env:U3K_HOME
    $env:U3K_HOME = Join-Path $Work "home-running"  # inherited by the editor started below
    $running = Start-Process -FilePath (Join-Path $Dir "untitled3000.exe") -PassThru
    $env:U3K_HOME = $saved
    Start-Sleep -Seconds 3
    $rc = Invoke-Setup $Setup @("/ALLOWDOWNGRADE")
    Check ($rc -ne 0) "setup refused while the editor runs (exit code $rc)"
    Stop-Process -Id $running.Id -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
} finally {
    Write-Host "`n== uninstall"
    $reg = Get-Installed
    if ($reg) {
        $uninstaller = $reg.UninstallString.Trim('"')
        Start-Process -FilePath $uninstaller -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART") -Wait | Out-Null
        # the uninstaller re-launches itself from %TEMP%: wait until it has finished
        $deadline = (Get-Date).AddSeconds(90)
        while ((Get-Installed) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
        while ((Test-Path (Join-Path $Dir "untitled3000.exe")) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
    }
    Check (-not (Get-Installed)) "uninstall entry removed"
    Check (-not (Test-Path $StartMenuLink)) "Start menu shortcut removed"
    Check (-not (Test-Path -LiteralPath $OpenWithKey)) "context menu entry removed"
    Check (-not (Test-Path -LiteralPath $AppsKey)) "Applications\untitled3000.exe removed"
    Check (-not (Test-Path -LiteralPath $ProgIdKey)) "file association ProgId removed"
    Check (-not (Test-Path -LiteralPath "HKCU:\Software\Untitled3000")) "Capabilities key removed"
    Check ($null -eq (Get-RegValue $RegisteredAppsKey "Untitled3000")) "RegisteredApplications value removed"
    $leftOver = @($AssocOffered | Where-Object { Test-HasValue "HKCU:\Software\Classes\$_\OpenWithProgids" $AssocProgId })
    Check ($leftOver.Count -eq 0) "no OpenWithProgids value left ($($leftOver -join ' '))"
    Check (Test-Path -LiteralPath $RegisteredAppsKey) "shared RegisteredApplications key kept"
    Check (-not (Test-Path (Join-Path $Dir "untitled3000.exe"))) "program files removed"
    Check (-not (Test-Path (Join-Path $Dir "bin\u3k.cmd"))) "u3k launcher removed"
    Check (-not (Test-UserPathHas (Join-Path $Dir "bin"))) "bin folder removed from the user PATH"
    $userDataAfter = if (Test-Path $UserData) { (Get-ChildItem -Recurse -Force $UserData | Measure-Object).Count } else { -1 }
    Check ($userDataAfter -eq $userDataBefore) "user data folder %APPDATA%\Untitled3000 untouched"
    Remove-Item -Recurse -Force $Work -ErrorAction SilentlyContinue
}

Write-Host ""
if ($failures.Count -gt 0) {
    Write-Host "SMOKE TEST FAILED ($($failures.Count)):" -ForegroundColor Red
    $failures | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
    exit 1
}
Write-Host "SMOKE TEST PASSED" -ForegroundColor Green
