<#
.SYNOPSIS
  Sign files with the code-signing certificate of an open SimplySign session (signtool),
  with an RFC 3161 timestamp, and verify the result.

.DESCRIPTION
      pwsh -File packaging\windows\sign_files.ps1 -Thumbprint <SHA-1> -Files a.exe[, b.exe]

  The certificate must be in Cert:\CurrentUser\My (packaging\windows\simplysign.ps1 -Action
  Open puts it there). Every file is signed SHA-256 with a timestamp, so the signature stays
  valid after the certificate expires; a timestamp server that fails is retried, then the
  next one is tried. Each file is then checked with `signtool verify /pa` and must carry a
  valid signature of exactly this certificate. Inno Setup calls this script for the setup
  and its uninstaller (ISCC /S, see build_windows.ps1).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Thumbprint,
    [Parameter(Mandatory = $true)][string[]]$Files,
    [string]$Description = "Untitled 3000",
    [string]$Url = "https://github.com/mstaniszczak/untitled3000"
)

$ErrorActionPreference = "Stop"
$Thumbprint = ($Thumbprint -replace "[^0-9A-Fa-f]", "").ToUpperInvariant()
$TimestampServers = @("http://time.certum.pl", "http://timestamp.sectigo.com", "http://timestamp.digicert.com")

function Find-SignTool {
    if ($env:U3K_SIGNTOOL -and (Test-Path $env:U3K_SIGNTOOL)) { return $env:U3K_SIGNTOOL }
    $onPath = Get-Command signtool.exe -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    $kits = Join-Path ${env:ProgramFiles(x86)} "Windows Kits\10\bin"
    $found = Get-ChildItem -Path $kits -Filter signtool.exe -Recurse -ErrorAction SilentlyContinue |
        Where-Object { $_.Directory.Name -eq "x64" } |
        Sort-Object { $v = [version]"0.0"; [void][version]::TryParse($_.Directory.Parent.Name, [ref]$v); $v } -Descending |
        Select-Object -First 1
    if ($found) { return $found.FullName }
    throw "signtool.exe not found (Windows SDK); set U3K_SIGNTOOL"
}

$cert = Get-ChildItem Cert:\CurrentUser\My -ErrorAction SilentlyContinue |
    Where-Object { $_.Thumbprint.ToUpperInvariant() -eq $Thumbprint } | Select-Object -First 1
if (-not $cert) { throw "certificate $Thumbprint is not in Cert:\CurrentUser\My: is the SimplySign session open?" }
$signtool = Find-SignTool

foreach ($file in $Files) {
    $path = (Resolve-Path $file).Path
    $signed = $false
    foreach ($server in $TimestampServers) {
        for ($try = 1; $try -le 3 -and -not $signed; $try++) {
            & $signtool sign /sha1 $Thumbprint /fd sha256 /tr $server /td sha256 /d $Description /du $Url $path | Out-Host
            if ($LASTEXITCODE -eq 0) { $signed = $true }
            else {
                Write-Host "::warning::signtool failed for $(Split-Path -Leaf $path) with $server (try $try, exit $LASTEXITCODE)"
                Start-Sleep -Seconds (5 * $try)
            }
        }
        if ($signed) { break }
    }
    if (-not $signed) { throw "could not sign $path" }
    & $signtool verify /pa /q $path | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "signtool verify failed for $path" }
    $sig = Get-AuthenticodeSignature $path
    if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Thumbprint.ToUpperInvariant() -ne $Thumbprint -or -not $sig.TimeStamperCertificate) {
        throw "unexpected signature on ${path}: $($sig.Status), signer $($sig.SignerCertificate.Thumbprint), timestamp $([bool]$sig.TimeStamperCertificate)"
    }
    Write-Host "signed: $(Split-Path -Leaf $path) ($($sig.SignerCertificate.Subject))"
}
