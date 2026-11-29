<#
.SYNOPSIS
    Installs (or updates, or uninstalls) DriveRecover on Windows 10/11.

.DESCRIPTION
    Downloads the latest DriveRecover-Setup.exe from GitHub Releases - the same installer
    that GitHub builds and tests on Windows before every release - checks it against the
    SHA-256 that GitHub publishes, installs it for the current user (no admin needed) and
    opens DriveRecover. Running it again updates to the latest version.

.EXAMPLE
    irm https://raw.githubusercontent.com/unknownleaves/driverecover/main/install.ps1 | iex

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoDesktopShortcut
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
#>
param(
    [switch]$NoDesktopShortcut,
    [switch]$NoLaunch,
    [switch]$Uninstall
)

function Install-DriveRecover {
    param([bool]$NoDesktopShortcut, [bool]$NoLaunch, [bool]$Uninstall)

    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # much faster downloads on Windows PowerShell 5.1
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $Repo = 'unknownleaves/driverecover'
    $AppDir = Join-Path $env:LOCALAPPDATA 'Programs\DriveRecover'
    $Exe = Join-Path $AppDir 'app\DriveRecover.exe'
    function Step($m) { Write-Host "==> $m" -ForegroundColor Cyan }

    if ($env:OS -ne 'Windows_NT') { throw 'This script is for Windows.' }

    # ---------------------------------------------------------------- uninstall
    if ($Uninstall) {
        Step 'Uninstalling DriveRecover'
        Get-Process DriveRecover -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        $u = Get-ChildItem $AppDir -Filter 'unins*.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($u) {
            Start-Process $u.FullName -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait
        } elseif (Test-Path $AppDir) {
            Remove-Item $AppDir -Recurse -Force
        }
        Write-Host 'DriveRecover has been removed.' -ForegroundColor Green
        return
    }

    # ---------------------------------------------------------------- find the release
    Step 'Finding the latest DriveRecover release'
    $rel = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$Repo/releases/latest" `
        -Headers @{ 'User-Agent' = 'DriveRecover-install'; 'Accept' = 'application/vnd.github+json' }
    $asset = $rel.assets | Where-Object { $_.name -eq 'DriveRecover-Setup.exe' } | Select-Object -First 1
    if (-not $asset) { throw "The latest release ($($rel.tag_name)) has no DriveRecover-Setup.exe." }
    $version = $rel.tag_name.TrimStart('v')
    Write-Host "    Version $version" -ForegroundColor Gray

    # ---------------------------------------------------------------- download + verify
    Step 'Downloading'
    $setup = Join-Path $env:TEMP "DriveRecover-Setup-$version.exe"
    Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $setup
    if ((Get-Item $setup).Length -ne [int64]$asset.size) { throw 'The download is incomplete. Run the script again.' }
    if ($asset.digest -and $asset.digest -like 'sha256:*') {
        $want = $asset.digest.Substring(7).ToLower()
        $have = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
        if ($have -ne $want) { Remove-Item $setup -Force; throw 'The download does not match the SHA-256 published on GitHub - not installed.' }
        Write-Host '    SHA-256 verified' -ForegroundColor Gray
    }
    Unblock-File $setup -ErrorAction SilentlyContinue

    # ---------------------------------------------------------------- install
    Step "Installing DriveRecover $version"
    Get-Process DriveRecover -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    $setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CLOSEAPPLICATIONS')
    if ($NoDesktopShortcut) { $setupArgs += '/MERGETASKS=!desktopicon' }
    $p = Start-Process $setup -ArgumentList $setupArgs -Wait -PassThru
    Remove-Item $setup -Force -ErrorAction SilentlyContinue
    if ($p.ExitCode -ne 0 -or -not (Test-Path $Exe)) { throw "The installer reported an error (code $($p.ExitCode))." }

    Write-Host ''
    Write-Host "DriveRecover $version is installed." -ForegroundColor Green
    Write-Host '  Open it from the Start Menu (search "DriveRecover"). Future updates appear inside the app.'
    Write-Host '  Uninstall: Settings > Apps > Installed apps > DriveRecover'
    if (-not $NoLaunch) { Start-Process $Exe -WorkingDirectory (Split-Path $Exe) }
}

try {
    Install-DriveRecover -NoDesktopShortcut ([bool]$NoDesktopShortcut) -NoLaunch ([bool]$NoLaunch) -Uninstall ([bool]$Uninstall)
} catch {
    Write-Host ''
    Write-Host "Installation failed: $($_.Exception.Message)" -ForegroundColor Red
}
