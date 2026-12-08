<#
.SYNOPSIS
  Build Untitled 3000 for Windows x64: PyInstaller app -> portable zip + Inno Setup installer.

.DESCRIPTION
  Run from anywhere (Windows PowerShell 5.1 or PowerShell 7):

      powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1

  Steps: uv sync (locked, incl. the dev group with PyInstaller) -> PyInstaller onedir
  (build\pyinstaller\dist\untitled3000) -> the bundled tools (ruff, basedpyright + Node.js,
  a standalone Python, ripgrep, uv, MinGit: packaging\bundle_tools.py, downloads cached in
  build\tools-cache) into _internal\tools -> a quick self-test of the built exe -> portable
  zip -> ISCC. Artefacts land in dist\:
      untitled3000-<version>-win-x64-setup.exe
      untitled3000-<version>-win-x64-portable.zip

  The version comes from pyproject.toml (packaging\versions.py). Inno Setup 6 is found via
  -Iscc, the U3K_ISCC environment variable, PATH, the per-user / per-machine install
  locations or the uninstall registry entry.

.PARAMETER Iscc
  Full path of ISCC.exe (optional).

.PARAMETER SkipInstaller
  Build the app and the zip only.

.PARAMETER SkipSelfTest
  Do not start the built exe (it is started hidden with a temporary U3K_HOME otherwise).
  The self-test fails the build when the exe's --bench-startup reports a first idle later
  than U3K_STARTUP_LIMIT_MS (default 4500 ms: three times the 1.5 s budget, for a cold,
  freshly built app on a CI runner).

.PARAMETER NoTools
  Leave the bundled tools out (a quick test build: the editor then needs ruff, basedpyright,
  Python, rg and git from the system, like a source checkout).

.PARAMETER AppOnly
  Stop after the self-test: the app folder (build\pyinstaller\dist\untitled3000) is the
  result. The release workflow builds it in one job and packages (and signs) it in another.

.PARAMETER FromApp
  Package an app folder built before (by -AppOnly): no uv sync, PyInstaller, tools or
  self-test; only the portable zip and the installer, from that folder. The version is read
  with `uv run --no-project` (no project environment needed).

.PARAMETER Version
  With -FromApp: the version (semver) and the Windows file version (-VersionQuad), so no
  Python runs at all (the release workflow passes the check job's outputs while signing).

.PARAMETER SignThumbprint
  SHA-1 thumbprint of a code-signing certificate in Cert:\CurrentUser\My (an open
  SimplySign session, packaging\windows\simplysign.ps1): untitled3000.exe is signed before
  the zip and the installer are made, and Inno Setup signs the setup and its uninstaller
  (packaging\windows\sign_files.ps1). Without it nothing is signed.
#>
[CmdletBinding()]
param(
    [string]$Iscc = "",
    [switch]$SkipInstaller,
    [switch]$SkipSelfTest,
    [switch]$NoTools,
    [switch]$AppOnly,
    [string]$FromApp = "",
    [string]$Version = "",
    [string]$VersionQuad = "",
    [string]$SignThumbprint = ""
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$StartupLimitMs = if ($env:U3K_STARTUP_LIMIT_MS) { [int]$env:U3K_STARTUP_LIMIT_MS } else { 4500 }
Set-Location $Root

function Write-Step([string]$Text) {
    Write-Host ""
    Write-Host "==> $Text" -ForegroundColor Cyan
}

function Invoke-Native([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Exe failed with exit code $LASTEXITCODE"
    }
}

function Find-Iscc([string]$Explicit) {
    $candidates = @()
    if ($Explicit) { $candidates += $Explicit }
    if ($env:U3K_ISCC) { $candidates += $env:U3K_ISCC }
    $onPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($onPath) { $candidates += $onPath.Source }
    $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} "Inno Setup 6\ISCC.exe") }
    $candidates += (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    foreach ($hive in @("HKCU:", "HKLM:")) {
        foreach ($view in @("SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")) {
            $key = Join-Path $hive (Join-Path $view "Inno Setup 6_is1")
            if (Test-Path $key) {
                $loc = (Get-ItemProperty $key -ErrorAction SilentlyContinue).InstallLocation
                if ($loc) { $candidates += (Join-Path $loc "ISCC.exe") }
            }
        }
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c -PathType Leaf)) { return (Resolve-Path $c).Path }
    }
    return $null
}

# --- version -------------------------------------------------------------------------------
$uv = (Get-Command uv -ErrorAction SilentlyContinue)
if (-not $uv) { throw "uv not found on PATH (https://docs.astral.sh/uv/)" }
if ($AppOnly -and $FromApp) { throw "-AppOnly and -FromApp exclude each other" }

if ($FromApp) {
    if (-not $Version) { $Version = (& uv run --no-project python packaging\versions.py semver).Trim() }
    if (-not $VersionQuad) { $VersionQuad = (& uv run --no-project python packaging\versions.py windows).Trim() }
} else {
    Write-Step "Syncing the environment (uv sync --locked)"
    Invoke-Native "uv" @("sync", "--locked")
    $Version = (& uv run --no-sync python packaging\versions.py semver).Trim()
    $VersionQuad = (& uv run --no-sync python packaging\versions.py windows).Trim()
}
if (-not $Version) { throw "could not read the version" }
Write-Host "version $Version ($VersionQuad)"

$Dist = Join-Path $Root "dist"
$Work = Join-Path $Root "build\pyinstaller"
$AppDir = if ($FromApp) { (Resolve-Path $FromApp).Path } else { Join-Path $Work "dist\untitled3000" }
$Exe = Join-Path $AppDir "untitled3000.exe"
$SignScript = Join-Path $PSScriptRoot "windows\sign_files.ps1"
# certutil prints the thumbprint with spaces: keep the hex digits only
$SignThumbprint = ($SignThumbprint -replace "[^0-9A-Fa-f]", "").ToUpperInvariant()
New-Item -ItemType Directory -Force $Dist | Out-Null
if ($FromApp -and -not (Test-Path $Exe)) { throw "no untitled3000.exe in $AppDir" }

# --- PyInstaller ---------------------------------------------------------------------------
if (-not $FromApp) {
    Write-Step "PyInstaller"
    Invoke-Native "uv" @("run", "--no-sync", "pyinstaller", "--noconfirm", "--clean", "--log-level", "WARN",
        "--distpath", (Join-Path $Work "dist"), "--workpath", (Join-Path $Work "work"),
        "packaging\untitled3000.spec")
    if (-not (Test-Path $Exe)) { throw "PyInstaller did not produce $Exe" }
}

# --- bundled tools -------------------------------------------------------------------------
if (-not $NoTools -and -not $FromApp) {
    Write-Step "Bundled tools (ruff, basedpyright, Node.js, Python, ripgrep, uv, MinGit)"
    $sizeBefore = (Get-ChildItem -Recurse -File $AppDir | Measure-Object -Sum Length).Sum
    Invoke-Native "uv" @("run", "--no-sync", "python", "packaging\bundle_tools.py",
        (Join-Path $AppDir "_internal\tools"), "--cache", (Join-Path $Root "build\tools-cache"))
    $sizeAfter = (Get-ChildItem -Recurse -File $AppDir | Measure-Object -Sum Length).Sum
    Write-Host ("app folder {0:N1} MB -> {1:N1} MB with the tools" -f ($sizeBefore / 1MB), ($sizeAfter / 1MB))
}

# --- self-test -----------------------------------------------------------------------------
if (-not $SkipSelfTest -and -not $FromApp) {
    Write-Step "Self-test: start the built exe with a temporary U3K_HOME"
    $home3k = Join-Path ([System.IO.Path]::GetTempPath()) ("u3k-build-selftest-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force $home3k | Out-Null
    $saved = $env:U3K_HOME
    try {
        $env:U3K_HOME = $home3k
        $out = & $Exe --bench-startup | Out-String
        if ($out -notmatch "startup_to_idle_ms (\d+)") { throw "the built exe did not start: $out" }
        $ms = [int]$Matches[1]
        if ($ms -gt $StartupLimitMs) {
            throw "the built exe took $ms ms to its first idle (limit $StartupLimitMs ms, U3K_STARTUP_LIMIT_MS)"
        }
        Write-Host "started in $ms ms (limit $StartupLimitMs ms)"
    } finally {
        $env:U3K_HOME = $saved
        Remove-Item -Recurse -Force $home3k -ErrorAction SilentlyContinue
    }
}

if ($AppOnly) {
    Write-Step "Done (app folder only)"
    Write-Host $AppDir
    exit 0
}

# --- signature of the app ------------------------------------------------------------------
if ($SignThumbprint) {
    Write-Step "Signing untitled3000.exe"
    & $SignScript -Thumbprint $SignThumbprint -Files @($Exe)
}

# --- portable zip --------------------------------------------------------------------------
Write-Step "Portable zip"
$Zip = Join-Path $Dist "untitled3000-$Version-win-x64-portable.zip"
if (Test-Path $Zip) { Remove-Item $Zip }
# the zip holds one folder "Untitled 3000" (exe + _internal)
$Stage = Join-Path $Work "zip"
if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force $Stage | Out-Null
Copy-Item -Recurse $AppDir (Join-Path $Stage "Untitled 3000")
Add-Type -AssemblyName System.IO.Compression.FileSystem
[System.IO.Compression.ZipFile]::CreateFromDirectory($Stage, $Zip, [System.IO.Compression.CompressionLevel]::Optimal, $false)
Remove-Item -Recurse -Force $Stage
Write-Host $Zip

# --- installer -----------------------------------------------------------------------------
if (-not $SkipInstaller) {
    Write-Step "Inno Setup"
    $isccExe = Find-Iscc $Iscc
    if (-not $isccExe) {
        throw "ISCC.exe (Inno Setup 6) not found: install it (winget install JRSoftware.InnoSetup --scope user) or pass -Iscc / set U3K_ISCC"
    }
    Write-Host "using $isccExe"
    $base = "untitled3000-$Version-win-x64-setup"
    $isccArgs = @("/Q",
        "/DAppVersion=$Version", "/DAppVersionQuad=$VersionQuad",
        "/DSourceDir=$AppDir", "/DOutputDir=$Dist", "/DOutputBaseFilename=$base")
    if ($SignThumbprint) {
        # Inno Setup signs the setup and the uninstaller it embeds ($q = a quote, $f = the quoted file)
        $pwsh = (Get-Process -Id $PID).Path
        $isccArgs += @("/DSignSetup",
            "/Su3ksign=`$q$pwsh`$q -NoProfile -File `$q$SignScript`$q -Thumbprint $SignThumbprint -Files `$f")
    }
    Invoke-Native $isccExe ($isccArgs + @("packaging\windows\untitled3000.iss"))
    Write-Host (Join-Path $Dist "$base.exe")
}

Write-Step "Done"
Get-ChildItem $Dist -Filter "untitled3000-$Version-win-x64*" | ForEach-Object {
    "{0,-55} {1,8:N1} MB" -f $_.Name, ($_.Length / 1MB)
}
