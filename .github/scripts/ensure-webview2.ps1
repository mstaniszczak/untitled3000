# Make sure the Edge WebView2 runtime is installed on a Windows runner (the documentation
# viewer, the Markdown preview and the terminal need it): the runner images ship it; when one
# does not, the Evergreen runtime is installed with Microsoft's signed bootstrapper.
# Used by .github/workflows/tests.yml; release.yml keeps the same check inline (twice), as it also
# builds older refs (dry runs), which have no copy of this script (tests/test_workflows.py
# keeps the two the same).
$ErrorActionPreference = "Stop"
$client = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
function Get-WebView2 {
    foreach ($key in @("HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\$client",
                       "HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\$client",
                       "HKCU:\Software\Microsoft\EdgeUpdate\Clients\$client")) {
        if (Test-Path $key) {
            $pv = (Get-ItemProperty $key -ErrorAction SilentlyContinue).pv
            if ($pv -and $pv -ne "0.0.0.0") { return $pv }
        }
    }
    return $null
}
$pv = Get-WebView2
if (-not $pv) {
    Write-Host "WebView2 runtime missing: installing the Evergreen runtime (Microsoft's bootstrapper)"
    $setup = Join-Path $env:RUNNER_TEMP "MicrosoftEdgeWebview2Setup.exe"
    Invoke-WebRequest -Uri "https://go.microsoft.com/fwlink/p/?LinkId=2124703" -OutFile $setup
    $sig = Get-AuthenticodeSignature $setup
    if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch "O=Microsoft Corporation") {
        throw "unexpected signature on the WebView2 bootstrapper: $($sig.Status) $($sig.SignerCertificate.Subject)"
    }
    $p = Start-Process -FilePath $setup -ArgumentList @("/silent", "/install") -PassThru -Wait
    if ($p.ExitCode -ne 0) { throw "WebView2 setup failed ($($p.ExitCode))" }
    $pv = Get-WebView2
    if (-not $pv) { throw "WebView2 runtime still missing" }
}
Write-Host "Edge WebView2 runtime $pv"
