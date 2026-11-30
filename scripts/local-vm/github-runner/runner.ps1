# Runs inside a throwaway guest started by `local-vm.py run`: installs the
# pinned GitHub Actions runner, takes exactly one job with the just-in-time
# configuration in job.json, then copies the runner's logs to the results.
$ErrorActionPreference = 'Stop'
$job = Get-Content -Raw job.json | ConvertFrom-Json
Remove-Item job.json
$root = 'C:\actions-runner'
$zipName = Split-Path -Leaf $job.url
$baked = Join-Path $root 'fswth-zip.txt'
if ((Test-Path $baked) -and ((Get-Content $baked) -eq $zipName)) {
    Write-Output "Using the actions runner $($job.version) installed in the base"
} else {
    $zip = Join-Path $env:TEMP 'actions-runner.zip'
    Write-Output "Downloading actions runner $($job.version)"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -UseBasicParsing -Uri $job.url -OutFile $zip
    $hash = (Get-FileHash -Algorithm SHA256 $zip).Hash.ToLowerInvariant()
    if ($hash -ne $job.sha256) { throw "actions runner hash $hash, expected $($job.sha256)" }
    New-Item -ItemType Directory -Force $root | Out-Null
    Expand-Archive -Path $zip -DestinationPath $root -Force
    Remove-Item $zip
}
if ($job.dns_search) {
    # Cluster service names (the runner gate's claim URL) resolve as in a Linux pod.
    Set-DnsClientGlobalSetting -SuffixSearchList @($job.dns_search)
}
if ($job.env) {
    foreach ($property in $job.env.PSObject.Properties) {
        [Environment]::SetEnvironmentVariable($property.Name, $property.Value, 'Process')
    }
}
# A shared compile cache, when the launcher configured one: Rust builds go
# through sccache, so a job compiles only what no earlier job compiled.
$sccache = 'C:\Program Files\sccache\sccache.exe'
$cached = $env:SCCACHE_BUCKET -and -not $env:RUSTC_WRAPPER -and (Test-Path $sccache)
if ($cached) {
    $env:RUSTC_WRAPPER = $sccache
    # Started here, outside the job, so the runner's orphan-process cleanup
    # does not stop it and its statistics cover the whole job.
    $env:SCCACHE_IDLE_TIMEOUT = '0'
    & $sccache --start-server
    if ($LASTEXITCODE) {
        Write-Output "sccache did not start (exit $LASTEXITCODE); building without the cache"
        Remove-Item Env:RUSTC_WRAPPER
        $cached = $false
    } else {
        Write-Output "Compile cache: sccache, bucket $env:SCCACHE_BUCKET"
    }
}
if ($job.hook) {
    Copy-Item -Recurse -Force (Join-Path $PWD 'hooks') 'C:\fswth-hooks'
    $env:ACTIONS_RUNNER_HOOK_JOB_STARTED = Join-Path 'C:\fswth-hooks' $job.hook
}
$started = Get-Date
Write-Output "Runner starting at $($started.ToString('o'))"
try {
    & "$root\run.cmd" --jitconfig $job.jitconfig
    $code = $LASTEXITCODE
} finally {
    Write-Output "Runner exited with $code after $([int]((Get-Date) - $started).TotalSeconds)s"
    if ($cached) {
        & $sccache --show-stats 2>&1 | Tee-Object -FilePath (Join-Path $env:FSWTH_RESULTS 'sccache-stats.txt')
    }
    if (Test-Path "$root\_diag") {
        Copy-Item -Recurse "$root\_diag" (Join-Path $env:FSWTH_RESULTS 'runner-diag')
    }
}
exit $code
