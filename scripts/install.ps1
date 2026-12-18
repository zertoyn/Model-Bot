param(
    [switch]$SkipAutostart,
    [switch]$NoStart,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$EnvExample = Join-Path $ProjectRoot ".env.example"
$EnvFile = Join-Path $ProjectRoot ".env"
$TaskName = "ModelBot-Autostart"

function Get-PythonCommand {
    $candidates = @(
        @{ File = "py"; Args = @("-3") },
        @{ File = "python"; Args = @() }
    )
    foreach ($candidate in $candidates) {
        $command = Get-Command $candidate.File -ErrorAction SilentlyContinue
        if (-not $command) {
            continue
        }
        $candidateArgs = $candidate.Args
        & $command.Source @candidateArgs --version 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $versionText = & $command.Source @candidateArgs -c "import sys; print('%s.%s' % sys.version_info[:2])"
            $version = [version]$versionText
            if ($version -ge [version]"3.11") {
                return @{ File = $command.Source; Args = @($candidate.Args) }
            }
        }
    }
    throw "Python 3.11+ is required. Install Python from python.org and enable the Python launcher."
}

function Read-SecretValue([string]$Prompt, [switch]$AllowEmpty) {
    while ($true) {
        $secure = Read-Host $Prompt -AsSecureString
        $pointer = [IntPtr]::Zero
        try {
            $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
            $value = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        }
        finally {
            if ($pointer -ne [IntPtr]::Zero) {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
            }
            $secure.Dispose()
        }
        if ($AllowEmpty -or -not [string]::IsNullOrWhiteSpace($value)) {
            return $value
        }
        Write-Warning "Value cannot be empty."
    }
}

function Set-EnvValue([string[]]$Lines, [string]$Name, [string]$Value) {
    $pattern = '^\s*' + [regex]::Escape($Name) + '\s*='
    $replacement = "$Name=$Value"
    for ($index = 0; $index -lt $Lines.Length; $index++) {
        if ($Lines[$index] -match $pattern) {
            $Lines[$index] = $replacement
            return ,$Lines
        }
    }
    return ,($Lines + $replacement)
}

Push-Location $ProjectRoot
try {
    $pythonCommand = Get-PythonCommand
    if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot "pyproject.toml"))) {
        throw "pyproject.toml was not found in $ProjectRoot"
    }

    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Write-Output "Creating Python virtual environment..."
        $pythonArgs = $pythonCommand.Args
        & $pythonCommand.File @pythonArgs -m venv (Join-Path $ProjectRoot ".venv")
        if ($LASTEXITCODE -ne 0) {
            throw "Could not create the virtual environment."
        }
    }

    Write-Output "Installing Model Bot and its dependencies..."
    & $VenvPython -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) {
        throw "Could not upgrade pip."
    }
    & $VenvPython -m pip install -e $ProjectRoot
    if ($LASTEXITCODE -ne 0) {
        throw "Dependency installation failed."
    }

    if (-not (Test-Path -LiteralPath $EnvFile)) {
        Copy-Item -LiteralPath $EnvExample -Destination $EnvFile
    }
    $lines = @(Get-Content -LiteralPath $EnvFile)
    $controlToken = $null
    if ($Force -or -not ($lines | Where-Object { $_ -match '^CONTROL_BOT_TOKEN=.+$' })) {
        $controlToken = Read-SecretValue "Telegram control bot token (from BotFather)"
        if ($controlToken -notmatch '^\d+:[A-Za-z0-9_-]{20,}$') {
            throw "Token format is invalid. No token was written."
        }
        $lines = Set-EnvValue $lines "CONTROL_BOT_TOKEN" $controlToken
    }
    if (-not $controlToken) {
        $tokenLine = $lines | Where-Object { $_ -match '^\s*CONTROL_BOT_TOKEN\s*=' } | Select-Object -First 1
        $controlToken = if ($tokenLine) { ($tokenLine -split '=', 2)[1].Trim() } else { "" }
    }
    if (-not $controlToken) {
        throw "CONTROL_BOT_TOKEN is empty."
    }
    $env:MODEL_BOT_SETUP_TOKEN = $controlToken
    & $VenvPython (Join-Path $ProjectRoot "scripts\validate-telegram-token.py")
    $tokenValidationResult = $LASTEXITCODE
    Remove-Item Env:MODEL_BOT_SETUP_TOKEN -ErrorAction SilentlyContinue
    if ($tokenValidationResult -ne 0) {
        throw "Control bot token validation failed. Get a current token from BotFather and rerun scripts\install.ps1 -Force."
    }

    $ownerLine = $lines | Where-Object { $_ -match '^\s*CONTROL_OWNER_IDS\s*=' } | Select-Object -First 1
    $ownerValue = if ($ownerLine) { ($ownerLine -split '=', 2)[1].Trim() } else { "" }
    if ($Force -or [string]::IsNullOrWhiteSpace($ownerValue)) {
        do {
            $ownerValue = Read-Host "Telegram numeric owner user ID"
            if ($ownerValue -notmatch '^\d+(,\d+)*$') {
                Write-Warning "Enter one or more numeric Telegram user IDs, comma-separated."
            }
        } while ($ownerValue -notmatch '^\d+(,\d+)*$')
        $lines = Set-EnvValue $lines "CONTROL_OWNER_IDS" $ownerValue
    }

    $masterLine = $lines | Where-Object { $_ -match '^\s*MASTER_KEY\s*=' } | Select-Object -First 1
    $masterValue = if ($masterLine) { ($masterLine -split '=', 2)[1].Trim() } else { "" }
    if ([string]::IsNullOrWhiteSpace($masterValue)) {
        $masterValue = (& $VenvPython -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())").Trim()
        if ($LASTEXITCODE -ne 0 -or -not $masterValue) {
            throw "Could not generate the encryption key."
        }
        $lines = Set-EnvValue $lines "MASTER_KEY" $masterValue
    }

    $brokerLine = $lines | Where-Object { $_ -match '^\s*BROKER_ADMIN_TOKEN\s*=' } | Select-Object -First 1
    $brokerValue = if ($brokerLine) { ($brokerLine -split '=', 2)[1].Trim() } else { "" }
    if ([string]::IsNullOrWhiteSpace($brokerValue)) {
        $brokerValue = (& $VenvPython -c "import secrets; print(secrets.token_urlsafe(48))").Trim()
        if ($LASTEXITCODE -ne 0 -or -not $brokerValue) {
            throw "Could not generate the Broker API token."
        }
        $lines = Set-EnvValue $lines "BROKER_ADMIN_TOKEN" $brokerValue
    }

    $dashboardLine = $lines | Where-Object { $_ -match '^\s*DASHBOARD_PASSWORD\s*=' } | Select-Object -First 1
    $dashboardValue = if ($dashboardLine) { ($dashboardLine -split '=', 2)[1].Trim() } else { "" }
    if ([string]::IsNullOrWhiteSpace($dashboardValue)) {
        $dashboardValue = (& $VenvPython -c "import secrets; print(secrets.token_urlsafe(32))").Trim()
        if ($LASTEXITCODE -ne 0 -or -not $dashboardValue) {
            throw "Could not generate the dashboard password."
        }
        $lines = Set-EnvValue $lines "DASHBOARD_PASSWORD" $dashboardValue
    }

    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($EnvFile, $lines, $encoding)
    $currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    & icacls.exe $EnvFile /inheritance:r /grant:r "$($currentUser):(F)" "SYSTEM:(F)" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "Could not restrict .env file permissions. Check the file ACL before continuing."
    }
    $masterValue = $null
    $brokerValue = $null
    $dashboardValue = $null
    $controlToken = $null
    $ownerValue = $null
    $lines = $null

    Write-Output "Configuration saved to .env (ignored by Git). The secrets are not printed."

    if (-not $SkipAutostart) {
        $PowerShell = (Get-Command powershell.exe -ErrorAction Stop).Source
        $StartScript = Join-Path $ProjectRoot "scripts\start-model-bot.ps1"
        $action = New-ScheduledTaskAction `
            -Execute $PowerShell `
            -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$StartScript`"" `
            -WorkingDirectory $ProjectRoot
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
        $settings = New-ScheduledTaskSettingsSet `
            -MultipleInstances IgnoreNew `
            -RestartCount 3 `
            -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero)
        Register-ScheduledTask `
            -TaskName $TaskName `
            -Action $action `
            -Trigger $trigger `
            -Settings $settings `
            -Description "Starts the Model Bot broker and Telegram control bot at user logon." `
            -Force | Out-Null
        Write-Output "Automatic startup is installed for the current Windows user."
    }

    if (-not $NoStart) {
        & (Join-Path $ProjectRoot "scripts\start-model-bot.ps1")
    }

    Write-Output "Done. Configure additional Telegram worker bots from the Control Bot menu."
}
finally {
    Pop-Location
}
