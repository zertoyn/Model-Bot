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
    $process = Get-Process -Id $RootProcessId -ErrorAction SilentlyContinue
    if ($process) {
        Stop-Process -Id $RootProcessId -Force
    }
}

function Test-ControlProcess($ProcessInfo) {
    return (
        $ProcessInfo -and
        $ProcessInfo.ExecutablePath -and
        [string]::Equals(
            [System.IO.Path]::GetFullPath($ProcessInfo.ExecutablePath),
            [System.IO.Path]::GetFullPath($Python),
            [System.StringComparison]::OrdinalIgnoreCase
        ) -and
        $ProcessInfo.CommandLine -and
        $ProcessInfo.CommandLine.Contains("app.control_bot.main")
    )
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
    if (-not $DataDir) {
        $DataDir = "data"
    }
    if (-not [System.IO.Path]::IsPathRooted($DataDir)) {
        $DataDir = Join-Path $ProjectRoot $DataDir
    }
    $RuntimeDir = Join-Path $DataDir "admin\runtime"
    $LogDir = Join-Path $DataDir "admin\logs"
    New-Item -ItemType Directory -Force -Path $RuntimeDir, $LogDir | Out-Null

    $PidFile = Join-Path $RuntimeDir "control.pid"
    $HashFile = Join-Path $RuntimeDir "control.envhash"
    $ProcessIds = @()
    if (Test-Path -LiteralPath $PidFile -PathType Leaf) {
        $PidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
        $TargetPid = 0
        if (-not [int]::TryParse($PidText, [ref]$TargetPid)) {
            throw "Invalid Control Bot PID file: $PidFile"
        }
        $RecordedProcess = Get-CimInstance Win32_Process -Filter "ProcessId = $TargetPid" -ErrorAction SilentlyContinue
        if (Test-ControlProcess $RecordedProcess) {
            $ProcessIds += $TargetPid
        } elseif ($RecordedProcess) {
            Write-Warning "PID file points to another process; it will not be stopped."
        }
    }

    $PythonProcesses = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue
    foreach ($process in $PythonProcesses) {
        if ((Test-ControlProcess $process) -and $ProcessIds -notcontains [int]$process.ProcessId) {
            $ProcessIds += [int]$process.ProcessId
        }
    }

    foreach ($ProcessId in $ProcessIds) {
        Write-Output "Stopping Control Bot and its worker processes (PID $ProcessId)."
        Stop-ManagedProcessTree -RootProcessId $ProcessId
    }
    if ($ProcessIds.Count -gt 0) {
        Start-Sleep -Seconds 2
        foreach ($ProcessId in $ProcessIds) {
            if (Get-Process -Id $ProcessId -ErrorAction SilentlyContinue) {
                throw "Control Bot process $ProcessId did not stop."
            }
        }
    }

    Remove-Item -LiteralPath $PidFile, $HashFile -Force -ErrorAction SilentlyContinue
    $Stdout = Join-Path $LogDir "control.out.log"
    $Stderr = Join-Path $LogDir "control.err.log"
    $Child = Start-Process `
        -FilePath $Python `
        -ArgumentList @("-m", "app.control_bot.main") `
        -WorkingDirectory $ProjectRoot `
        -WindowStyle Hidden `
        -RedirectStandardOutput $Stdout `
        -RedirectStandardError $Stderr `
        -PassThru

    Start-Sleep -Seconds 2
    if (-not (Get-Process -Id $Child.Id -ErrorAction SilentlyContinue)) {
        throw "Control Bot stopped during startup. Check logs in $LogDir."
    }

    Set-Content -LiteralPath $PidFile -Value $Child.Id -NoNewline
    Set-Content -LiteralPath $HashFile -Value (Get-FileHash -LiteralPath $EnvFile -Algorithm SHA256).Hash -NoNewline
    Write-Output "Control Bot restarted (PID $($Child.Id)); its worker bots were restarted with it. Broker and llama-server were left running."
    Write-Output "Logs: $LogDir"
}
finally {
    Pop-Location
}
