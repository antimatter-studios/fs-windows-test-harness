# Unit/regression tests for scripts/vm/matrix-run-lock.ps1.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = Split-Path -Parent $PSScriptRoot
$lockScript = Join-Path $repoRoot 'scripts/vm/matrix-run-lock.ps1'
$workdir = Join-Path ([IO.Path]::GetTempPath()) ("fswth-vm-lock-" + [Guid]::NewGuid())
$capture = Join-Path ([IO.Path]::GetTempPath()) ("fswth-vm-lock-output-" + [Guid]::NewGuid())

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) {
        throw "assertion failed: $Message"
    }
}

function Invoke-Lock {
    param(
        [string]$Action,
        [string]$RunId,
        [string]$Token,
        [string]$Command = '',
        [int]$LeaseSeconds = 300,
        [string]$Nonce = ''
    )

    Remove-Item -LiteralPath $capture -Force -ErrorAction SilentlyContinue
    $extra = @()
    if ($Nonce) { $extra = @('-Nonce', $Nonce) }
    & powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass `
        -File $lockScript `
        -Action $Action `
        -Workdir $workdir `
        -RunId $RunId `
        -OwnerHost 'test-host' `
        -OwnerPid '99999999' `
        -OwnerToken $Token `
        -LeaseSeconds $LeaseSeconds `
        -Command $Command @extra *> $capture
    $exitCode = $LASTEXITCODE
    $output = if (Test-Path -LiteralPath $capture) {
        Get-Content -LiteralPath $capture -Raw
    }
    else {
        ''
    }
    return @{ ExitCode = $exitCode; Output = $output }
}

try {
    $first = Invoke-Lock Acquire 'run-a' 'token-a'
    Assert-True ($first.ExitCode -eq 0) 'the first owner acquires the lock'

    # Acquire makes the owner's staging directory and says so (issue #108):
    # a later "dest open ... No such file or directory" at the helper upload
    # then means the directory was removed after Acquire, not that Acquire
    # returned 0 without running.
    $stagingDir = Join-Path $workdir '.fswth-matrix.lock/token-a'
    Assert-True (Test-Path -LiteralPath $stagingDir -PathType Container) 'Acquire creates the owner staging directory'
    Assert-True ($first.Output -match 'VM matrix lock staging directory exists: ') 'Acquire says the staging directory exists'
    Assert-True ($first.Output.IndexOf('staging directory exists') -lt $first.Output.IndexOf('VM matrix lock acquired')) 'the staging line comes before the acquired line'

    $ownerPath = Join-Path $workdir '.fswth-matrix.lock/owner.json'
    Assert-True (Test-Path -LiteralPath $ownerPath -PathType Leaf) 'owner metadata is written'
    $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    Assert-True ($owner.run_id -eq 'run-a') 'owner metadata records the run id'
    Assert-True ($owner.host -eq 'test-host') 'owner metadata records the host'
    Assert-True ($owner.pid -eq '99999999') 'owner metadata records the untrusted orchestrator pid'

    $contender = Invoke-Lock Acquire 'run-b' 'token-b'
    Assert-True ($contender.ExitCode -eq 73) 'a second owner is rejected'
    Assert-True ($contender.Output -match 'a matrix is already running') 'contention is explained'
    Assert-True ($contender.Output -match 'run_id=run-a') 'contention names the current run'

    # Renew a nearly expired lease without waiting for wall-clock time.
    $owner.renewed_utc = [DateTime]::UtcNow.AddMinutes(-4).ToString('o')
    $owner | ConvertTo-Json | Set-Content -LiteralPath $ownerPath -Encoding UTF8
    $renew = Invoke-Lock Renew 'run-a' 'token-a'
    Assert-True ($renew.ExitCode -eq 0) "live owner renews its lease: $($renew.Output)"
    $renewed = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    Assert-True (([DateTime]::UtcNow - [DateTime]::Parse($renewed.renewed_utc).ToUniversalTime()).TotalSeconds -lt 30) 'renewal refreshes VM time'
    Assert-True ($renewed.token -eq 'token-a' -and $renewed.run_id -eq 'run-a') 'renewal preserves ownership'
    Assert-True (@(Get-ChildItem -LiteralPath (Split-Path -Parent $ownerPath) -Filter '.owner-*.json' -Force).Count -eq 0) 'renewal removes temporary metadata'
    Assert-True ((Invoke-Lock Acquire 'run-b' 'token-b').ExitCode -eq 73) 'renewed lease prevents reclamation'
    $wrongRenew = Invoke-Lock Renew 'run-b' 'token-b'
    Assert-True ($wrongRenew.ExitCode -eq 74) 'non-owner cannot renew'
    $verify = Invoke-Lock Verify 'run-a' 'token-a'
    Assert-True ($verify.ExitCode -eq 0) 'live owner can pass a mutation fence'
    $uploadDir = Join-Path $workdir '.fswth-matrix.lock/token-a'
    Remove-Item -LiteralPath $uploadDir -Force
    Assert-True ((Invoke-Lock PrepareUpload 'run-b' 'token-b').ExitCode -eq 74) 'non-owner cannot prepare an upload'
    Assert-True ((Invoke-Lock PrepareUpload 'run-a' 'token-a').ExitCode -eq 0) 'owner prepares its upload'
    Assert-True (Test-Path -LiteralPath $uploadDir -PathType Container) 'preparation recreates the missing directory'
    $marker = Join-Path $workdir 'mutation.txt'
    $invoke = Invoke-Lock Invoke 'run-a' 'token-a' "Set-Content -LiteralPath '$marker' -Value owned"
    Assert-True ($invoke.ExitCode -eq 0) 'live owner can mutate under the gate'
    Assert-True ((Get-Content -LiteralPath $marker -Raw).Trim() -eq 'owned') 'guarded command ran'

    $wrongRelease = Invoke-Lock Release 'run-b' 'token-b'
    Assert-True ($wrongRelease.ExitCode -eq 74) 'a non-owner cannot release the lock'
    Assert-True (Test-Path -LiteralPath $ownerPath -PathType Leaf) 'failed release preserves the lock'

    $release = Invoke-Lock Release 'run-a' 'token-a'
    Assert-True ($release.ExitCode -eq 0) 'the owner releases the lock'
    Assert-True (-not (Test-Path -LiteralPath (Split-Path -Parent $ownerPath))) 'release removes the lock directory'

    $afterRelease = Invoke-Lock Acquire 'run-b' 'token-b'
    Assert-True ($afterRelease.ExitCode -eq 0) 'a later run can acquire after release'
    $finalRelease = Invoke-Lock Release 'run-b' 'token-b'
    Assert-True ($finalRelease.ExitCode -eq 0) 'the later owner releases cleanly'

    # A command holds the operation gate, so no contender can reclaim while it
    # runs. Its owner must still be live when that command returns.
    Assert-True ((Invoke-Lock Acquire 'long-run' 'long-token' -LeaseSeconds 3).ExitCode -eq 0) 'short lease acquires'
    $long = Invoke-Lock Invoke 'long-run' 'long-token' 'Start-Sleep -Seconds 4' -LeaseSeconds 3
    Assert-True ($long.ExitCode -eq 0) 'long guarded command completes'
    $afterLong = Invoke-Lock Verify 'long-run' 'long-token' -LeaseSeconds 3
    Assert-True ($afterLong.ExitCode -eq 0) "long command preserves its lease: $($afterLong.Output)"
    Assert-True ((Invoke-Lock Release 'long-run' 'long-token' -LeaseSeconds 3).ExitCode -eq 0) 'long command owner releases'

    # Parallel scenarios of one run each go through Invoke. A command that
    # outlasts the gate's 15-second wait must not fail its siblings.
    Assert-True ((Invoke-Lock Acquire 'par-run' 'par-token').ExitCode -eq 0) 'parallel fixture acquires'
    $slow = Start-Job -ScriptBlock {
        param($Script, $Dir)
        & powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass `
            -File $Script -Action Invoke -Workdir $Dir -RunId 'par-run' `
            -OwnerHost test-host -OwnerPid 99999999 -OwnerToken 'par-token' `
            -LeaseSeconds 300 -Command 'Start-Sleep -Seconds 20' *> $null
        $LASTEXITCODE
    } -ArgumentList $lockScript, $workdir
    Start-Sleep -Seconds 3
    $sibling = Invoke-Lock Invoke 'par-run' 'par-token' '$null = 0'
    $slowStillRunning = $slow.State -eq 'Running'
    $slowExit = @($slow | Wait-Job | Receive-Job)
    $slow | Remove-Job
    Assert-True ($sibling.ExitCode -eq 0) "a sibling command runs beside a long one: $($sibling.Output)"
    Assert-True $slowStillRunning 'the sibling finished while the long command was still running'
    Assert-True ($slowExit[-1] -eq 0) 'the long command completes'
    Assert-True ((Invoke-Lock Release 'par-run' 'par-token').ExitCode -eq 0) 'parallel owner releases'

    # Expiry uses the VM clock, not the reported orchestrator PID.
    $old = Invoke-Lock Acquire 'stale' 'stale-token'
    Assert-True ($old.ExitCode -eq 0) 'stale fixture acquires'
    $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    $owner.renewed_utc = [DateTime]::UtcNow.AddMinutes(-20).ToString('o')
    $owner | ConvertTo-Json | Set-Content -LiteralPath $ownerPath -Encoding UTF8
    $recovered = Invoke-Lock Acquire 'replacement' 'new-token'
    Assert-True ($recovered.ExitCode -eq 0) 'expired owner can be replaced'
    Assert-True ((Invoke-Lock Verify 'stale' 'stale-token').ExitCode -eq 74) 'stale owner cannot mutate'
    $staleInvoke = Invoke-Lock Invoke 'stale' 'stale-token' "Set-Content -LiteralPath '$marker' -Value stale"
    Assert-True ($staleInvoke.ExitCode -eq 74) 'stale command is rejected'
    Assert-True ((Get-Content -LiteralPath $marker -Raw).Trim() -eq 'owned') 'stale command made no mutation'
    Assert-True ((Invoke-Lock Renew 'stale' 'stale-token').ExitCode -eq 74) 'stale owner cannot renew'
    Assert-True ((Invoke-Lock Release 'stale' 'stale-token').ExitCode -eq 74) 'stale owner cannot release replacement'
    Assert-True ((Invoke-Lock PrepareUpload 'stale' 'stale-token').ExitCode -eq 74) 'stale owner cannot prepare an upload'
    Assert-True (Test-Path -LiteralPath (Join-Path $workdir '.fswth-matrix.lock/new-token') -PathType Container) 'stale calls preserve the replacement directory'
    Assert-True ((Invoke-Lock Verify 'replacement' 'new-token').ExitCode -eq 0) 'replacement still owns lock'
    Assert-True ((Invoke-Lock Release 'replacement' 'new-token').ExitCode -eq 0) 'replacement releases'

    # Concurrent recovery must have exactly one winner.
    Assert-True ((Invoke-Lock Acquire 'race-old' 'race-old-token').ExitCode -eq 0) 'race fixture acquires'
    $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    $owner.renewed_utc = [DateTime]::UtcNow.AddMinutes(-20).ToString('o')
    $owner | ConvertTo-Json | Set-Content -LiteralPath $ownerPath -Encoding UTF8
    $jobs = 1..6 | ForEach-Object {
        $n = $_
        Start-Job -ScriptBlock {
            param($Script, $Dir, $Number)
            & powershell -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass `
                -File $Script -Action Acquire -Workdir $Dir -RunId "race-$Number" `
                -OwnerHost test-host -OwnerPid 99999999 -OwnerToken "race-token-$Number" `
                -LeaseSeconds 300 *> $null
            $LASTEXITCODE
        } -ArgumentList $lockScript, $workdir, $n
    }
    $results = @($jobs | Wait-Job | Receive-Job)
    $jobs | Remove-Job
    Assert-True (@($results | Where-Object { $_ -eq 0 }).Count -eq 1) 'exactly one contender reclaims'
    Assert-True (@($results | Where-Object { $_ -eq 73 }).Count -eq 5) 'other contenders see a live lease'
    $winner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
    Assert-True ((Invoke-Lock Release $winner.run_id $winner.token).ExitCode -eq 0) 'winner releases'

    foreach ($bad in @('missing', 'corrupt')) {
        Assert-True ((Invoke-Lock Acquire "bad-$bad" "bad-$bad-token").ExitCode -eq 0) "$bad fixture acquires"
        if ($bad -eq 'missing') { Remove-Item -LiteralPath $ownerPath }
        else { Set-Content -LiteralPath $ownerPath -Value '{bad json' }
        $tooSoon = Invoke-Lock Acquire 'too-soon' 'too-soon-token'
        Assert-True ($tooSoon.ExitCode -eq 73) "fresh $bad metadata is fenced: $($tooSoon.Output)"
        if ($bad -eq 'corrupt') {
            (Get-Item -LiteralPath $ownerPath -Force).LastWriteTimeUtc = [DateTime]::UtcNow.AddMinutes(-20)
        }
        (Get-Item -LiteralPath (Split-Path -Parent $ownerPath) -Force).LastWriteTimeUtc = [DateTime]::UtcNow.AddMinutes(-20)
        Assert-True ((Invoke-Lock Acquire "after-$bad" "after-$bad-token").ExitCode -eq 0) "aged $bad metadata recovers"
        Assert-True ((Invoke-Lock Release "after-$bad" "after-$bad-token").ExitCode -eq 0) "aged $bad replacement releases"
    }

    # Every exit ends with the caller's nonce, a refusal as much as a success:
    # run-tests.sh takes exit 0 without it for a PowerShell that was killed.
    Assert-True ($first.Output -notmatch 'fswth-lock') 'no nonce, no confirmation line'
    $acquired = Invoke-Lock Acquire 'nonce-run' 'nonce-token' -Nonce 'a1b2c3'
    Assert-True ($acquired.ExitCode -eq 0 -and $acquired.Output -match '\[fswth-lock\] done a1b2c3\s*$') "Acquire confirms its nonce last: $($acquired.Output)"
    $refused = Invoke-Lock Acquire 'other-run' 'other-token' -Nonce 'd4e5f6'
    Assert-True ($refused.ExitCode -eq 73 -and $refused.Output -match '\[fswth-lock\] done d4e5f6') "a refused Acquire confirms its nonce: $($refused.Output)"
    $verified = Invoke-Lock Verify 'nonce-run' 'nonce-token' -Nonce '0f0f'
    Assert-True ($verified.ExitCode -eq 0 -and $verified.Output -match '\[fswth-lock\] done 0f0f\s*$') 'Verify confirms its nonce'
    $released = Invoke-Lock Release 'nonce-run' 'nonce-token' -Nonce 'beef'
    Assert-True ($released.ExitCode -eq 0 -and $released.Output -match '\[fswth-lock\] done beef\s*$') 'Release confirms its nonce last'

    Write-Output 'vm-lock tests passed'
}
finally {
    Remove-Item -LiteralPath $workdir -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $capture -Force -ErrorAction SilentlyContinue
}
