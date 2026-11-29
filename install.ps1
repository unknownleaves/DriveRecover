<#
.SYNOPSIS
    Installs DriveRecover on Windows 10/11.

.DESCRIPTION
    1. Finds Python 3.9+ (installs Python 3.12 for the current user with winget if missing)
    2. Downloads DriveRecover from GitHub (or uses the folder this script is in)
    3. Builds DriveRecover.exe with PyInstaller in a private build environment
    4. Installs to %LOCALAPPDATA%\Programs\DriveRecover, adds Start Menu and Desktop
       shortcuts, and registers it in Settings > Apps so it can be uninstalled

    Installing needs no admin rights. The app itself asks for administrator rights
    when it starts, because reading and wiping drives requires them.

.EXAMPLE
    # One line, in PowerShell:
    irm https://raw.githubusercontent.com/unknownleaves/driverecover/main/install.ps1 | iex

.EXAMPLE
    # From a downloaded copy of the repo:
    powershell -ExecutionPolicy Bypass -File .\install.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -NoDesktopShortcut
    powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
#>
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\DriveRecover'),
    [string]$Repo = 'unknownleaves/driverecover',
    [string]$Branch = 'main',
    [switch]$NoDesktopShortcut,
    [switch]$Uninstall,
    [switch]$FromSource
)

function Install-DriveRecover {
    param($InstallDir, $Repo, $Branch, [bool]$NoDesktopShortcut, [bool]$Uninstall, $ScriptDir, [bool]$FromSource)

    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # makes Invoke-WebRequest much faster on PS 5.1
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $AppName   = 'DriveRecover'
    $StartMenu = Join-Path ([Environment]::GetFolderPath('Programs')) "$AppName.lnk"
    $Desktop   = Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk"
    $UninstKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$AppName"
    $Work      = Join-Path $env:TEMP "$AppName-install"

    function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
    function Info($msg) { Write-Host "    $msg" -ForegroundColor Gray }

    if ($PSVersionTable.PSVersion.Major -lt 5) { throw 'PowerShell 5.1 or newer is required.' }
    if ($env:OS -ne 'Windows_NT') { throw 'This installer is for Windows. On macOS/Linux use build_mac.sh or build_linux.sh.' }

    # ------------------------------------------------------------------ uninstall
    if ($Uninstall) {
        Step "Uninstalling $AppName"
        Get-Process -Name $AppName -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Remove-Item $StartMenu, $Desktop -Force -ErrorAction SilentlyContinue
        Remove-Item $UninstKey -Recurse -Force -ErrorAction SilentlyContinue
        if (Test-Path $InstallDir) { Remove-Item $InstallDir -Recurse -Force }
        Write-Host "$AppName has been removed." -ForegroundColor Green
        return
    }

    # ------------------------------------------------------------------ tested installer first
    # GitHub builds and tests DriveRecover-Setup.exe on Windows; use it when available.
    if (-not $FromSource) {
        try {
            Step 'Downloading the tested DriveRecover installer'
            $setup = Join-Path $env:TEMP 'DriveRecover-Setup.exe'
            Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$Repo/releases/latest/download/DriveRecover-Setup.exe" -OutFile $setup
            Step 'Installing'
            Start-Process -FilePath $setup -ArgumentList '/SILENT', '/SUPPRESSMSGBOXES', '/NORESTART' -Wait
            Remove-Item $setup -Force -ErrorAction SilentlyContinue
            Write-Host 'DriveRecover is installed. Open it from the Start Menu.' -ForegroundColor Green
            Start-Process (Join-Path $env:LOCALAPPDATA 'Programs\DriveRecover\app\DriveRecover.exe') -ErrorAction SilentlyContinue
            return
        } catch {
            Info "No ready-made installer available ($($_.Exception.Message)) - building from source instead."
        }
    }

    # ------------------------------------------------------------------ python 3.12
    # The app window uses pywebview + pythonnet, which install cleanly on Python 3.12.
    function Find-Python312 {
        $ErrorActionPreference = 'Continue'   # native stderr must not abort the search (PS 5.1)
        $candidates = @()
        $py = Get-Command py -ErrorAction SilentlyContinue
        if ($py) { $candidates += , @($py.Source, '-3.12') }
        foreach ($root in "$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles", "${env:ProgramFiles(x86)}") {
            $p = Join-Path $root 'Python312\python.exe'
            if (Test-Path $p) { $candidates += , @($p, $null) }
        }
        foreach ($cmd in 'python', 'python3') {
            $c = Get-Command $cmd -ErrorAction SilentlyContinue
            if ($c) { $candidates += , @($c.Source, $null) }
        }
        foreach ($cand in $candidates) {
            $exe, $flag = $cand
            if ($exe -like '*\WindowsApps\*') { continue }   # Microsoft Store stub, not a real Python
            try {
                $pyArgs = @(); if ($flag) { $pyArgs += $flag }
                $out = & $exe @pyArgs -c "import sys; print(sys.version_info[0]*100+sys.version_info[1]); print(sys.executable)" 2>$null
                if ($LASTEXITCODE -eq 0 -and $out.Count -ge 2 -and [int]$out[0] -eq 312) { return $out[1].Trim() }
            } catch { }
        }
        return $null
    }

    Step 'Checking for Python 3.12 (used only to build the app)'
    $Python = Find-Python312
    if (-not $Python) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw 'Python 3.12 was not found and winget is unavailable. Install Python 3.12 from https://www.python.org/downloads/ (tick "Add python.exe to PATH"), then run this again.'
        }
        Info 'Installing Python 3.12 with winget (current user, no admin needed). Other Python versions you have are left alone...'
        winget install --exact --id Python.Python.3.12 --scope user --silent `
            --accept-package-agreements --accept-source-agreements | Out-Host
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + [Environment]::GetEnvironmentVariable('Path', 'Machine')
        $Python = Find-Python312
        if (-not $Python) { throw 'Python 3.12 was installed but could not be found. Close PowerShell, open a new window, and run the installer again.' }
    }
    Info "Using $Python"

    # ------------------------------------------------------------------ WebView2
    Step 'Checking the Windows WebView2 component (draws the app window)'
    $wv = @('HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
            'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
            'HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}') |
          Where-Object { (Test-Path $_) -and ((Get-ItemProperty $_ -ErrorAction SilentlyContinue).pv -notin @($null, '', '0.0.0.0')) }
    if (-not $wv) {
        Info 'Not found - installing Microsoft Edge WebView2 Runtime...'
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            winget install --exact --id Microsoft.EdgeWebView2Runtime --silent --accept-package-agreements --accept-source-agreements | Out-Host
        } else {
            Info 'winget unavailable: install it from https://go.microsoft.com/fwlink/p/?LinkId=2124703'
        }
    } else { Info 'Present' }

    # ------------------------------------------------------------------ source
    if (Test-Path $Work) { Remove-Item $Work -Recurse -Force }
    New-Item -ItemType Directory -Path $Work | Out-Null

    if ($ScriptDir -and (Test-Path (Join-Path $ScriptDir 'DriveRecover.py')) -and (Test-Path (Join-Path $ScriptDir 'driverecover\core.py'))) {
        Step "Using the DriveRecover files next to this script"
        $Src = $ScriptDir
    } else {
        Step "Downloading DriveRecover from github.com/$Repo ($Branch)"
        $zip = Join-Path $Work 'src.zip'
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/$Repo/archive/refs/heads/$Branch.zip" -OutFile $zip
        Expand-Archive -Path $zip -DestinationPath (Join-Path $Work 'src') -Force
        $Src = (Get-ChildItem (Join-Path $Work 'src') -Directory | Select-Object -First 1).FullName
        if (-not (Test-Path (Join-Path $Src 'DriveRecover.py'))) { throw 'The download did not contain DriveRecover.py.' }
    }

    # ------------------------------------------------------------------ build
    Step 'Creating a private build environment'
    $Venv = Join-Path $Work 'venv'
    & $Python -m venv $Venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create a Python virtual environment.' }
    $VPy = Join-Path $Venv 'Scripts\python.exe'
    $ErrorActionPreference = 'Continue'
    & $VPy -m pip install --disable-pip-version-check --upgrade pip 2>&1 | Out-Null
    & $VPy -m pip install --disable-pip-version-check pyinstaller pywebview pillow imageio-ffmpeg 2>&1 | ForEach-Object { "$_" } | Select-String -Pattern 'error|Successfully' | Out-Host
    $pipOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = 'Stop'
    if (-not $pipOk) { throw 'Could not install PyInstaller and pywebview (check your internet connection).' }

    Step 'Checking that the app window component loads'
    $ErrorActionPreference = 'Continue'
    $check = & $VPy -c "import webview, clr; from webview.platforms import winforms; print('window-ok')" 2>&1 | ForEach-Object { "$_" }
    $ErrorActionPreference = 'Stop'
    if (-not ($check -match 'window-ok')) {
        throw "The window component (pywebview/pythonnet) failed to load: $($check | Select-Object -Last 3 | Out-String)"
    }
    Info 'OK'

    Step 'Building DriveRecover (takes a minute or two)'
    $Dist = Join-Path $Work 'dist'
    Push-Location $Src
    try {
        $ErrorActionPreference = 'Continue'
        & $VPy -m PyInstaller --noconfirm --clean --onedir --windowed --uac-admin `
            --name $AppName --icon (Join-Path $Src 'assets\icon.ico') `
            --add-data "$(Join-Path $Src 'driverecover\ui');driverecover\ui" `
            --collect-all webview --collect-all clr_loader --collect-all pythonnet --hidden-import clr `
            --collect-all imageio_ffmpeg --hidden-import PIL `
            --distpath $Dist --workpath (Join-Path $Work 'build') --specpath $Work `
            --log-level ERROR (Join-Path $Src 'DriveRecover.py') 2>&1 | ForEach-Object { "$_" } | Out-Host
        $buildOk = ($LASTEXITCODE -eq 0)
        $ErrorActionPreference = 'Stop'
        if (-not $buildOk) { throw 'PyInstaller build failed (see the messages above).' }
    } finally { Pop-Location }
    $AppDir = Join-Path $Dist $AppName
    if (-not (Test-Path (Join-Path $AppDir "$AppName.exe"))) { throw 'Build finished but DriveRecover.exe was not created.' }

    # ------------------------------------------------------------------ install
    Step "Installing to $InstallDir"
    Get-Process -Name $AppName -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 500
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    $Target = Join-Path $InstallDir 'app'
    if (Test-Path $Target) { Remove-Item $Target -Recurse -Force }
    Remove-Item (Join-Path $InstallDir "$AppName.exe") -Force -ErrorAction SilentlyContinue   # old single-file build
    Copy-Item $AppDir $Target -Recurse -Force
    Copy-Item (Join-Path $Src 'assets\icon.ico') (Join-Path $InstallDir 'icon.ico') -Force
    Copy-Item (Join-Path $Src 'README.md') (Join-Path $InstallDir 'README.md') -Force
    $InstalledExe = Join-Path $Target "$AppName.exe"
    $Icon = Join-Path $InstallDir 'icon.ico'

    # Uninstaller next to the app
    $UninstallPs1 = Join-Path $InstallDir 'uninstall.ps1'
    @"
`$ErrorActionPreference = 'SilentlyContinue'
Get-Process -Name '$AppName' | Stop-Process -Force
Remove-Item '$StartMenu', '$Desktop' -Force
Remove-Item '$UninstKey' -Recurse -Force
Start-Process cmd.exe -WindowStyle Hidden -ArgumentList '/c timeout /t 2 /nobreak >nul & rmdir /s /q "$InstallDir"'
Write-Host '$AppName has been removed.'
"@ | Set-Content -Path $UninstallPs1 -Encoding UTF8

    Step 'Adding shortcuts'
    $shell = New-Object -ComObject WScript.Shell
    $links = @($StartMenu); if (-not $NoDesktopShortcut) { $links += $Desktop }
    foreach ($l in $links) {
        $s = $shell.CreateShortcut($l)
        $s.TargetPath = $InstalledExe
        $s.WorkingDirectory = $Target
        $s.IconLocation = "$Icon,0"
        $s.Description = 'Recover deleted files and securely wipe drives'
        $s.Save()
    }

    Step 'Registering in Settings > Apps'
    New-Item -Path $UninstKey -Force | Out-Null
    $size = [int]((Get-ChildItem $InstallDir -Recurse | Measure-Object Length -Sum).Sum / 1KB)
    $props = @{
        DisplayName     = $AppName
        DisplayVersion  = '1.5.0'
        Publisher       = 'DriveRecover'
        DisplayIcon     = $Icon
        InstallLocation = $InstallDir
        UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$UninstallPs1`""
        URLInfoAbout    = "https://github.com/$Repo"
    }
    foreach ($k in $props.Keys) { Set-ItemProperty -Path $UninstKey -Name $k -Value $props[$k] }
    Set-ItemProperty -Path $UninstKey -Name EstimatedSize -Value $size -Type DWord
    Set-ItemProperty -Path $UninstKey -Name NoModify -Value 1 -Type DWord
    Set-ItemProperty -Path $UninstKey -Name NoRepair -Value 1 -Type DWord

    Remove-Item $Work -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host ''
    Write-Host "DriveRecover is installed." -ForegroundColor Green
    Write-Host "  Start it from the Start Menu or Desktop. Windows asks for administrator rights - that's expected."
    Write-Host "  Practice mode (no real disk is touched): & '$InstalledExe' --demo"
    Write-Host "  If it doesn't open: Get-Content `"`$env:TEMP\DriveRecover.log`" -Tail 30"
    Write-Host "  Uninstall: Settings > Apps > Installed apps > DriveRecover"
    Write-Host ''
    Step 'Starting DriveRecover...'
    try { Start-Process -FilePath $InstalledExe -WorkingDirectory $Target } catch { Info "Not started: $($_.Exception.Message)" }
}

try {
    $scriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { $null }
    Install-DriveRecover -InstallDir $InstallDir -Repo $Repo -Branch $Branch `
        -NoDesktopShortcut ([bool]$NoDesktopShortcut) -Uninstall ([bool]$Uninstall) -ScriptDir $scriptDir `
        -FromSource ([bool]$FromSource)
} catch {
    Write-Host ''
    Write-Host "Installation failed: $($_.Exception.Message)" -ForegroundColor Red
}
