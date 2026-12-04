# Regression tests for the unmount kill in scripts/vm/_lib.ps1
# (Invoke-WithMount's finally block, Stop-ProcessTree).
#
# A mount process that has already exited when the op finishes made
# taskkill print "process not found" on stderr; under the library's
# ErrorActionPreference 'Stop' that became a terminating
# NativeCommandError, and a passed op exited 1 (smoke run 47337149160,
# win-rmdir). These cases drive the real Invoke-WithMount in a child
# Windows PowerShell, the shell the op scripts run under over SSH, with
# cmd.exe one-liners standing in for a mount binary.
#
# Windows only: it needs cmd.exe, taskkill.exe and Win32_Process.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$lib = Join-Path $repoRoot 'scripts/vm/_lib.ps1'
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("fswth-vm-lib-kill-" + [Guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) {
        throw "assertion failed: $Message"
    }
}

# The driver runs in its own process because Invoke-WithMount ends with
# `exit $rc`. The op either waits for the fake mount to go away by
# itself (gone), records the live tree and returns (live), or throws
# (fail). Every fake mount's command line carries a marker so the op
# can find it.
$driver = Join-Path $tmp 'driver.ps1'
@'
. $env:FSWTH_TEST_LIB
function Get-Marked {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'cmd.exe' -and $_.CommandLine -and $_.CommandLine.Contains($env:FSWTH_TEST_MARKER)
    })
}
$op = {
    param($DriveLetter)
    switch ($env:FSWTH_TEST_MODE) {
        'gone' {
            $deadline = (Get-Date).AddSeconds(30)
            while ((Get-Marked).Count -gt 0) {
                if ((Get-Date) -gt $deadline) { throw 'the fake mount did not exit by itself' }
                Start-Sleep -Milliseconds 100
            }
            Write-Output 'op ran after the mount exited'
        }
        'live' {
            $deadline = (Get-Date).AddSeconds(30)
            while ($true) {
                $wrapper = Get-Marked | Select-Object -First 1
                $child = if ($wrapper) {
                    Get-CimInstance Win32_Process -Filter "ParentProcessId = $($wrapper.ProcessId)" |
                        Where-Object { $_.Name -eq 'PING.EXE' -or $_.Name -eq 'ping.exe' } |
                        Select-Object -First 1
                }
                if ($child) { break }
                if ((Get-Date) -gt $deadline) { throw 'the fake mount tree did not start' }
                Start-Sleep -Milliseconds 100
            }
            "$($wrapper.ProcessId) $($child.ProcessId)" | Set-Content -LiteralPath $env:FSWTH_TEST_PIDS
            Write-Output 'op ran with the mount alive'
        }
        'fail' {
            $deadline = (Get-Date).AddSeconds(30)
            while ((Get-Marked).Count -gt 0) {
                if ((Get-Date) -gt $deadline) { throw 'the fake mount did not exit by itself' }
                Start-Sleep -Milliseconds 100
            }
            throw 'the op failed on purpose'
        }
    }
}
Invoke-WithMount -BinaryCmd $env:FSWTH_TEST_BINARYCMD -ReadyLine 'FSWTH-READY' `
    -Drive 'Q' -ScriptBlock $op -DiagDir $env:FSWTH_TEST_DIAG
'@ | Set-Content -LiteralPath $driver -Encoding ascii

function Invoke-Case {
    param([string]$Mode, [string]$Tail)
    $marker = "fswth-kill-" + [Guid]::NewGuid().ToString('N')
    $capture = Join-Path $tmp "$Mode.out"
    $env:FSWTH_TEST_LIB = $lib
    $env:FSWTH_TEST_MODE = $Mode
    $env:FSWTH_TEST_MARKER = $marker
    $env:FSWTH_TEST_DIAG = Join-Path $tmp "$Mode-diag"
    $env:FSWTH_TEST_PIDS = Join-Path $tmp "$Mode.pids"
    $env:FSWTH_TEST_BINARYCMD = "echo FSWTH-READY& $Tail & rem $marker"
    # The child writes to stderr when its op fails. Under 'Stop' that
    # stderr, redirected, is a terminating NativeCommandError here too:
    # the same trap this file tests. 'Continue' for this function only
    # sends it to the capture file, and the exit code is checked below.
    $ErrorActionPreference = 'Continue'
    & powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass `
        -File $driver *> $capture
    $exitCode = $LASTEXITCODE
    $output = if (Test-Path -LiteralPath $capture) { Get-Content -LiteralPath $capture -Raw } else { '' }
    if ($null -eq $output) { $output = '' }
    return @{ ExitCode = $exitCode; Output = $output; Pids = $env:FSWTH_TEST_PIDS }
}

try {
    # The mount exits on its own before the kill: the op passed, so the
    # step passes, and taskkill's "not found" does not surface.
    $gone = Invoke-Case 'gone' 'ping -n 3 127.0.0.1'
    Write-Output "gone: exit $($gone.ExitCode)"
    Assert-True ($gone.ExitCode -eq 0) "an op whose mount already exited still passes (exit $($gone.ExitCode)): $($gone.Output)"
    Assert-True ($gone.Output -match 'op ran after the mount exited') "the op ran: $($gone.Output)"
    Assert-True ($gone.Output -notmatch 'NativeCommandError') "taskkill's error does not surface: $($gone.Output)"

    # A live mount is still tree-killed: the cmd.exe wrapper and its child.
    $live = Invoke-Case 'live' 'ping -n 120 127.0.0.1'
    Write-Output "live: exit $($live.ExitCode)"
    Assert-True ($live.ExitCode -eq 0) "an op with a live mount passes (exit $($live.ExitCode)): $($live.Output)"
    $pids = (Get-Content -LiteralPath $live.Pids -Raw).Trim() -split '\s+'
    Assert-True ($pids.Count -eq 2) "the op recorded the wrapper and its child: $pids"
    foreach ($id in $pids) {
        $still = Get-Process -Id ([int]$id) -ErrorAction SilentlyContinue
        if ($still) { Stop-Process -Id ([int]$id) -Force -ErrorAction SilentlyContinue }
        Assert-True (-not $still) "process $id of the mount tree was killed"
    }

    # A failed op still fails, mount gone or not: the exit code is the op's.
    $fail = Invoke-Case 'fail' 'ping -n 3 127.0.0.1'
    Write-Output "fail: exit $($fail.ExitCode)"
    Assert-True ($fail.ExitCode -eq 1) "a failed op exits 1 (exit $($fail.ExitCode)): $($fail.Output)"
    Assert-True ($fail.Output -match 'the op failed on purpose') "the op's own error is reported: $($fail.Output)"

    Write-Output 'vm-lib-kill: all cases passed'
}
finally {
    foreach ($name in 'LIB', 'MODE', 'MARKER', 'DIAG', 'PIDS', 'BINARYCMD') {
        Remove-Item -LiteralPath "Env:FSWTH_TEST_$name" -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}
