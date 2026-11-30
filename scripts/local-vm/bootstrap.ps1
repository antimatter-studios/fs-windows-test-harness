$ErrorActionPreference = 'Stop'
$logDir = 'C:\fswth-bootstrap'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
Start-Transcript -Path "$logDir\provision.log" -Append
try {
    $seed = $PSScriptRoot
    Copy-Item "$seed\winfsp-2.1.25156.msi" "$logDir\winfsp-2.1.25156.msi" -Force
    & pnputil.exe /add-driver "$seed\drivers\netkvm.inf" /install
    if ($LASTEXITCODE -notin 0, 3010) { throw "Network driver install failed: $LASTEXITCODE" }

    $sshRoot = 'C:\Program Files\OpenSSH'
    # The seed carries one OpenSSH build, the guest architecture's
    # (OpenSSH-ARM64.zip or OpenSSH-Win64.zip); its folder has the zip's name.
    $sshZip = @(Get-ChildItem -LiteralPath $seed -Filter 'OpenSSH-*.zip')
    if ($sshZip.Count -ne 1) { throw "Expected one OpenSSH zip on the seed, found $($sshZip.Count)" }
    Expand-Archive -LiteralPath $sshZip[0].FullName -DestinationPath $logDir -Force
    New-Item -ItemType Directory -Path $sshRoot -Force | Out-Null
    Copy-Item "$logDir\$($sshZip[0].BaseName)\*" $sshRoot -Recurse -Force
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$sshRoot\install-sshd.ps1"
    if ($LASTEXITCODE -ne 0) { throw "OpenSSH service install failed: $LASTEXITCODE" }
    $configDir = 'C:\ProgramData\ssh'
    New-Item -ItemType Directory -Path $configDir -Force | Out-Null
    $keys = "$configDir\administrators_authorized_keys"
    Copy-Item "$seed\authorized_keys" $keys -Force
    # The ISO copy inherits ReadOnly. Jobs may replace the keys for loopback SSH.
    (Get-Item -LiteralPath $keys -Force).IsReadOnly = $false
    & icacls.exe $keys /inheritance:r /grant:r '*S-1-5-32-544:F' '*S-1-5-18:F'
    if ($LASTEXITCODE -ne 0) { throw 'Could not set SSH key ACL' }
    @'
Port 22
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowUsers fswth
Subsystem sftp sftp-server.exe
Match Group administrators
    AuthorizedKeysFile __PROGRAMDATA__/ssh/administrators_authorized_keys
'@ | Set-Content -Encoding ascii "$configDir\sshd_config"
    New-ItemProperty -Path HKLM:\SOFTWARE\OpenSSH -Name DefaultShell -Value "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -PropertyType String -Force | Out-Null
    if (-not (Get-NetFirewallRule -Name FSWTH-SSH -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -Name FSWTH-SSH -DisplayName 'FSWTH SSH' -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow | Out-Null
    }
    Set-Service sshd -StartupType Automatic
    Start-Service sshd

    # Windows Installer stalled in specialize on the first experiment.
    # Finish package installation over SSH after Windows setup completes.
    'Network and SSH configured; WinFsp installation pending' | Set-Content "$logDir\network-ready.txt"
} catch {
    $_ | Out-String | Set-Content "$logDir\failed.txt"
    throw
} finally {
    Stop-Transcript
}
