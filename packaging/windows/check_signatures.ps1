<#
.SYNOPSIS
  Check that the Windows release packages are signed with the expected certificate.

.DESCRIPTION
      pwsh -File packaging\windows\check_signatures.ps1 -Thumbprint <SHA-1> `
          -Setup dist\untitled3000-X.Y.Z-win-x64-setup.exe -Zip dist\untitled3000-X.Y.Z-win-x64-portable.zip

  The setup and the untitled3000.exe inside the portable zip must carry a valid,
  timestamped Authenticode signature of exactly this certificate. Runs after the session is
  closed: it needs no access to the key.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Thumbprint,
    [Parameter(Mandatory = $true)][string]$Setup,
    [Parameter(Mandatory = $true)][string]$Zip
)

$ErrorActionPreference = "Stop"
$Thumbprint = ($Thumbprint -replace "[^0-9A-Fa-f]", "").ToUpperInvariant()

function Test-Signed([string]$Path) {
    $sig = Get-AuthenticodeSignature $Path
    $ok = $sig.Status -eq "Valid" -and $sig.SignerCertificate.Thumbprint.ToUpperInvariant() -eq $Thumbprint -and $sig.TimeStamperCertificate
    $state = if ($ok) { "ok  " } else { "FAIL" }
    Write-Host "$state $(Split-Path -Leaf $Path): $($sig.Status), $($sig.SignerCertificate.Subject), timestamp: $([bool]$sig.TimeStamperCertificate)"
    return [bool]$ok
}

$work = Join-Path $env:RUNNER_TEMP ("u3k-sigcheck-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force $work | Out-Null
try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [System.IO.Compression.ZipFile]::OpenRead((Resolve-Path $Zip).Path)
    try {
        $entry = $archive.Entries | Where-Object { ($_.FullName -replace "\\", "/") -eq "Untitled 3000/untitled3000.exe" } | Select-Object -First 1
        if (-not $entry) { throw "untitled3000.exe not found in $Zip" }
        $exe = Join-Path $work "untitled3000.exe"
        [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $exe)
    } finally { $archive.Dispose() }
    $results = @((Test-Signed (Resolve-Path $Setup).Path), (Test-Signed $exe))
    if ($results -contains $false) { throw "a Windows package is not signed with certificate $Thumbprint" }
} finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
