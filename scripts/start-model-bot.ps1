param(
    [switch]$Stop,
    [switch]$RestartBroker
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectRoot ".env"

if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw ".env was not found. Run scripts\install.ps1 first."
}

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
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
    $EnvHash = (Get-FileHash -LiteralPath $EnvFile -Algorithm SHA256).Hash

    $Units = @(
        @{ Name = "broker"; Module = "app.broker.main" },
        @{ Name = "control"; Module = "app.control_bot.main" },
        @{ Name = "dashboard"; Module = "app.dashboard.main" }
    )
    $StartLlama = [Environment]::GetEnvironmentVariable("AUTO_START_LLAMA", "Process")
    if ($StartLlama -eq "true" -or $Stop) {
        $LlamaServer = [Environment]::GetEnvironmentVariable("LLAMA_SERVER_EXE", "Process")
        $LlamaModel = [Environment]::GetEnvironmentVariable("LLAMA_MODEL_PATH", "Process")
        $LlamaMmproj = [Environment]::GetEnvironmentVariable("LLAMA_MMPROJ_PATH", "Process")
        $LlamaMmprojAuto = [Environment]::GetEnvironmentVariable("LLAMA_MMPROJ_AUTO", "Process")
        $LlamaPort = [Environment]::GetEnvironmentVariable("LLAMA_PORT", "Process")
        $LlamaContext = [Environment]::GetEnvironmentVariable("LLAMA_CTX_SIZE", "Process")
        if (-not $LlamaPort) { $LlamaPort = "9912" }
        if (-not $LlamaContext) { $LlamaContext = "8192" }
        if (-not $LlamaServer) { $LlamaServer = ".\llama-server.exe" }
        if (-not $LlamaModel) { $LlamaModel = ".\models\model.gguf" }
        if (-not [System.IO.Path]::IsPathRooted($LlamaServer)) { $LlamaServer = Join-Path $ProjectRoot $LlamaServer }
        if (-not [System.IO.Path]::IsPathRooted($LlamaModel)) { $LlamaModel = Join-Path $ProjectRoot $LlamaModel }
        if ($LlamaMmproj -and -not [System.IO.Path]::IsPathRooted($LlamaMmproj)) { $LlamaMmproj = Join-Path $ProjectRoot $LlamaMmproj }
        if ($StartLlama -eq "true") {
            if (-not (Test-Path -LiteralPath $LlamaServer -PathType Leaf)) {
                throw "AUTO_START_LLAMA=true but llama-server executable was not found: $LlamaServer"
            }
            if (-not (Test-Path -LiteralPath $LlamaModel -PathType Leaf)) {
                throw "AUTO_START_LLAMA=true but GGUF model was not found: $LlamaModel"
            }
            if ($LlamaMmproj -and -not (Test-Path -LiteralPath $LlamaMmproj -PathType Leaf)) {
                throw "LLAMA_MMPROJ_PATH points to a file that was not found: $LlamaMmproj"
            }
        }
        $LlamaArgs = @("--host", "127.0.0.1", "--port", $LlamaPort, "--model", $LlamaModel, "--ctx-size", $LlamaContext)
        if ($LlamaMmproj) { $LlamaArgs += @("--mmproj", $LlamaMmproj) }
        if ($LlamaMmprojAuto -eq "true") { $LlamaArgs += "--mmproj-auto" }
        $Units = @(
            @{ Name = "llama"; File = $LlamaServer; Args = $LlamaArgs },
            @{ Name = "broker"; Module = "app.broker.main" },
            @{ Name = "control"; Module = "app.control_bot.main" },
            @{ Name = "dashboard"; Module = "app.dashboard.main" }
        )
    }

    if ($Stop) {
        foreach ($unit in $Units) {
            $PidFile = Join-Path $RuntimeDir "$($unit.Name).pid"
            if (Test-Path -LiteralPath $PidFile) {
                $ProcessId = 0
                $PidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
                if ([int]::TryParse($PidText, [ref]$ProcessId)) {
                    $Process = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
                    $ExpectedCommand = if ($unit.Module) { $unit.Module } else { [System.IO.Path]::GetFileName($unit.File) }
                    if ($Process -and $Process.CommandLine -and $Process.CommandLine.Contains($ExpectedCommand)) {
                        Stop-ManagedProcessTree -RootProcessId $ProcessId
                    }
                }
                Remove-Item -LiteralPath $PidFile -Force
            }
            $HashFile = Join-Path $RuntimeDir "$($unit.Name).envhash"
            if (Test-Path -LiteralPath $HashFile) {
                Remove-Item -LiteralPath $HashFile -Force
            }
        }
        Write-Output "Model Bot services stopped."
        return
    }

    foreach ($unit in $Units) {
        $PidFile = Join-Path $RuntimeDir "$($unit.Name).pid"
        if (Test-Path -LiteralPath $PidFile) {
            $ExistingPid = 0
            $PidText = (Get-Content -LiteralPath $PidFile -Raw).Trim()
            if ([int]::TryParse($PidText, [ref]$ExistingPid)) {
                $Process = Get-CimInstance Win32_Process -Filter "ProcessId = $ExistingPid" -ErrorAction SilentlyContinue
                $ExpectedCommand = if ($unit.Module) { $unit.Module } else { [System.IO.Path]::GetFileName($unit.File) }
                if ($Process -and $Process.CommandLine -and $Process.CommandLine.Contains($ExpectedCommand)) {
                    $HashFile = Join-Path $RuntimeDir "$($unit.Name).envhash"
                    $PreviousHash = if (Test-Path -LiteralPath $HashFile) {
                        (Get-Content -LiteralPath $HashFile -Raw).Trim()
                    } else {
                        ""
                    }
                    if ($PreviousHash -eq $EnvHash -and -not ($RestartBroker -and $unit.Name -eq "broker")) {
                        Write-Output "$($unit.Name) is already running (PID $ExistingPid)."
                        continue
                    }
                    Write-Output "$($unit.Name) configuration changed; restarting it."
                    Stop-ManagedProcessTree -RootProcessId $ExistingPid
                }
            }
            Remove-Item -LiteralPath $PidFile -Force
        }

        $Stdout = Join-Path $LogDir "$($unit.Name).out.log"
        $Stderr = Join-Path $LogDir "$($unit.Name).err.log"
        $Executable = if ($unit.Module) { $Python } else { $unit.File }
        $Arguments = if ($unit.Module) {
            @("-m", $unit.Module)
        } else {
            @($unit.Args | ForEach-Object {
                if ($_ -match '\s') { '"' + $_.Replace('"', '\"') + '"' } else { $_ }
            })
        }
        $Child = Start-Process `
            -FilePath $Executable `
            -ArgumentList $Arguments `
            -WorkingDirectory $ProjectRoot `
            -WindowStyle Hidden `
            -RedirectStandardOutput $Stdout `
            -RedirectStandardError $Stderr `
            -PassThru
        Set-Content -LiteralPath $PidFile -Value $Child.Id -NoNewline
        Set-Content -LiteralPath (Join-Path $RuntimeDir "$($unit.Name).envhash") -Value $EnvHash -NoNewline
        Write-Output "Started $($unit.Name) (PID $($Child.Id)). Logs: $LogDir"
    }
}
finally {
    Pop-Location
}
