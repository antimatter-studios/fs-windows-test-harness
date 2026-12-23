# installed-driver.ps1 -- the guest's half of scripts/installed-driver.py.
#
# Each action does one thing and throws when it cannot. The host starts an
# action with -Start and then looks for the answer file, holding no connection
# open meanwhile: Windows stops answering SSH for a minute at a time while a
# filesystem driver installs, and that is not a failure of the thing tested.
# Nothing here knows a filesystem: the driver's names come from the config
# file the host sends beside this script.
#
# An action a person does at the desktop (the menu entry, reading a drive
# letter, Ctrl-C) runs in the logged-on session with the user's ordinary
# token, because a drive letter belongs to the session that mounted it.
# Installing and uninstalling run there too, elevated, as after a UAC prompt.
param(
    [Parameter(Mandatory = $true)] [string]$Action,
    [string]$Work = 'C:\installed-driver',
    [string]$Argument = '',
    [Parameter(Mandatory = $true)] [string]$Id,
    [switch]$Start
)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$driver = Get-Content -Raw -LiteralPath "$Work\driver.json" | ConvertFrom-Json

function Out-Result($value) { $value | ConvertTo-Json -Depth 6 -Compress }

function Start-Action {
    $run = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Work\installed-driver.ps1`" -Action $Action -Id $Id"
    if ($Argument) { $run += " -Argument `"$Argument`"" }
    $user = "$env:COMPUTERNAME\$env:USERNAME"
    $principal = if ($Action -in 'letters', 'wait-new', 'wait-gone', 'read', 'open-verb', 'ctrl-c') {
        New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    } elseif ($Action -in 'remove-winfsp', 'log-on-at-boot') {
        New-ScheduledTaskPrincipal -UserId SYSTEM -RunLevel Highest # nobody is logged on yet
    } else {
        New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
    }
    $task = @{
        TaskName  = "installed-driver-$Id"
        Action    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $run
        Principal = $principal
        Settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    }
    Register-ScheduledTask @task -Force | Out-Null
    Start-ScheduledTask -TaskName "installed-driver-$Id"
}

function Get-Letters { @([IO.DriveInfo]::GetDrives() | ForEach-Object { $_.Name.Substring(0, 1) }) }

function Wait-Letter([string[]]$Before, [bool]$Appears, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $now = Get-Letters
        $changed = if ($Appears) { @($now | Where-Object { $_ -notin $Before }) } else { @($Before | Where-Object { $_ -notin $now }) }
        if ($changed.Count) { return $changed }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    return @()
}

function Read-Volume([string]$Letter) {
    # Everything on the volume, read the ordinary Windows way.
    $root = "${Letter}:\"
    $files = @{}
    $folders = @()
    foreach ($item in Get-ChildItem -LiteralPath $root -Recurse -Force) {
        $path = $item.FullName.Substring($root.Length).Replace('\', '/')
        if ($item.PSIsContainer) { $folders += $path; continue }
        $files[$path] = (Get-FileHash -LiteralPath $item.FullName -Algorithm SHA256).Hash.ToLower()
    }
    $info = [IO.DriveInfo]::new($Letter)
    $serial = if ((cmd.exe /c "vol ${Letter}:" 2>&1 | Out-String) -match '([0-9A-F]{4}-[0-9A-F]{4})') { $Matches[1] } else { '' }
    return @{ letter = $Letter; files = $files; folders = @($folders | Sort-Object); format = $info.DriveFormat; label = $info.VolumeLabel; serial = $serial }
}

function Get-Footprint {
    # What an uninstall must put back. Compared whole, before and after, so
    # something nobody thought to list is found too.
    $keys = @{}
    foreach ($key in @(
            'HKLM:\SOFTWARE', 'HKLM:\SOFTWARE\WOW6432Node', 'HKCU:\Software',
            'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
            'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall',
            'HKLM:\SOFTWARE\WOW6432Node\WinFsp\Services', 'HKLM:\SOFTWARE\WinFsp\Services',
            'HKLM:\SYSTEM\CurrentControlSet\Services\EventLog\Application',
            'Registry::HKEY_CLASSES_ROOT\SystemFileAssociations',
            'Registry::HKEY_CLASSES_ROOT\SystemFileAssociations\.img',
            'Registry::HKEY_CLASSES_ROOT\SystemFileAssociations\.img\shell',
            'Registry::HKEY_CLASSES_ROOT\Installer\Dependencies')) {
        foreach ($child in @(Get-ChildItem -LiteralPath $key -ErrorAction SilentlyContinue)) {
            $shown = (Get-ItemProperty -LiteralPath $child.PSPath -ErrorAction SilentlyContinue).DisplayName
            $keys["$key\$($child.PSChildName)"] = "$shown"
        }
    }
    $paths = foreach ($folder in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramData, "$env:ProgramData\Package Cache",
            "$env:ProgramData\Microsoft\Windows\Start Menu\Programs", "$env:APPDATA\Microsoft\Windows\Start Menu\Programs")) {
        Get-ChildItem -LiteralPath $folder -Force -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }
    }
    return @{
        services = @(Get-CimInstance Win32_Service | Where-Object { $_.Name -notmatch '_[0-9a-f]{4,8}$' } | ForEach-Object { $_.Name } | Sort-Object)
        keys     = $keys
        paths    = @($paths | Sort-Object)
        path     = @([Environment]::GetEnvironmentVariable('Path', 'Machine') -split ';' | Where-Object { $_ })
    }
}

function Invoke-Setup([string[]]$Arguments) {
    $process = Start-Process -FilePath "$Work\Setup.exe" -ArgumentList ($Arguments + @('/quiet', '/norestart', '/log', "$Work\setup.log")) -PassThru
    if (-not $process.WaitForExit(300000)) {
        $process.Kill()
        throw 'Setup.exe did not finish within 300s'
    }
    if ($process.ExitCode -notin 0, 3010) { throw "Setup.exe exited $($process.ExitCode): $((Get-Content "$Work\setup.log" -Tail 15) -join ' | ')" }
    return $process.ExitCode
}

function Invoke-Action {
    switch ($Action) {
        # --- elevated ------------------------------------------------------
        'log-on-at-boot' {
            # Setting the test up, in place of a person typing a password.
            $password = [guid]::NewGuid().ToString('N') + 'aA1!'
            Set-LocalUser -Name $Argument -Password (ConvertTo-SecureString $password -AsPlainText -Force)
            $key = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon'
            Set-ItemProperty $key AutoAdminLogon '1'
            Set-ItemProperty $key DefaultUserName $Argument
            Set-ItemProperty $key DefaultDomainName $env:COMPUTERNAME
            Set-ItemProperty $key DefaultPassword $password
            Remove-ItemProperty $key AutoLogonCount -ErrorAction SilentlyContinue
            # A first sign-in otherwise stops at the welcome and privacy pages.
            New-Item 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\OOBE' -Force | Out-Null
            Set-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\OOBE' DisablePrivacyExperience 1 -Type DWord
            Set-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' EnableFirstLogonAnimation 0 -Type DWord
            return $true
        }
        'remove-winfsp' {
            # The base guest has WinFsp for other tests; a clean PC does not.
            foreach ($entry in Get-ChildItem 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall') {
                if ((Get-ItemProperty -LiteralPath $entry.PSPath).DisplayName -like 'WinFsp*') {
                    $process = Start-Process msiexec.exe -ArgumentList '/x', $entry.PSChildName, '/qn', '/norestart' -Wait -PassThru
                    if ($process.ExitCode -notin 0, 3010) { throw "removing WinFsp exited $($process.ExitCode)" }
                }
            }
            if (Test-Path 'HKLM:\SOFTWARE\WOW6432Node\WinFsp\Services') { throw 'WinFsp left its registration behind' }
            return $true
        }
        'footprint' { return Get-Footprint }
        'install' {
            $signature = (Get-AuthenticodeSignature "$Work\Setup.exe").Status.ToString()
            $hash = (Get-FileHash "$Work\Setup.exe" -Algorithm SHA256).Hash.ToLower()
            $code = Invoke-Setup @()
            $winfsp = Get-ChildItem 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall' |
                ForEach-Object { Get-ItemProperty -LiteralPath $_.PSPath } | Where-Object { $_.DisplayName -like 'WinFsp*' } | Select-Object -First 1
            if (-not $winfsp) { throw 'Setup.exe did not install WinFsp' }
            $exe = Join-Path $env:ProgramFiles "$($driver.name)\$($driver.exe)"
            if (-not (Test-Path -LiteralPath $exe)) { throw "Setup.exe did not install $exe" }
            return @{ sha256 = $hash; signature = $signature; exit = $code; winfsp = $winfsp.DisplayVersion; exe = (Get-FileHash $exe).Hash.ToLower() }
        }
        'service' {
            $service = Get-CimInstance Win32_Service -Filter "Name='$($driver.service)'"
            if (-not $service) { throw "the $($driver.service) service is missing" }
            return @{ state = $service.State; start = $service.StartMode; uptime = [int]((Get-Date) - (Get-CimInstance Win32_OperatingSystem).LastBootUpTime).TotalSeconds }
        }
        'uninstall' { return Invoke-Setup @('/uninstall') }
        'usb-disk' {
            $disk = Get-Disk | Where-Object SerialNumber -like "*$Argument*"
            if (-not $disk) { return $null }
            return @{ bus = "$($disk.BusType)"; style = "$($disk.PartitionStyle)"; size = $disk.Size }
        }
        # --- at the desktop ------------------------------------------------
        'letters' { return , (Get-Letters) }
        'wait-new' {
            $found = Wait-Letter ($Argument -split ',') $true 180
            if ($found.Count -ne 1) { throw "expected one new drive, found '$($found -join ',')'; before: $Argument, now: $((Get-Letters) -join ',')" }
            return $found[0]
        }
        'wait-gone' {
            if (-not (Wait-Letter @($Argument) $false 180).Count) { throw "${Argument}: is still there" }
            return $true
        }
        'read' { return Read-Volume $Argument }
        'open-verb' {
            # The .img file's own menu, asked of the shell as Explorer asks.
            $before = Get-Letters
            $file = Get-Item -LiteralPath $Argument
            $item = (New-Object -ComObject Shell.Application).NameSpace($file.DirectoryName).ParseName($file.Name)
            $names = @($item.Verbs() | ForEach-Object { $_.Name.Replace('&', '') } | Where-Object { $_ })
            $verb = @($item.Verbs() | Where-Object { $_.Name.Replace('&', '') -eq $driver.menu })
            if ($verb.Count -ne 1) { throw "the menu has no single '$($driver.menu)': $($names -join ' | ')" }
            $verb[0].DoIt()
            $found = @(Wait-Letter $before $true 180)
            if ($found.Count -ne 1) { throw "'$($driver.menu)' mounted no drive within 180s" }
            Start-Sleep -Seconds 1
            return Read-Volume $found[0]
        }
        'ctrl-c' {
            $process = @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($driver.exe)) | Where-Object SessionId -eq (Get-Process -Id $PID).SessionId)
            if ($process.Count -ne 1) { throw "expected one mount process in this session, found $($process.Count)" }
            Add-Type -Namespace Native -Name Console -MemberDefinition @'
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool FreeConsole();
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool AttachConsole(uint pid);
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool SetConsoleCtrlHandler(IntPtr handler, bool add);
[DllImport("kernel32.dll", SetLastError = true)] public static extern bool GenerateConsoleCtrlEvent(uint kind, uint group);
'@
            [Native.Console]::FreeConsole() | Out-Null
            if (-not [Native.Console]::AttachConsole($process[0].Id)) { throw 'could not attach to the mount window' }
            [Native.Console]::SetConsoleCtrlHandler([IntPtr]::Zero, $true) | Out-Null
            if (-not [Native.Console]::GenerateConsoleCtrlEvent(0, 0)) { throw 'could not send Ctrl-C' }
            if (-not (Wait-Letter @($Argument) $false 90).Count) { throw "Ctrl-C did not release ${Argument}:" }
            return $true
        }
        default { throw "no action '$Action'" }
    }
}

if ($Start) { Start-Action; exit 0 }
try { $answer = @{ value = Invoke-Action } } catch { $answer = @{ error = "$_" } }
Out-Result $answer | Set-Content -LiteralPath "$Work\$Id.partial" -Encoding UTF8
Move-Item -LiteralPath "$Work\$Id.partial" -Destination "$Work\$Id.json" -Force
# The ordinary token may not remove its own task; the guest is thrown away.
Unregister-ScheduledTask -TaskName "installed-driver-$Id" -Confirm:$false -ErrorAction SilentlyContinue
