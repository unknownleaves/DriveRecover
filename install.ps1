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
    function Stop-DriveRecover($dir) {
        # DriveRecover itself, its video encoder (ffmpeg) and anything else running from its folder,
        # plus the WebView2 helper processes that belong to its window
        Get-Process -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -eq 'DriveRecover' -or ($_.Path -and $_.Path -like "$dir\*") } |
            Stop-Process -Force -ErrorAction SilentlyContinue
        Get-CimInstance Win32_Process -Filter "Name='msedgewebview2.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -match 'DriveRecover' } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Milliseconds 800
    }

    if ($env:OS -ne 'Windows_NT') { throw 'This script is for Windows.' }

    # ---------------------------------------------------------------- uninstall
    if ($Uninstall) {
        Step 'Uninstalling DriveRecover'
        Stop-DriveRecover $AppDir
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
    $hdr = @{ 'User-Agent' = 'DriveRecover-install'; 'Accept' = 'application/vnd.github+json' }
    $rel = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers $hdr
    $asset = $rel.assets | Where-Object { $_.name -eq 'DriveRecover-Setup.exe' } | Select-Object -First 1
    if (-not $asset) {
        # a release published without its installer: fall back to the newest one that has it
        $latestTag = $rel.tag_name
        # assign first: Windows PowerShell 5.1 sends a JSON array down the pipeline as one object
        $all = Invoke-RestMethod -UseBasicParsing -Uri "https://api.github.com/repos/$Repo/releases?per_page=15" -Headers $hdr
        $rel = $null
        foreach ($r in $all) {
            if (-not $r.draft -and -not $r.prerelease -and ($r.assets | Where-Object { $_.name -eq 'DriveRecover-Setup.exe' })) { $rel = $r; break }
        }
        if (-not $rel) { throw "No DriveRecover release has a DriveRecover-Setup.exe to install." }
        $asset = $rel.assets | Where-Object { $_.name -eq 'DriveRecover-Setup.exe' } | Select-Object -First 1
        Write-Host "    $latestTag has no installer attached - using $($rel.tag_name) instead" -ForegroundColor Yellow
    }
    $version = $rel.tag_name.TrimStart('v')
    Write-Host "    Version $version" -ForegroundColor Gray

    # ---------------------------------------------------------------- download + verify
    Step 'Downloading'
    $setup = Join-Path $env:TEMP "DriveRecover-Setup-$version.exe"
    Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $setup
    if ((Get-Item $setup).Length -ne [int64]$asset.size) { throw 'The download is incomplete. Run the script again.' }
    if (-not ($asset.digest -and $asset.digest -like 'sha256:*')) {
        Remove-Item $setup -Force
        throw 'GitHub did not publish a SHA-256 for this installer, so it cannot be checked - not installed.'
    }
    $want = $asset.digest.Substring(7).ToLower()
    $have = (Get-FileHash $setup -Algorithm SHA256).Hash.ToLower()
    if ($have -ne $want) { Remove-Item $setup -Force; throw 'The download does not match the SHA-256 published on GitHub - not installed.' }
    Write-Host '    SHA-256 verified' -ForegroundColor Gray
    Unblock-File $setup -ErrorAction SilentlyContinue

    # ---------------------------------------------------------------- install
    Step "Installing DriveRecover $version"
    Stop-DriveRecover $AppDir
    $logFile = Join-Path $env:TEMP 'DriveRecover-install.log'
    $setupArgs = @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CLOSEAPPLICATIONS', "/LOG=`"$logFile`"")
    if ($NoDesktopShortcut) { $setupArgs += '/MERGETASKS=!desktopicon' }
    $p = Start-Process $setup -ArgumentList $setupArgs -Wait -PassThru
    if ($p.ExitCode -ne 0) {
        # one retry after stopping everything again (a file may have been in use)
        Start-Sleep 2; Stop-DriveRecover $AppDir
        $p = Start-Process $setup -ArgumentList $setupArgs -Wait -PassThru
    }
    Remove-Item $setup -Force -ErrorAction SilentlyContinue
    if ($p.ExitCode -ne 0 -or -not (Test-Path $Exe)) {
        Write-Host ''
        Write-Host 'Installer details (send these lines if you need help):' -ForegroundColor Yellow
        Get-Content $logFile -ErrorAction SilentlyContinue |
            Select-String -Pattern 'error|failed|denied|in use|abort|cannot|code' | Select-Object -Last 12 |
            ForEach-Object { "    $($_.Line)" }
        $holders = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path -like "$AppDir\*" }
        if ($holders) { $holders | ForEach-Object { "    still running: $($_.Name) ($($_.Path))" } }
        throw "The installer reported an error (code $($p.ExitCode)). Full log: $logFile"
    }

    Write-Host ''
    Write-Host "DriveRecover $version is installed." -ForegroundColor Green
    Write-Host '  Open it from the Start Menu (search "DriveRecover"). Future updates appear inside the app.'
    Write-Host '  Uninstall: Settings > Apps > Installed apps > DriveRecover'
    # explorer.exe starts it as a normal app, even when this script runs as administrator
    if (-not $NoLaunch) { Start-Process explorer.exe -ArgumentList "`"$Exe`"" }
}

try {
    Install-DriveRecover -NoDesktopShortcut ([bool]$NoDesktopShortcut) -NoLaunch ([bool]$NoLaunch) -Uninstall ([bool]$Uninstall)
} catch {
    Write-Host ''
    Write-Host "Installation failed: $($_.Exception.Message)" -ForegroundColor Red
}
