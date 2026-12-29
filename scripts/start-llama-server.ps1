param(
    [string]$Server,
    [string]$Model,
    [string]$Mmproj,
    [int]$Port,
    [int]$ContextSize,
    [switch]$MmprojAuto
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectRoot ".env"

if (Test-Path -LiteralPath $EnvFile -PathType Leaf) {
    foreach ($line in Get-Content -LiteralPath $EnvFile) {
        if ($line -match '^\s*#' -or $line -notmatch '^\s*([^=]+?)\s*=(.*)$') { continue }
        $name = $Matches[1].Trim()
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'")))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}

if (-not $Server) { $Server = [Environment]::GetEnvironmentVariable("LLAMA_SERVER_EXE", "Process") }
if (-not $Server) { $Server = ".\llama-server.exe" }
if (-not $Model) { $Model = [Environment]::GetEnvironmentVariable("LLAMA_MODEL_PATH", "Process") }
if (-not $Model) { $Model = ".\models\model.gguf" }
if (-not $Mmproj) { $Mmproj = [Environment]::GetEnvironmentVariable("LLAMA_MMPROJ_PATH", "Process") }
if (-not $Port) {
    $ConfiguredPort = [Environment]::GetEnvironmentVariable("LLAMA_PORT", "Process")
    $Port = if ($ConfiguredPort) { [int]$ConfiguredPort } else { 9912 }
}
if (-not $ContextSize) {
    $ConfiguredContext = [Environment]::GetEnvironmentVariable("LLAMA_CTX_SIZE", "Process")
    $ContextSize = if ($ConfiguredContext) { [int]$ConfiguredContext } else { 8192 }
}
if (-not $MmprojAuto -and [Environment]::GetEnvironmentVariable("LLAMA_MMPROJ_AUTO", "Process") -eq "true") { $MmprojAuto = $true }
if (-not [System.IO.Path]::IsPathRooted($Server)) { $Server = Join-Path $ProjectRoot $Server }
if (-not [System.IO.Path]::IsPathRooted($Model)) { $Model = Join-Path $ProjectRoot $Model }
if ($Mmproj -and -not [System.IO.Path]::IsPathRooted($Mmproj)) { $Mmproj = Join-Path $ProjectRoot $Mmproj }

if (-not (Test-Path -LiteralPath $Server -PathType Leaf)) {
    throw "llama-server executable not found: $Server"
}
if (-not (Test-Path -LiteralPath $Model -PathType Leaf)) {
    throw "GGUF model not found: $Model"
}
if ($Mmproj -and -not (Test-Path -LiteralPath $Mmproj -PathType Leaf)) {
    throw "Multimodal projector not found: $Mmproj"
}
if ($Port -lt 1 -or $Port -gt 65535) {
    throw "Port must be between 1 and 65535"
}

$Arguments = @("--host", "127.0.0.1", "--port", $Port, "--model", $Model, "--ctx-size", $ContextSize)
if ($Mmproj) { $Arguments += @("--mmproj", $Mmproj) }
if ($MmprojAuto) { $Arguments += "--mmproj-auto" }
& $Server @Arguments
if ($LASTEXITCODE -ne 0) {
    throw "llama-server exited with code $LASTEXITCODE"
}
