param()

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnvFile = Join-Path $ProjectRoot ".env"
$RuleName = "Model Bot Dashboard LAN"

if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
    throw ".env was not found. Run scripts\install.ps1 first."
}
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Run this script from an elevated PowerShell window to add the scoped firewall rule."
}

$values = @{}
foreach ($line in Get-Content -LiteralPath $EnvFile) {
    if ($line -match '^\s*#' -or $line -notmatch '^\s*([^=]+?)\s*=(.*)$') {
        continue
    }
    $values[$Matches[1].Trim()] = $Matches[2].Trim().Trim('"').Trim("'")
}
$hostAddress = $values["DASHBOARD_HOST"]
$port = 0
$lanCidr = $values["DASHBOARD_LAN_CIDR"]
if ($values["DASHBOARD_ALLOW_LAN"] -ne "true") {
    throw "Set DASHBOARD_ALLOW_LAN=true in .env before opening the LAN firewall rule."
}
$ipAddress = $null
if (-not [System.Net.IPAddress]::TryParse($hostAddress, [ref]$ipAddress)) {
    throw "DASHBOARD_HOST must be set to this computer's private LAN IP address."
}
if ($ipAddress.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork -or
    $ipAddress.ToString() -notmatch '^(10\.|172\.(1[6-9]|2\d|3[01])\.|192\.168\.)') {
    throw "The firewall rule only accepts a private IPv4 dashboard address."
}
if (-not [int]::TryParse($values["DASHBOARD_PORT"], [ref]$port) -or $port -lt 1 -or $port -gt 65535) {
    throw "DASHBOARD_PORT must be a valid TCP port."
}
if ($lanCidr -notmatch '^(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})/\d{1,2}$') {
    throw "DASHBOARD_LAN_CIDR must be a private IPv4 subnet, for example 192.168.1.0/24."
}
$networkParts = $lanCidr.Split("/")
$networkBytes = [System.Net.IPAddress]::Parse($networkParts[0]).GetAddressBytes()
$addressBytes = $ipAddress.GetAddressBytes()
$prefixLength = [int]$networkParts[1]
if ($prefixLength -lt 8 -or $prefixLength -gt 32) {
    throw "DASHBOARD_LAN_CIDR must have a valid private IPv4 prefix."
}
for ($byteIndex = 0; $byteIndex -lt 4; $byteIndex++) {
    $bits = [Math]::Min(8, [Math]::Max(0, $prefixLength - ($byteIndex * 8)))
    $mask = if ($bits -eq 0) { 0 } else { (255 -shl (8 - $bits)) -band 255 }
    if (($networkBytes[$byteIndex] -band $mask) -ne ($addressBytes[$byteIndex] -band $mask)) {
        throw "DASHBOARD_HOST is not inside DASHBOARD_LAN_CIDR."
    }
}
$localAddress = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $hostAddress -ErrorAction SilentlyContinue
if (-not $localAddress) {
    throw "DASHBOARD_HOST is not assigned to an active network interface."
}
$profile = Get-NetConnectionProfile -InterfaceIndex $localAddress.InterfaceIndex -ErrorAction SilentlyContinue
if (-not $profile -or $profile.NetworkCategory -ne "Private") {
    throw "Set the network profile for this LAN interface to Private before allowing inbound access."
}

$rule = Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue
if ($rule) {
    $rule | Set-NetFirewallRule -Enabled True -Profile Private -Direction Inbound -Action Allow
    $rule | Get-NetFirewallPortFilter | Set-NetFirewallPortFilter -Protocol TCP -LocalPort $port
    $rule | Get-NetFirewallAddressFilter | Set-NetFirewallAddressFilter -LocalAddress $hostAddress -RemoteAddress $lanCidr
} else {
    New-NetFirewallRule `
        -DisplayName $RuleName `
        -Direction Inbound `
        -Protocol TCP `
        -LocalAddress $hostAddress `
        -LocalPort $port `
        -RemoteAddress $lanCidr `
        -Profile Private `
        -Action Allow | Out-Null
}
Write-Output "Added a Private-profile firewall rule for TCP $port from $lanCidr to $hostAddress."
