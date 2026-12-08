<#
.SYNOPSIS
  Install SimplySign Desktop, open a Certum SimplySign session with the one-time code the
  maintainer types for this run, close it.

.DESCRIPTION
  Certum keeps the code-signing key in its cloud. SimplySign Desktop shows the certificate
  in Cert:\CurrentUser\My (a virtual smart card) once a session is open; opening one means
  typing the account name and a one-time code from the SimplySign phone app into the app's
  login dialog. There is no command-line or API login, so this script drives the dialog.

  The code is NOT generated here: the TOTP seed never leaves the maintainer's phone. The
  script waits for the maintainer to hand the current code to this run through the variable
  SIGN_CODE of the GitHub environment "code-signing" (written by tools/sign_code.py with his
  own gh login; read here with SIGN_MAILBOX_TOKEN, a fine-grained token that can only read
  that repository's environments). The value is "<run id>.<n>:<code>": a code for another
  run, or one not newer than the last used, is ignored; so is a code written more than
  -FreshSeconds ago by GitHub's clock (it may have expired: never spend a login on it). The
  code is masked in the log at once.

  At most -MaxLogins logins: repeated wrong codes lock the Certum account.

  -Action Install  install SimplySign Desktop (pinned MSI, SHA-256 and publisher checked)
                   and set its options
  -Action Open     start it, wait for the code, log in, wait for the certificate
  -Action Close    stop SimplySign Desktop (the session ends with it)

  The dialog handling (window choice, modal dismissal, pasting into the Qt fields, the
  registry options) is adapted from scripts/Connect-SimplySign.ps1 of
  https://github.com/FrodeHus/elevate, which generates the code from a stored seed instead.
  Those parts: Copyright (c) 2026 Frode Hus, MIT License:

    Permission is hereby granted, free of charge, to any person obtaining a copy of this
    software and associated documentation files (the "Software"), to deal in the Software
    without restriction, including without limitation the rights to use, copy, modify,
    merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
    permit persons to whom the Software is furnished to do so, subject to the following
    conditions:

    The above copyright notice and this permission notice shall be included in all copies
    or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
    INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
    PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
    HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF
    CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE
    OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

.PARAMETER Thumbprint
  SHA-1 thumbprint of the code-signing certificate (not secret; CERTUM_CERT_SHA1).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet("Install", "Open", "Close")][string]$Action,
    [string]$Thumbprint = $env:CERTUM_CERT_SHA1,
    [string]$UserName = $env:CERTUM_USERNAME,
    [string]$MailboxToken = $env:SIGN_MAILBOX_TOKEN,
    [string]$Repository = $env:GITHUB_REPOSITORY,
    [string]$RunId = $env:GITHUB_RUN_ID,
    [string]$Environment = "code-signing",
    [int]$WaitMinutes = 20,
    [int]$MaxLogins = 2,
    [int]$FreshSeconds = 15
)

$ErrorActionPreference = "Stop"

# SimplySign Desktop: pinned; a new version needs its URL, SHA-256 and a signed dry run.
$InstallerUrl = "https://files.certum.eu/software/SimplySignDesktop/Windows/9.4.3.90/SimplySignDesktop-9.4.3.90-64-bit-en.msi"
$InstallerSha256 = "ce2b38ef0124a574bc08e5558726099caac79a7c58b8d3d712f629371fe1bcb7"
$InstallerPublisher = "O=Asseco Data Systems S.A."
$AppExe = Join-Path $env:ProgramFiles "Certum\SimplySign Desktop\SimplySignDesktop.exe"

# --- Close -----------------------------------------------------------------------------------
if ($Action -eq "Close") {
    Get-Process -Name SimplySignDesktop -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Write-Host "SimplySign Desktop stopped"
    exit 0
}

# --- Install ---------------------------------------------------------------------------------
if ($Action -eq "Install") {
    if (-not (Test-Path $AppExe)) {
        $msi = Join-Path $env:RUNNER_TEMP "SimplySignDesktop.msi"
        $log = Join-Path $env:RUNNER_TEMP "SimplySignDesktop-install.log"
        Write-Host "Downloading SimplySign Desktop"
        Invoke-WebRequest -Uri $InstallerUrl -OutFile $msi -UseBasicParsing
        $sha = (Get-FileHash -Algorithm SHA256 $msi).Hash.ToLowerInvariant()
        if ($sha -ne $InstallerSha256) { throw "SimplySign Desktop MSI has SHA-256 $sha, expected $InstallerSha256" }
        $sig = Get-AuthenticodeSignature $msi
        if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch [regex]::Escape($InstallerPublisher)) {
            throw "unexpected signature on the SimplySign Desktop MSI: $($sig.Status) $($sig.SignerCertificate.Subject)"
        }
        Write-Host "Installing SimplySign Desktop"
        $install = Start-Process msiexec.exe -Wait -PassThru -ArgumentList @(
            "/i", "`"$msi`"", "/quiet", "/norestart", "/l*v", "`"$log`"", "ALLUSERS=1", "REBOOT=ReallySuppress")
        if ($install.ExitCode -notin @(0, 3010) -or -not (Test-Path $AppExe)) {
            if (Test-Path $log) { Get-Content $log -Tail 40 | Out-Host }
            throw "SimplySign Desktop did not install (msiexec exit code $($install.ExitCode))"
        }
        Remove-Item $msi -ErrorAction SilentlyContinue
    }
    # Show the login dialog on start, keep the PIN in the CSP for the session (signtool never
    # prompts), forget it on disconnect, no autostart, English UI.
    $registry = "HKCU:\Software\Certum\SimplySign"
    New-Item -Path $registry -Force | Out-Null
    $options = @{
        ShowLoginDialogOnStart = 1; ShowLoginDialogOnAppRequest = 1; RememberLastUserName = 1
        Autostart = 0; UnregisterCertificatesOnDisconnect = 0; RememberPINinCSP = 1
        ForgetPINinCSPonDisconnect = 1; LangID = 9
    }
    foreach ($entry in $options.GetEnumerator()) {
        New-ItemProperty -Path $registry -Name $entry.Key -PropertyType DWord -Value $entry.Value -Force | Out-Null
    }
    Write-Host "SimplySign Desktop ready: $AppExe"
    exit 0
}

# --- Open ------------------------------------------------------------------------------------
foreach ($required in @("Thumbprint", "UserName", "MailboxToken", "Repository", "RunId")) {
    if ([string]::IsNullOrWhiteSpace((Get-Variable $required -ValueOnly))) {
        throw "$required is missing (secrets / variables of the '$Environment' environment, see docs/dev/packaging.md 'Code signing')"
    }
}
if (-not (Test-Path $AppExe)) { throw "SimplySign Desktop is not installed (-Action Install first)" }
$Thumbprint = ($Thumbprint -replace "[^0-9A-Fa-f]", "").ToUpperInvariant()
Write-Host "::add-mask::$UserName"

function Get-SigningCertificate {
    Get-ChildItem Cert:\CurrentUser\My -ErrorAction SilentlyContinue |
        Where-Object { $_.Thumbprint.ToUpperInvariant() -eq $Thumbprint } | Select-Object -First 1
}

$VariableUrl = "https://api.github.com/repos/$Repository/environments/$Environment/variables/SIGN_CODE"
$Headers = @{
    Authorization = "Bearer $MailboxToken"
    Accept = "application/vnd.github+json"
    "X-GitHub-Api-Version" = "2022-11-28"
}
$script:LastSequence = 0

# The token must read this environment's variables: CERTUM_CERT_SHA1 is one of them. A wrong
# permission otherwise looks like "no code yet" for 20 minutes.
try {
    $probe = "https://api.github.com/repos/$Repository/environments/$Environment/variables/CERTUM_CERT_SHA1"
    Invoke-WebRequest -Uri $probe -Headers $Headers -Method Get -UseBasicParsing | Out-Null
} catch {
    $status = "$($_.Exception.Response.StatusCode.value__)"
    throw "SIGN_MAILBOX_TOKEN cannot read the variables of the '$Environment' environment (HTTP $status): see docs/dev/packaging.md 'Code signing' for its permissions"
}

# The next fresh code for this run, newer than the last one used: @{ Sequence; Code };
# $null when the certificate appeared meanwhile (a late success of the previous login).
function Wait-Code {
    $deadline = (Get-Date).AddMinutes($WaitMinutes)
    $lastError = ""
    $lastStale = 0
    while ((Get-Date) -lt $deadline) {
        if (Get-SigningCertificate) { return $null }
        $raw = $null
        try {
            $raw = Invoke-WebRequest -Uri $VariableUrl -Headers $Headers -Method Get -UseBasicParsing
            $lastError = ""
        } catch {
            $status = "$($_.Exception.Response.StatusCode.value__)"
            # 404: no code yet; anything else is shown once (wrong token / permission / network)
            if ($status -ne "404" -and $status -ne $lastError) {
                Write-Host "::warning::reading SIGN_CODE failed (HTTP $status): check SIGN_MAILBOX_TOKEN"
                $lastError = $status
            }
        }
        # read as text: ConvertFrom-Json would turn the timestamp into a local DateTime
        if ($raw -and $raw.Content -match '"value"\s*:\s*"(\d+)\.(\d+):(\d{6,8})"' -and $Matches[1] -eq $RunId) {
            $sequence = [int]$Matches[2]
            $code = $Matches[3]
            Write-Host "::add-mask::$code"
            if ($sequence -gt $script:LastSequence -and $raw.Content -match '"updated_at"\s*:\s*"([^"]+)"') {
                # age by GitHub's own clock: the response's Date against the variable's updated_at
                $updated = [DateTimeOffset]::Parse($Matches[1], [Globalization.CultureInfo]::InvariantCulture)
                $now = [DateTimeOffset]::Parse(@($raw.Headers["Date"])[0], [Globalization.CultureInfo]::InvariantCulture)
                $age = ($now - $updated).TotalSeconds
                if ($age -le $FreshSeconds) {
                    $script:LastSequence = $sequence
                    Write-Host "code $sequence received ($([int]$age) s old)"
                    return @{ Sequence = $sequence; Code = $code }
                }
                if ($sequence -ne $lastStale) {
                    Write-Host "::warning title=SimplySign::code $sequence is $([int]$age) s old: not used (it may have expired); send a new one"
                    $lastStale = $sequence
                }
            }
        }
        Start-Sleep -Seconds 2
    }
    throw "no fresh code within $WaitMinutes minutes"
}

Add-Type @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class SimplySignWin32
{
    public delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc callback, IntPtr lParam);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT rect);
    public static List<IntPtr> VisibleWindows(uint pid)
    {
        var found = new List<IntPtr>();
        EnumWindows((h, l) => { uint p; GetWindowThreadProcessId(h, out p); if (p == pid && IsWindowVisible(h)) found.Add(h); return true; }, IntPtr.Zero);
        return found;
    }
    public static long Area(IntPtr h) { RECT r; GetWindowRect(h, out r); return (long)(r.Right - r.Left) * (r.Bottom - r.Top); }
}
"@

$existing = Get-SigningCertificate
if ($existing) { Write-Host "SimplySign session already open: $($existing.Subject)"; exit 0 }

Get-Process -Name SimplySignDesktop -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Write-Host "Starting SimplySign Desktop"
$process = Start-Process -FilePath $AppExe -PassThru
$shell = New-Object -ComObject WScript.Shell

function Get-AppWindows { @([SimplySignWin32]::VisibleWindows([uint32]$process.Id)) }

function Set-Focus([IntPtr]$Handle) {
    for ($i = 0; $i -lt 12; $i++) {
        [SimplySignWin32]::SetForegroundWindow($Handle) | Out-Null
        Start-Sleep -Milliseconds 300
        if ([SimplySignWin32]::GetForegroundWindow() -eq $Handle) { return $true }
    }
    return $false
}

# SendKeys drops characters in Qt fields now and then; a paste is atomic.
function Send-Text([string]$Text) {
    Set-Clipboard -Value $Text
    $shell.SendKeys("^a"); Start-Sleep -Milliseconds 120
    $shell.SendKeys("{DEL}"); Start-Sleep -Milliseconds 120
    $shell.SendKeys("^v"); Start-Sleep -Milliseconds 250
    Set-Clipboard -Value " "
}

# All windows of the app share one title; the login dialog is the largest. Any other visible
# window is a modal: the "new version" prompt (Yes / No — never Yes, that starts a download)
# or "invalid user name or token" (OK). "No" is tried before Enter, so Enter only ever
# reaches an OK-only box.
function Close-Modals([IntPtr]$Login) {
    $closed = $false
    foreach ($modal in (Get-AppWindows | Where-Object { $_ -ne $Login })) {
        foreach ($keys in @("%n", "{TAB} ", "{ENTER}")) {
            # never send keys to whatever else is in front (the login dialog: a stray Enter
            # would be a login with an empty code)
            if (-not (Set-Focus $modal)) { continue }
            $shell.SendKeys($keys); Start-Sleep -Milliseconds 800
            if (-not (Get-AppWindows | Where-Object { $_ -eq $modal })) { $closed = $true; break }
        }
    }
    $closed
}

$windows = @()
for ($i = 0; $i -lt 30 -and $windows.Count -eq 0; $i++) {
    Start-Sleep -Seconds 1
    $process.Refresh()
    if ($process.HasExited) { throw "SimplySign Desktop exited during startup (code $($process.ExitCode))" }
    $windows = Get-AppWindows
}
if ($windows.Count -eq 0) { throw "SimplySign Desktop showed no login dialog within 30 seconds" }
$login = $windows | Sort-Object { [SimplySignWin32]::Area($_) } -Descending | Select-Object -First 1
# the version check raises its prompt asynchronously: clear it before typing
for ($i = 0; $i -lt 5; $i++) { Close-Modals $login | Out-Null; Start-Sleep -Seconds 1 }

Write-Host "::notice title=SimplySign::Waiting for the one-time code: run 'uv run python tools/sign_code.py --run $RunId' on your machine"
for ($attempt = 1; $attempt -le $MaxLogins; $attempt++) {
    $received = Wait-Code
    if ($null -eq $received) { break }
    Close-Modals $login | Out-Null
    if (-not (Set-Focus $login)) { throw "could not focus the SimplySign login dialog" }
    Start-Sleep -Milliseconds 300
    if ($attempt -eq 1) {
        Send-Text $UserName
        $shell.SendKeys("{TAB}"); Start-Sleep -Milliseconds 200
    }
    # after a rejection the dialog keeps the account name and focuses the empty code field
    Send-Text $received.Code
    $shell.SendKeys("{ENTER}")
    $received = $null
    Write-Host "login $attempt of $MaxLogins sent"
    for ($elapsed = 0; $elapsed -lt 60; $elapsed += 3) {
        Start-Sleep -Seconds 3
        $certificate = Get-SigningCertificate
        if ($certificate) {
            Write-Host "SimplySign session open: $($certificate.Subject), valid until $($certificate.NotAfter.ToString('u'))"
            exit 0
        }
        if (Get-AppWindows | Where-Object { $_ -ne $login }) {
            Write-Host "::warning title=SimplySign::login $attempt refused (wrong or expired code?)"
            break
        }
    }
}
$certificate = Get-SigningCertificate
if ($certificate) {
    Write-Host "SimplySign session open: $($certificate.Subject), valid until $($certificate.NotAfter.ToString('u'))"
    exit 0
}
throw "no SimplySign session after $MaxLogins logins (certificate $Thumbprint not in Cert:\CurrentUser\My); stopping here so the account is not locked"
