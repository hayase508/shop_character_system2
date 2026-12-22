param([switch]$StopMonitoring)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$log = Join-Path $root 'shop-watchdog.log'
$remote = [int]$env:ICHIGO_HTTPS_TUNNEL_REMOTE_PORT
$stopName = 'Local\IchigoCafeMonitorStop_8000'
if ($StopMonitoring) {
    try {
        $eventHandle = [Threading.EventWaitHandle]::OpenExisting($stopName)
        [void]$eventHandle.Set()
        $eventHandle.Dispose()
    } catch [Threading.WaitHandleCannotBeOpenedException] {}
    exit
}

function Write-ShopLog($message) {
    try {
        if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) {
            Move-Item -LiteralPath $log -Destination "$log.old.log" -Force
        }
        Add-Content -LiteralPath $log -Encoding UTF8 -Value "$(Get-Date -Format s) $message"
    } catch { Write-Warning 'Cannot write watchdog log' }
}

function Get-ShopWorker {
    $apps = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match '\s-u\s+-m\s+app\s*$' })
    $launchers = @($apps | Where-Object { $_.ExecutablePath -eq $python })
    if ($launchers.Count -gt 1) { throw 'Multiple shop launchers' }
    if (!$launchers.Count) { return }
    # A Windows venv normally delegates to a child Python process.
    $worker = $apps | Where-Object { $_.ParentProcessId -eq $launchers[0].ProcessId } | Select-Object -First 1
    if ($worker) { return $worker }
    return $launchers[0]
}

function Restart-ShopProcess($worker) {
    $process = Get-Process -Id $worker.ProcessId
    if ([Math]::Abs(($process.StartTime - $worker.CreationDate).TotalSeconds) -gt 1) { throw 'Process changed' }
    Write-ShopLog "Stopping stalled worker $($worker.ProcessId)"
    $process.Kill()
    if (!$process.WaitForExit(5000)) { throw 'Process still stopping' }
}

function Test-ShopHealth {
    try {
        $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/health' -TimeoutSec 5
        if (!$health.reception -or !$health.camera) { return $false }
        if ($script:cameraState -ne $health.camera.status) {
            $script:cameraState = $health.camera.status
            Write-ShopLog "Camera: $script:cameraState"
        }
        return $true
    } catch { return $false }
}

function Repair-ShopServer {
    if (Test-ShopHealth) {
        if (!$script:healthy) { Write-ShopLog 'Server responding' }
        $script:healthy = $true
        $script:failures = 0
        return
    }
    $script:healthy = $false
    $worker = Get-ShopWorker
    if ($worker) {
        $script:failures++
        Write-ShopLog "Server unresponsive ($script:failures/3)"
        if ($script:failures -lt 3) { return }
        if (Test-ShopHealth) { $script:failures = 0; return }
        Restart-ShopProcess $worker
    }
    $script:failures = 0
    if ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains 8000) {
        Write-ShopLog 'Port occupied; leaving listener alone'
        return
    }
    Write-ShopLog 'Starting shop server'
    Start-Process -FilePath $python -ArgumentList '-u -m app' -WorkingDirectory $root -WindowStyle Hidden
}

function Repair-ShopTunnel {
    $manager = $null
    if (![Threading.Mutex]::TryOpenExisting("Local\IchigoCafeHttpsTunnel_v2_$remote", [ref]$manager)) {
        Write-ShopLog 'Starting tunnel manager'
        $arguments = '-NoProfile -ExecutionPolicy Bypass -File "{0}\tools\https_tunnel.ps1" -SshHost "{1}" -SshUser "{2}" -SshKey "{3}" -RemotePort {4} -LocalPort 8000' -f $root,$env:ICHIGO_HTTPS_TUNNEL_HOST,$env:ICHIGO_HTTPS_TUNNEL_USER,$env:ICHIGO_HTTPS_TUNNEL_KEY,$remote
        Start-Process powershell.exe -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden
        return
    }
    $manager.Dispose()
    if (!$script:healthy) { return }
    $key = [Environment]::ExpandEnvironmentVariables($env:ICHIGO_HTTPS_TUNNEL_KEY)
    $destination = "$env:ICHIGO_HTTPS_TUNNEL_USER@$env:ICHIGO_HTTPS_TUNNEL_HOST"
    $check = "curl -fsS --max-time 5 -o /dev/null http://127.0.0.1:$remote/health"
    $arguments = '-o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -o ConnectTimeout=5 -i "{0}" {1} "{2}"' -f $key,$destination,$check
    $probe = Start-Process ssh.exe -ArgumentList $arguments -WindowStyle Hidden -PassThru
    $null = $probe.Handle
    if (!$probe.WaitForExit(12000)) {
        $probe.Kill()
        $script:tunnelHealthy = $false
        Write-ShopLog 'SSH probe timeout'
        $script:tunnelFailures = 0
        return
    }
    $result = $probe.ExitCode
    if ($result -eq 0) {
        if (!$script:tunnelHealthy) { Write-ShopLog 'Tunnel responding' }
        $script:tunnelHealthy = $true
        $script:tunnelFailures = 0
        return
    }
    $script:tunnelHealthy = $false
    Write-ShopLog "Tunnel check failed ($result)"
    if ($result -notin 7,28,52,56) { $script:tunnelFailures = 0; return }
    $script:tunnelFailures++
    if ($script:tunnelFailures -lt 3) { return }
    $forward = "-R 127.0.0.1:$($remote):127.0.0.1:8000 $destination"
    $connections = @(Get-CimInstance Win32_Process -Filter "Name='ssh.exe'" |
        Where-Object {
            $cmd = ([string]$_.CommandLine).Replace('"','').TrimEnd()
            $cmd.Contains($key) -and ($cmd.EndsWith($forward) -or
                $cmd.EndsWith("$forward exec python3 -u - $remote")) -and
                $_.CreationDate -lt (Get-Date).AddSeconds(-25)
        })
    if (!$connections.Count) {
        Write-ShopLog 'No stalled SSH child; manager retrying or connection just started'
        return
    }
    foreach ($connection in $connections) { Restart-ShopProcess $connection }
    $script:tunnelFailures = 0
}

$lock = [Threading.Mutex]::new($false, 'Local\IchigoCafeMonitor_8000')
try { $owned = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
if (!$owned) { $lock.Dispose(); exit }
$stop = [Threading.EventWaitHandle]::new($false, [Threading.EventResetMode]::ManualReset, $stopName)
try {
    Write-ShopLog 'Monitoring started'
    do {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        try { Repair-ShopServer } catch { Write-ShopLog "Server check error: $($_.Exception.Message)" }
        if ($env:ICHIGO_HTTPS_TUNNEL_ENABLED -eq 'true') {
            try { Repair-ShopTunnel } catch { Write-ShopLog "Tunnel check error: $($_.Exception.Message)" }
        }
    } until ($stop.WaitOne([Math]::Max(1000, 30000 - [int]$timer.ElapsedMilliseconds)))
} finally {
    Write-ShopLog 'Monitoring stopped'
    $stop.Dispose()
    $lock.ReleaseMutex()
    $lock.Dispose()
}