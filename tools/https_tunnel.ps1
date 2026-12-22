param(
    [Parameter(Mandatory = $true)][string]$SshHost,
    [Parameter(Mandatory = $true)][string]$SshUser,
    [Parameter(Mandatory = $true)][string]$SshKey,
    [int]$RemotePort = 8766,
    [int]$LocalPort = 8000
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($SshHost -notmatch '^[A-Za-z0-9.-]+$') { throw "Invalid SSH host" }
if ($SshUser -notmatch '^[A-Za-z0-9._-]+$') { throw "Invalid SSH user" }
if ($RemotePort -lt 1024 -or $RemotePort -gt 65535) { throw "Invalid remote port" }
if ($LocalPort -lt 1 -or $LocalPort -gt 65535) { throw "Invalid local port" }

$expandedKey = [Environment]::ExpandEnvironmentVariables($SshKey)
if (-not [IO.Path]::IsPathRooted($expandedKey)) {
    $expandedKey = Join-Path (Split-Path -Parent $PSScriptRoot) $expandedKey
}
$expandedKey = [IO.Path]::GetFullPath($expandedKey)
if (-not (Test-Path -LiteralPath $expandedKey -PathType Leaf)) {
    throw "SSH private key was not found: $expandedKey"
}

$sshCommand = (Get-Command ssh.exe -ErrorAction Stop).Source
# Use a versioned name so a stale inherited handle from an older launcher
# cannot prevent the repaired tunnel manager from starting until reboot.
$mutexName = "Local\IchigoCafeHttpsTunnel_v2_$RemotePort"
$mutex = [Threading.Mutex]::new($false, $mutexName)
$ownsMutex = $false
try {
    $ownsMutex = $mutex.WaitOne(0)
}
catch [Threading.AbandonedMutexException] {
    # A previously terminated tunnel left the mutex abandoned. The current
    # process owns it after this exception and may safely reconnect.
    $ownsMutex = $true
}
if (-not $ownsMutex) {
    Write-Output "[HTTPS] Tunnel manager is already running for remote port $RemotePort."
    $mutex.Dispose()
    exit 0
}

$sshArguments = @(
    "-i", $expandedKey,
    "-o", "BatchMode=yes",
    "-o", "IdentitiesOnly=yes",
    "-o", "StrictHostKeyChecking=accept-new",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=10",
    "-o", "ServerAliveCountMax=2",
    "-o", "ConnectTimeout=6",
    "-o", "ControlMaster=no",
    "-o", "ControlPath=none",
    "-T",
    "-R", "127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort}",
    "${SshUser}@${SshHost}"
)

try {
    Write-Output "[HTTPS] Tunnel manager started: ${SshUser}@${SshHost} remote=$RemotePort local=$LocalPort"
    while ($true) {
        $guard = Get-Content -Raw -Encoding ASCII -LiteralPath "$PSScriptRoot\tunnel_guard.py"
        $guard | & $sshCommand @sshArguments "exec python3 -u - $RemotePort"
        $code = $LASTEXITCODE
        $message = "[HTTPS] port=$RemotePort SSH exited with code $code; reconnecting in 3 seconds."
        Write-Warning $message
        try {
            $log = Join-Path (Split-Path -Parent $PSScriptRoot) "tunnel-$RemotePort.log"
            if ((Test-Path $log) -and (Get-Item $log).Length -gt 1MB) {
                Move-Item -LiteralPath $log -Destination "$log.old.log" -Force
            }
            Add-Content -LiteralPath $log -Encoding UTF8 -Value "$(Get-Date -Format s) $message"
        } catch { Write-Warning "Cannot write tunnel log" }
        Start-Sleep -Seconds 3
    }
}
finally {
    if ($ownsMutex) {
        $mutex.ReleaseMutex()
    }
    $mutex.Dispose()
}
