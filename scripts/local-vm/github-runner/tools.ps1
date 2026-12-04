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

# Repair existing bases whose SSH keys inherited ReadOnly from the seed ISO.
# Keep the file contents and the Administrators/SYSTEM ACL set by bootstrap.
$keys = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
(Get-Item -LiteralPath $keys -Force).IsReadOnly = $false

# A crash in a throwaway copy must be nameable, and cheap: the code and a small
# dump (256 KiB), not Windows' default kernel dump, which can write gigabytes.
$crash = 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl'
Set-ItemProperty -Path $crash -Name CrashDumpEnabled -Value 3 -Type DWord
Set-ItemProperty -Path $crash -Name LogEvent -Value 1 -Type DWord

# Start-Process joins the arguments with spaces: one holding a space (a path
# under Program Files) needs its own quotes.
function Invoke-Installer([string]$Path, [string[]]$Arguments, [int[]]$Ok = @(0)) {
    Write-Output "Running $Path $($Arguments -join ' ')"
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -Wait -PassThru -NoNewWindow
    if ($process.ExitCode -notin $Ok) { throw "$Path exited with $($process.ExitCode)" }
}

function Remove-MachinePath([string]$Entry) {
    $path = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $kept = ($path -split ';') | Where-Object { $_ -and $_ -ne $Entry }
    [Environment]::SetEnvironmentVariable('Path', ($kept -join ';'), 'Machine')
    $env:Path = (($env:Path -split ';') | Where-Object { $_ -and $_ -ne $Entry }) -join ';'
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
# Git\bin before Git\usr\bin, as GitHub's hosted Windows runner has it: the
# runner then starts `shell: bash` (and .sh job hooks) with Git\bin\bash.exe,
# which puts /usr/bin ahead of System32. usr\bin\bash.exe does not, and
# under it `sort -rV` ran Windows' sort.exe ("The system cannot find the file
# specified") and broke the fork check on the first cluster job (2026-11-30).
Add-MachinePath 'C:\Program Files\Git\cmd'
Remove-MachinePath 'C:\Program Files\Git\usr\bin'
Add-MachinePath 'C:\Program Files\Git\bin'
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

# jq, which GitHub's hosted Windows images have and workflows call bare.
$jqExe = Get-ChildItem 'jq-*-windows-amd64.exe' | Select-Object -First 1
New-Item -ItemType Directory -Force 'C:\Program Files\jq' | Out-Null
Copy-Item -Force $jqExe.FullName 'C:\Program Files\jq\jq.exe'
Add-MachinePath 'C:\Program Files\jq'

# The virtio balloon driver and its service: the launcher inflates the
# balloon into memory Windows is not using, which QEMU returns to the host,
# and deflates it as a job needs memory (local-vm.py BalloonController).
$balloonDir = 'C:\Program Files\Balloon'
New-Item -ItemType Directory -Force $balloonDir | Out-Null
# A second runner-tools finds the service running, which locks blnsvr.exe.
Stop-Service BalloonService -ErrorAction SilentlyContinue
Copy-Item -Force (Join-Path $Dir 'balloon\*') $balloonDir
& pnputil.exe /add-driver (Join-Path $balloonDir 'balloon.inf') /install
if ($LASTEXITCODE -notin 0, 259, 3010) { throw "pnputil balloon.inf exited with $LASTEXITCODE" }
if (-not (Get-Service BalloonService -ErrorAction SilentlyContinue)) {
    & (Join-Path $balloonDir 'blnsvr.exe') -i
}
Start-Service BalloonService -ErrorAction SilentlyContinue
$balloonDevice = Get-PnpDevice -PresentOnly | Where-Object FriendlyName -like '*Balloon*'
"Balloon: $($balloonDevice.FriendlyName) $($balloonDevice.Status); service $((Get-Service BalloonService).Status)"
if (-not $balloonDevice -or $balloonDevice.Status -ne 'OK') { throw 'the virtio balloon device has no working driver' }

# sccache, which jobs use only when the launcher configures a shared compile
# cache (runner.ps1 sets RUSTC_WRAPPER then).
$sccacheZip = Get-ChildItem 'sccache-*-x86_64-pc-windows-msvc.zip' | Select-Object -First 1
$sccacheTemp = Join-Path $env:TEMP 'sccache'
Expand-Archive -Path $sccacheZip.FullName -DestinationPath $sccacheTemp -Force
New-Item -ItemType Directory -Force 'C:\Program Files\sccache' | Out-Null
Copy-Item -Force (Get-ChildItem -Recurse $sccacheTemp -Filter sccache.exe | Select-Object -First 1).FullName 'C:\Program Files\sccache\sccache.exe'
Remove-Item -Recurse -Force $sccacheTemp
Add-MachinePath 'C:\Program Files\sccache'

# The actions runner, unpacked once so jobs do not download it.
if ($RunnerZip) {
    Expand-Archive -Path (Join-Path $Dir $RunnerZip) -DestinationPath 'C:\actions-runner' -Force
    Set-Content -Path 'C:\actions-runner\fswth-zip.txt' -Value $RunnerZip
}

# Defender scanning every object file slows builds severalfold; these folders
# hold only what jobs build or download into a guest that is thrown away.
Add-MpPreference -ExclusionPath 'C:\actions-runner', "$env:USERPROFILE\.cargo",
    "$env:USERPROFILE\.rustup", 'C:\fswth-run'
# Cloud protection uploads what it scans -- our scripts and builds -- to
# Microsoft. Turn reporting off and never send samples; both settings hold
# under tamper protection on the LTSC 2024 guest.
Set-MpPreference -MAPSReporting 0 -SubmitSamplesConsent 2

Write-Output '== installed'
& 'C:\Program Files\Git\cmd\git.exe' --version
& 'C:\Program Files\Git\usr\bin\bash.exe' --version | Select-Object -First 1
# The bash a job gets is Git\bin's, and its sort is GNU sort.
$bash = (Get-Command bash.exe).Source
"bash on PATH: $bash"
if ($bash -ne 'C:\Program Files\Git\bin\bash.exe') { throw "bash on PATH is $bash, not Git\bin\bash.exe" }
# No inner double quotes: Windows PowerShell 5.1 strips them from a native
# command's arguments.
$sort = & $bash -c 'command -v sort'
"sort under bash: $sort"
if ($sort -ne '/usr/bin/sort') { throw "sort under bash is $sort, not /usr/bin/sort" }
& 'C:\Program Files\PowerShell\7\pwsh.exe' -NoProfile -Command '$PSVersionTable.PSVersion.ToString()'
& "$cargoBin\cargo.exe" --version
& "$cargoBin\rustc.exe" --version
& 'C:\Program Files\sccache\sccache.exe' --version
& 'C:\Program Files\jq\jq.exe' --version
if ($LASTEXITCODE) { throw "jq --version exited with $LASTEXITCODE" }
& "$pyDir\python3.exe" -c "import sys, yaml; print('Python', sys.version.split()[0], 'PyYAML', yaml.__version__)"
$vc = & $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (-not $vc) { throw 'MSVC tools are not installed' }
"MSVC: $vc"
