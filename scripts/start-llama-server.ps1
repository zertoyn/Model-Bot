param(
    [string]$Server = ".\llama-server.exe",
    [string]$Model = ".\models\model.gguf",
    [int]$Port = 9912,
    [int]$ContextSize = 8192
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Server -PathType Leaf)) {
    throw "llama-server executable not found: $Server"
}
if (-not (Test-Path -LiteralPath $Model -PathType Leaf)) {
    throw "GGUF model not found: $Model"
}
if ($Port -lt 1 -or $Port -gt 65535) {
    throw "Port must be between 1 and 65535"
}

& $Server --host 127.0.0.1 --port $Port --model $Model --ctx-size $ContextSize
if ($LASTEXITCODE -ne 0) {
    throw "llama-server exited with code $LASTEXITCODE"
}
