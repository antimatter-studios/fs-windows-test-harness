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

# Start-Process joins the arguments with spaces: one holding a space (a path
# under Program Files) needs its own quotes.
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
# Each step skips what an earlier run installed, so the command can be re-run
# to add a tool to a base that has the others.
$git = Get-ChildItem 'Git-*-64-bit.exe' | Select-Object -First 1
$gitVersion = $git.Name -replace '^Git-(.*)-64-bit\.exe$', '$1'
$gitExe = 'C:\Program Files\Git\cmd\git.exe'
if ((Test-Path $gitExe) -and ((& $gitExe --version) -match [regex]::Escape($gitVersion))) {
    Write-Output "Git $gitVersion is installed"
} else {
Invoke-Installer $git.FullName @('/VERYSILENT', '/NORESTART', '/NOCANCEL', '/SP-',
    '/SUPPRESSMSGBOXES', '/o:PathOption=CmdTools')
}
Add-MachinePath 'C:\Program Files\Git\cmd'
Add-MachinePath 'C:\Program Files\Git\usr\bin'
& 'C:\Program Files\Git\cmd\git.exe' config --system core.longpaths true

# PowerShell 7 (`shell: pwsh`), from its zip.
$pwshZip = Get-ChildItem 'PowerShell-*-win-x64.zip' | Select-Object -First 1
Expand-Archive -Path $pwshZip.FullName -DestinationPath 'C:\Program Files\PowerShell\7' -Force
Add-MachinePath 'C:\Program Files\PowerShell\7'

# MSVC and the Windows SDK, for Rust's x86_64-pc-windows-msvc target.
# 3010: installed, reboot requested (the save after this shuts down anyway).
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$hasVC = (Test-Path $vswhere) -and (& $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath)
if ($hasVC) { Write-Output 'MSVC is installed' } else {
Invoke-Installer (Join-Path $Dir 'vs_BuildTools.exe') @('--quiet', '--wait', '--norestart',
    '--nocache', '--add', 'Microsoft.VisualStudio.Workload.VCTools', '--includeRecommended') @(0, 3010)
}

# Rust for the test account, which is the account the runner uses.
$rustup = Get-ChildItem 'rustup-init-*.exe' | Select-Object -First 1
$rustupExe = Join-Path $env:USERPROFILE '.cargo\bin\rustup.exe'
if (Test-Path $rustupExe) {
    & $rustupExe toolchain install $RustToolchain --profile minimal --component clippy,rustfmt
    if ($LASTEXITCODE) { throw "rustup toolchain install exited with $LASTEXITCODE" }
    & $rustupExe default $RustToolchain
} else {
Invoke-Installer $rustup.FullName @('-y', '--no-modify-path', '--profile', 'minimal',
    '--default-host', 'x86_64-pc-windows-msvc', '--default-toolchain', $RustToolchain,
    '--component', 'clippy,rustfmt')
}
$cargoBin = Join-Path $env:USERPROFILE '.cargo\bin'
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $cargoBin) {
    [Environment]::SetEnvironmentVariable('Path', "$cargoBin;$userPath", 'User')
}
$env:Path = "$cargoBin;$env:Path"

# Python 3 with PyYAML: repositories' CI guards are Python scripts run as
# `python3`. The python.org installer names it python.exe only, and Windows'
# own python3.exe is a Store stub, so python3.exe is added beside it.
$pyDir = 'C:\Program Files\Python3'
$pyInstaller = Get-ChildItem 'python-*-amd64.exe' | Select-Object -First 1
$pyVersion = $pyInstaller.Name -replace '^python-(.*)-amd64\.exe$', '$1'
if ((Test-Path "$pyDir\python.exe") -and ((& "$pyDir\python.exe" --version) -eq "Python $pyVersion")) {
    Write-Output "Python $pyVersion is installed"
} else {
    Invoke-Installer $pyInstaller.FullName @('/quiet', 'InstallAllUsers=1', 'PrependPath=0',
        'Include_test=0', 'Include_launcher=0', "TargetDir=`"$pyDir`"")
}
# Where the installer actually put it, as it registers it (PEP 514).
$pyDir = (Get-ItemProperty "HKLM:\SOFTWARE\Python\PythonCore\$($pyVersion -replace '^(\d+\.\d+).*', '$1')\InstallPath").'(default)'.TrimEnd('\')
if (-not (Test-Path "$pyDir\python.exe")) { throw "Python $pyVersion is not at its registered path $pyDir" }
Copy-Item -Force "$pyDir\python.exe" "$pyDir\python3.exe"
Add-MachinePath $pyDir
Add-MachinePath "$pyDir\Scripts"
$wheel = Get-ChildItem 'pyyaml-*.whl' | Select-Object -First 1
& "$pyDir\python.exe" -m pip install --no-index --no-deps --disable-pip-version-check $wheel.FullName
if ($LASTEXITCODE) { throw "pip install $($wheel.Name) exited with $LASTEXITCODE" }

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
& "$pyDir\python3.exe" -c "import sys, yaml; print('Python', sys.version.split()[0], 'PyYAML', yaml.__version__)"
$vc = & $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vc) { throw 'MSVC tools are not installed' }
"MSVC: $vc"
