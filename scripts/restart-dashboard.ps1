$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectRoot ".env"
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw ".env was not found. Run scripts\install.ps1 first."
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Project virtual environment was not found. Run scripts\install.ps1 first."
}

function Stop-ManagedProcessTree([int]$RootProcessId) {
    $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $RootProcessId" -ErrorAction SilentlyContinue
    foreach ($child in $children) {
        Stop-ManagedProcessTree -RootProcessId ([int]$child.ProcessId)
    }
    if (Get-Process -Id $RootProcessId -ErrorAction SilentlyContinue) {
        Stop-Process -Id $RootProcessId -Force
    }
}

Push-Location $ProjectRoot
try {
    foreach ($line in Get-Content -LiteralPath $EnvFile) {
        if ($line -match '^\s*#' -or $line -notmatch '^\s*([^=]+?)\s*=(.*)$') {
            continue
        }
        $name = $Matches[1].Trim()
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'")))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }

    $DataDir = [Environment]::GetEnvironmentVariable("BASE_DATA_DIR", "Process")
    if (-not $DataDir) { $DataDir = "data" }
    if (-not [System.IO.Path]::IsPathRooted($DataDir)) { $DataDir = Join-Path $ProjectRoot $DataDir }
    $RuntimeDir = Join-Path $DataDir "admin\runtime"
    $LogDir = Join-Path $DataDir "admin\logs"
    New-Item -ItemType Directory -Force -Path $RuntimeDir, $LogDir | Out-Null
    $PidFile = Join-Path $RuntimeDir "dashboard.pid"
    $HashFile = Join-Path $RuntimeDir "dashboard.envhash"
    $Port = [Environment]::GetEnvironmentVariable("DASHBOARD_PORT", "Process")
    if (-not $Port) { $Port = "8091" }
    $PortNumber = 0
    if (-not [int]::TryParse($Port, [ref]$PortNumber) -or $PortNumber -lt 1 -or $PortNumber -gt 65535) {
        throw "DASHBOARD_PORT must be a valid TCP port."
    }

    if (Test-Path -LiteralPath $PidFile -PathType Leaf) {
        $ProcessId = 0
        $PidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
        if (-not [int]::TryParse($PidText, [ref]$ProcessId)) {
            throw "Invalid dashboard PID file: $PidFile"
        }
        $Process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
        if ($Process) {
            $IsExpectedPython = $Process.ExecutablePath -and [string]::Equals(
                [System.IO.Path]::GetFullPath($Process.ExecutablePath),
                [System.IO.Path]::GetFullPath($Python),
                [System.StringComparison]::OrdinalIgnoreCase
            )
            if (-not ($IsExpectedPython -and $Process.CommandLine -and $Process.CommandLine.Contains("app.dashboard.main"))) {
                throw "Dashboard PID file points to another process; it will not be stopped."
            }
            Stop-ManagedProcessTree -RootProcessId $ProcessId
            Start-Sleep -Seconds 2
            if (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) {
                throw "Dashboard process $ProcessId did not stop."
            }
        }
        Remove-Item -LiteralPath $PidFile -Force
    }

    $ExistingListener = Get-NetTCPConnection -State Listen -LocalPort $PortNumber -ErrorAction SilentlyContinue
    if ($ExistingListener) {
        throw "Port $PortNumber is already in use by an unmanaged process; it was not stopped."
    }

    $Stdout = Join-Path $LogDir "dashboard.out.log"
    $Stderr = Join-Path $LogDir "dashboard.err.log"
    $Child = Start-Process `
        -FilePath $Python `
        -ArgumentList @("-m", "app.dashboard.main") `
        -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $Stdout `
        -RedirectStandardError $Stderr `
        -PassThru
    Start-Sleep -Seconds 3
    if (-not (Get-Process -Id $Child.Id -ErrorAction SilentlyContinue)) {
        if (Test-Path -LiteralPath $Stderr) { Get-Content -LiteralPath $Stderr -Tail 30 }
        throw "Dashboard stopped during startup. Check logs in $LogDir."
    }
    if (-not (Get-NetTCPConnection -State Listen -LocalPort $PortNumber -ErrorAction SilentlyContinue)) {
        throw "Dashboard process started but did not listen on port $PortNumber. Check $Stderr."
    }
    Set-Content -LiteralPath $PidFile -Value $Child.Id -NoNewline
    Set-Content -LiteralPath $HashFile -Value (Get-FileHash -LiteralPath $EnvFile -Algorithm SHA256).Hash -NoNewline
    Write-Output "Dashboard restarted (PID $($Child.Id)) on port $PortNumber. Broker and Telegram bots were left running."
}
finally {
    Pop-Location
}
