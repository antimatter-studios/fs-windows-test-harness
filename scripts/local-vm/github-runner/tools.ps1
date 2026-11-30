# Installs the build tools GitHub jobs expect into the provisioned base
# (`local-vm.py runner-tools`). Runs once, over SSH as the test account (an
# administrator); `runner-tools` then saves the result as the reset point.
param(
    [string]$Dir = 'C:\fswth-tools',
    [string]$RustToolchain = '1.95.0',
    [string]$RunnerZip
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Set-Location $Dir

function Invoke-Installer([string]$Path, [string[]]$Arguments, [int[]]$Ok = @(0)) {
    Write-Output "Running $Path $($Arguments -join ' ')"
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -Wait -PassThru -NoNewWindow
    if ($process.ExitCode -notin $Ok) { throw "$Path exited with $($process.ExitCode)" }
}

function Add-MachinePath([string]$Entry) {
    $path = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    if (($path -split ';') -notcontains $Entry) {
        [Environment]::SetEnvironmentVariable('Path', "$path;$Entry", 'Machine')
    }
    $env:Path = "$env:Path;$Entry"
}

# Git for Windows, with its Unix tools on PATH: `shell: bash` steps need its bash.
$git = Get-ChildItem 'Git-*-64-bit.exe' | Select-Object -First 1
Invoke-Installer $git.FullName @('/VERYSILENT', '/NORESTART', '/NOCANCEL', '/SP-',
    '/SUPPRESSMSGBOXES', '/o:PathOption=CmdTools')
Add-MachinePath 'C:\Program Files\Git\cmd'
Add-MachinePath 'C:\Program Files\Git\usr\bin'
& 'C:\Program Files\Git\cmd\git.exe' config --system core.longpaths true

# PowerShell 7 (`shell: pwsh`), from its zip.
$pwshZip = Get-ChildItem 'PowerShell-*-win-x64.zip' | Select-Object -First 1
Expand-Archive -Path $pwshZip.FullName -DestinationPath 'C:\Program Files\PowerShell\7' -Force
Add-MachinePath 'C:\Program Files\PowerShell\7'

# MSVC and the Windows SDK, for Rust's x86_64-pc-windows-msvc target.
# 3010: installed, reboot requested (the save after this shuts down anyway).
Invoke-Installer (Join-Path $Dir 'vs_BuildTools.exe') @('--quiet', '--wait', '--norestart',
    '--nocache', '--add', 'Microsoft.VisualStudio.Workload.VCTools', '--includeRecommended') @(0, 3010)

# Rust for the test account, which is the account the runner uses.
$rustup = Get-ChildItem 'rustup-init-*.exe' | Select-Object -First 1
Invoke-Installer $rustup.FullName @('-y', '--no-modify-path', '--profile', 'minimal',
    '--default-host', 'x86_64-pc-windows-msvc', '--default-toolchain', $RustToolchain,
    '--component', 'clippy,rustfmt')
$cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $cargoBin) {
    [Environment]::SetEnvironmentVariable('Path', "$cargoBin;$userPath", 'User')
}
$env:Path = "$cargoBin;$env:Path"

# The actions runner, unpacked once so jobs do not download it.
if ($RunnerZip) {
    Expand-Archive -Path (Join-Path $Dir $RunnerZip) -DestinationPath 'C:\actions-runner' -Force
    Set-Content -Path 'C:\actions-runner\fswth-zip.txt' -Value $RunnerZip
}

# Defender scanning every object file slows builds severalfold; these folders
# hold only what jobs build or download into a guest that is thrown away.
Add-MpPreference -ExclusionPath 'C:\actions-runner', "$env:USERPROFILE\.cargo",
    "$env:USERPROFILE\.rustup", 'C:\fswth-run'

Write-Output '== installed'
& 'C:\Program Files\Git\cmd\git.exe' --version
& 'C:\Program Files\Git\usr\bin\bash.exe' --version | Select-Object -First 1
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -Command '$PSVersionTable.PSVersion.ToString()'
& "$cargoBin\cargo.exe" --version
& "$cargoBin\rustc.exe" --version
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vc = & $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vc) { throw 'MSVC tools are not installed' }
"MSVC: $vc"
