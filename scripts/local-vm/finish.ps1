param([string]$Msi = 'C:\fswth-bootstrap\winfsp-2.1.25156.msi')
$ErrorActionPreference = 'Stop'

function Set-LocalTestExecutionPolicy {
    # SSH bootstraps this script with Process=Bypass. Align that scope first:
    # otherwise Set-ExecutionPolicy writes CurrentUser but throws
    # ExecutionPolicyOverride, aborting provisioning with ErrorAction=Stop.
    Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned -Force
    Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force
}

function Disable-AutomaticUpdates {
    # Every run boots a throwaway copy of this base. Windows Update in a copy
    # downloads the same updates again and reboots when it likes: on
    # 2026-11-29 it rebooted copies four and seven minutes in, killing
    # GitHub jobs. Disabled services alone did not stop it (the update
    # orchestrator restarts wuauserv), so the policy also points Windows
    # Update at a server that does not exist. The base is updated
    # deliberately instead (docs/qemu-vm.md).
    $wu = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
    $au = "$wu\AU"
    $store = 'HKLM:\SOFTWARE\Policies\Microsoft\WindowsStore'
    foreach ($key in $wu, $au, $store) { New-Item -Path $key -Force | Out-Null }
    foreach ($name in 'WUServer', 'WUStatusServer') {
        Set-ItemProperty -Path $wu -Name $name -Value 'http://127.0.0.1:9'
    }
    Set-ItemProperty -Path $wu -Name DoNotConnectToWindowsUpdateInternetLocations -Value 1 -Type DWord
    Set-ItemProperty -Path $wu -Name DisableWindowsUpdateAccess -Value 1 -Type DWord
    Set-ItemProperty -Path $au -Name UseWUServer -Value 1 -Type DWord
    Set-ItemProperty -Path $au -Name NoAutoUpdate -Value 1 -Type DWord
    Set-ItemProperty -Path $au -Name NoAutoRebootWithLoggedOnUsers -Value 1 -Type DWord
    Set-ItemProperty -Path $store -Name AutoDownload -Value 2 -Type DWord
    foreach ($name in 'wuauserv', 'UsoSvc') {
        Stop-Service -Name $name -Force -ErrorAction SilentlyContinue
        Set-Service -Name $name -StartupType Disabled
    }
}

$logDir = 'C:\fswth-bootstrap'
Start-Transcript -Path "$logDir\finish-provision.log" -Append
try {
    if ((Get-ItemProperty 'HKLM:\SYSTEM\Setup').SystemSetupInProgress -ne 0) {
        throw 'Windows setup must finish before installing WinFsp'
    }
    # Run over SSH as the dedicated test account: the Rust runner invokes
    # its copied lease script directly in the account's default shell.
    Set-LocalTestExecutionPolicy
    $licenseFilter = "ApplicationID='55c92734-d682-4d71-983e-d6ec3f16059f' AND PartialProductKey IS NOT NULL"
    $license = Get-CimInstance SoftwareLicensingProduct -Filter $licenseFilter
    if ($license.LicenseStatus -ne 1) {
        # Ordinary activation of the newly installed evaluation, not rearm
        # or a mechanism for renewing an expired evaluation.
        & cscript.exe //nologo "$env:SystemRoot\System32\slmgr.vbs" /ato
        $license = Get-CimInstance SoftwareLicensingProduct -Filter $licenseFilter
        if ($license.LicenseStatus -ne 1) { throw 'Windows evaluation activation did not succeed' }
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $Msi
    if ($signature.Status -ne 'Valid') { throw "WinFsp signature: $($signature.Status)" }
    $install = Start-Process msiexec.exe -ArgumentList "/i `"$Msi`" /qn /norestart ADDLOCAL=ALL /l*v $logDir\winfsp-after-setup.log" -PassThru
    if (-not $install.WaitForExit(180000)) { throw "WinFsp installer did not finish within 180 seconds; PID $($install.Id)" }
    if ($install.ExitCode -notin 0,3010) { throw "WinFsp install failed: $($install.ExitCode)" }
    $memfs = 'C:\Program Files (x86)\WinFsp\bin\memfs-a64.exe'
    Get-Item -LiteralPath $memfs | Select-Object FullName,Length
    Disable-AutomaticUpdates
    # A crash in a throwaway copy must be nameable, and cheap: the code and a small
    # dump (256 KiB), not Windows' default kernel dump, which can write gigabytes.
    $crash = 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl'
    Set-ItemProperty -Path $crash -Name CrashDumpEnabled -Value 3 -Type DWord
    Set-ItemProperty -Path $crash -Name LogEvent -Value 1 -Type DWord
    & powercfg.exe /change standby-timeout-ac 0
    if ($LASTEXITCODE -ne 0) { throw 'Could not disable AC idle sleep for the test VM' }
    'complete' | Set-Content "$logDir\complete.txt"
    & cscript.exe //nologo "$env:SystemRoot\System32\slmgr.vbs" /xpr
} catch {
    $_ | Out-String | Set-Content "$logDir\finish-failed.txt"
    throw
} finally {
    Stop-Transcript
}
