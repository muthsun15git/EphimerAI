# Multimodal Claw Assistant - Windows setup & launch wizard (Windows PowerShell 5.1+).
# Invoked by setup.bat; mirrors setup.sh.
param(
    [Parameter(Position = 0)][ValidateSet("setup", "start", "stop")][string]$Command = "setup",
    # docker | native  (validated after prompting)
    [string]$Mode = "",
    # local | lan | tailscale | cloudflare
    [string]$Https = "",
    [switch]$Yes
)
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $Root ".env"
$NativePort = 8000
$DockerTunnelPort = 8080
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

function Info($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "!!  $m" -ForegroundColor Yellow }
function Die($m) { Write-Host "xx  $m" -ForegroundColor Red; exit 1 }
function Have($name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }

# ------------------------------------------------------------------ .env helpers
function Get-EnvValue($key) {
    if (-not (Test-Path $EnvFile)) { return "" }
    $line = Get-Content $EnvFile | Where-Object { $_ -match "^$key=" } | Select-Object -Last 1
    if ($line) { return $line.Substring($key.Length + 1) } else { return "" }
}

function Set-EnvValue($key, $value) {
    $lines = @(Get-Content $EnvFile)
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^$key=") { $lines[$i] = "$key=$value"; $found = $true }
    }
    if (-not $found) { $lines += "$key=$value" }
    [IO.File]::WriteAllLines($EnvFile, [string[]]$lines, $Utf8NoBom)
}

function Set-EnvDefault($key, $value) { if (-not (Get-EnvValue $key)) { Set-EnvValue $key $value } }

function New-RandomBytes($n) {
    $bytes = New-Object byte[] $n
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    return $bytes
}
function New-FernetKey { [Convert]::ToBase64String((New-RandomBytes 32)).Replace("+", "-").Replace("/", "_") }
function New-HexSecret { -join ((New-RandomBytes 32) | ForEach-Object { $_.ToString("x2") }) }
function New-AccessCode {
    $alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    -join ((New-RandomBytes 10) | ForEach-Object { $alphabet[$_ % $alphabet.Length] })
}

function Ask($prompt, $default) {
    if ($Yes) { return $default }
    $answer = Read-Host "$prompt [$default]"
    if ([string]::IsNullOrWhiteSpace($answer)) { return $default } else { return $answer.Trim() }
}

function Read-Secret($prompt) {
    $secure = Read-Host $prompt -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

# ------------------------------------------------------------------ prerequisites
function Test-Docker {
    if (-not (Have docker)) { return $false }
    & docker compose version *> $null; if ($LASTEXITCODE -ne 0) { return $false }
    & docker info *> $null; return ($LASTEXITCODE -eq 0)
}

# Returns an array: the command plus any args (e.g. @("py", "-3.12")), or $null.
function Find-Python {
    $candidates = @(@("py", "-3.13"), @("py", "-3.12"), @("python"), @("python3"))
    foreach ($c in $candidates) {
        if (-not (Have $c[0])) { continue }
        $exe = $c[0]; $rest = @($c | Select-Object -Skip 1)
        try {
            & $exe @rest -c "import sys; sys.exit(sys.version_info < (3, 12))" *> $null
            if ($LASTEXITCODE -eq 0) { return , $c }
        } catch { }
    }
    return $null
}

function Test-Node {
    if (-not (Have node)) { return $false }
    return ([int](& node -p "process.versions.node.split('.')[0]") -ge 20)
}

function Select-Mode {
    if ($script:Mode) {
        if ($script:Mode -notin @("docker", "native")) { Die "Mode must be 'docker' or 'native'." }
        return
    }
    $saved = Get-EnvValue "SETUP_MODE"
    if ($saved -and $Command -eq "start") { $script:Mode = $saved; return }
    $docker = Test-Docker; $py = Find-Python; $node = Test-Node
    Info ("Docker: {0}   Python 3.12+: {1}   Node 20+: {2}" -f $(if ($docker) { "yes" } else { "no" }), $(if ($py) { $py -join " " } else { "no" }), $(if ($node) { & node -v } else { "no" }))
    if ($docker) { $default = "docker" }
    elseif ($py -and $node) { $default = "native" }
    else {
        Die ("Need either Docker Desktop running, or Python 3.12+ and Node.js 20+.`n" +
            "     Docker:  https://docs.docker.com/desktop/install/windows-install/`n" +
            "     Python:  winget install Python.Python.3.12`n" +
            "     Node:    winget install OpenJS.NodeJS.LTS")
    }
    if ($saved) { $default = $saved }
    $script:Mode = Ask "Run mode (docker/native)?" $default
    if ($script:Mode -notin @("docker", "native")) { Die "Mode must be 'docker' or 'native'." }
}

# ------------------------------------------------------------------ configuration
function Initialize-Env {
    if (-not (Test-Path $EnvFile)) {
        Copy-Item (Join-Path $Root ".env.example") $EnvFile
        Info "Created .env from .env.example"
    }
    Set-EnvDefault "APP_SECRET" (New-HexSecret)
    Set-EnvDefault "VAULT_KEY" (New-FernetKey)
    Set-EnvDefault "ACCESS_CODE" (New-AccessCode)
    if (-not $Yes) {
        foreach ($k in @("OPENAI_API_KEY", "ANTHROPIC_API_KEY")) {
            if (-not (Get-EnvValue $k)) {
                $v = Read-Secret "Paste $k (optional, Enter to skip - you can add it later at /settings)"
                if ($v) { Set-EnvValue $k $v }
            }
        }
    }
}

function Get-LanIp {
    $ip = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.PrefixOrigin -in @("Dhcp", "Manual") -and $_.IPAddress -notmatch "^(127|169\.254|100\.)" } |
        Sort-Object InterfaceMetric | Select-Object -First 1 -ExpandProperty IPAddress
    return $ip
}

function Get-TailscaleHost {
    if (-not (Have tailscale)) { return $null }
    try {
        $status = (& tailscale status --json) -join "`n" | ConvertFrom-Json
        if ($status.BackendState -ne "Running") { return $null }
        return $status.Self.DNSName.TrimEnd(".")
    } catch { return $null }
}

function Select-Https {
    if ($script:Https) {
        if ($script:Https -notin @("local", "lan", "tailscale", "cloudflare")) { Die "Unknown HTTPS option: $($script:Https)" }
        return
    }
    $saved = Get-EnvValue "SETUP_HTTPS"
    if ($saved -and $Command -eq "start") { $script:Https = $saved; return }
    Write-Host @"

Phones only allow camera/microphone on HTTPS. How should the app be reachable?
  local       this computer only
  lan         other devices on your Wi-Fi via Caddy local TLS (Docker mode; install the root cert on the phone)
  tailscale   any device on your tailnet with a real certificate (recommended for phones)
  cloudflare  a temporary public https://*.trycloudflare.com URL (needs cloudflared)
"@
    $default = if ($saved) { $saved } elseif (Get-TailscaleHost) { "tailscale" } else { "local" }
    $script:Https = Ask "HTTPS option?" $default
    if ($script:Https -eq "lan" -and $script:Mode -ne "docker") {
        Warn "LAN TLS needs Docker mode (Caddy). Use 'tailscale' or 'cloudflare' for phones in native mode."
        $script:Https = Ask "HTTPS option (local/tailscale/cloudflare)?" "local"
    }
    if ($script:Https -notin @("local", "lan", "tailscale", "cloudflare")) { Die "Unknown HTTPS option: $($script:Https)" }
}

function Set-Networking {
    $port = if ($Mode -eq "docker") { $DockerTunnelPort } else { $NativePort }
    $script:TunnelPort = $null
    switch ($Https) {
        "local" {
            if ($Mode -eq "docker") { Set-EnvValue "PUBLIC_URL" "https://localhost"; Set-EnvValue "SITE_ADDRESS" "localhost" }
            else { Set-EnvValue "PUBLIC_URL" "http://localhost:$NativePort" }
        }
        "lan" {
            $ip = Get-LanIp
            if (-not $ip) { $ip = Ask "Could not detect your LAN IP. Enter it:" "" }
            Set-EnvValue "SITE_ADDRESS" "localhost, $ip"
            Set-EnvValue "PUBLIC_URL" "https://$ip"
        }
        "tailscale" {
            $h = Get-TailscaleHost
            if (-not $h) { Die "Tailscale is not running or not logged in. Open Tailscale and sign in first." }
            Set-EnvValue "PUBLIC_URL" "https://$h"
            $script:TunnelPort = $port
        }
        "cloudflare" {
            if (-not (Have cloudflared)) { Die "cloudflared not found. Install: winget install Cloudflare.cloudflared" }
            $script:TunnelPort = $port
        }
    }
    Set-EnvValue "SETUP_MODE" $Mode
    Set-EnvValue "SETUP_HTTPS" $Https
}

function Start-Tunnel {
    if (-not $TunnelPort) { return }
    if ($Https -eq "tailscale") {
        Info "Exposing port $TunnelPort through Tailscale Serve (HTTPS)"
        & tailscale serve --bg $TunnelPort | Out-Null
        if ($LASTEXITCODE -ne 0) { Die "tailscale serve failed. Enable HTTPS certificates in the Tailscale admin console (DNS > HTTPS Certificates)." }
    }
    elseif ($Https -eq "cloudflare") {
        Info "Starting Cloudflare quick tunnel"
        Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        $log = Join-Path $Root ".cloudflared.log"
        Start-Process cloudflared -ArgumentList "tunnel", "--url", "http://localhost:$TunnelPort" -RedirectStandardError $log -WindowStyle Hidden
        $url = $null
        for ($i = 0; $i -lt 30 -and -not $url; $i++) {
            Start-Sleep -Seconds 1
            if (Test-Path $log) {
                $m = Select-String -Path $log -Pattern "https://[a-z0-9-]+\.trycloudflare\.com" | Select-Object -First 1
                if ($m) { $url = $m.Matches[0].Value }
            }
        }
        if (-not $url) { Die "Cloudflare tunnel did not report a URL (see .cloudflared.log)." }
        Set-EnvValue "PUBLIC_URL" $url
    }
}

# ------------------------------------------------------------------ run
function Show-Summary {
    Write-Host ""
    Write-Host "Claw Assistant is starting." -ForegroundColor Cyan
    Write-Host "  Open:         $(Get-EnvValue 'PUBLIC_URL')"
    Write-Host "  Access code:  $(Get-EnvValue 'ACCESS_CODE')"
    if ($Https -eq "lan") {
        Write-Host "  Phone setup:  install Caddy's root certificate on your phone (README > Mobile):"
        Write-Host "                docker compose cp frontend:/data/caddy/pki/authorities/local/root.crt .\caddy-root.crt"
    }
    Write-Host "  On your phone: open the URL, then Share > Add to Home Screen (iOS) or Install app (Android)."
    Write-Host ""
}

function Wait-Healthy($url) {
    for ($i = 0; $i -lt 60; $i++) {
        try { Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3 | Out-Null; return } catch { Start-Sleep -Seconds 2 }
    }
    Warn "Backend did not report healthy at $url yet - check 'docker compose logs backend'."
}

function Start-Docker {
    Info "Building and starting containers"
    Push-Location $Root
    try { & docker compose up -d --build; if ($LASTEXITCODE -ne 0) { Die "docker compose up failed." } }
    finally { Pop-Location }
    Wait-Healthy "http://localhost:$DockerTunnelPort/health"
    Show-Summary
}

function Start-Native {
    $py = Find-Python; if (-not $py) { Die "Python 3.12+ not found (winget install Python.Python.3.12, or activate the conda env from environment.yml)." }
    if (-not (Test-Node)) { Die "Node.js 20+ not found (winget install OpenJS.NodeJS.LTS)." }
    $venv = Join-Path $Root "backend\.venv"
    $venvPy = Join-Path $venv "Scripts\python.exe"
    # Inside an activated (non-base) conda env, install into it instead of a venv.
    if ($env:CONDA_PREFIX -and $env:CONDA_DEFAULT_ENV -ne "base" -and (Test-Path (Join-Path $env:CONDA_PREFIX "python.exe"))) {
        $venvPy = Join-Path $env:CONDA_PREFIX "python.exe"
        Info "Using conda env '$env:CONDA_DEFAULT_ENV'"
    }
    elseif (-not (Test-Path $venvPy)) {
        Info "Creating Python virtualenv"
        $exe = $py[0]; $rest = @($py | Select-Object -Skip 1)
        & $exe @rest -m venv $venv
        if ($LASTEXITCODE -ne 0) { Die "Could not create virtualenv." }
    }
    Info "Installing backend dependencies"
    & $venvPy -m pip install -q --upgrade pip
    & $venvPy -m pip install -q -r (Join-Path $Root "backend\requirements.txt")
    if ($LASTEXITCODE -ne 0) { Die "pip install failed." }

    Info "Building frontend"
    Push-Location (Join-Path $Root "frontend")
    try {
        if (Test-Path "package-lock.json") { & npm ci --no-audit --no-fund } else { & npm install --no-audit --no-fund }
        if ($LASTEXITCODE -ne 0) { Die "npm install failed." }
        & npm run build
        if ($LASTEXITCODE -ne 0) { Die "Frontend build failed." }
    }
    finally { Pop-Location }

    Show-Summary
    Info "Backend on http://localhost:$NativePort  (Ctrl+C to stop)"
    Push-Location (Join-Path $Root "backend")
    # Bound to localhost; tunnels connect from 127.0.0.1, which uvicorn trusts for X-Forwarded-* by default.
    try { & $venvPy -m uvicorn app.main:app --host 127.0.0.1 --port $NativePort --proxy-headers }
    finally { Pop-Location }
}

function Stop-All {
    if ((Get-EnvValue "SETUP_MODE") -eq "docker" -and (Have docker)) { Push-Location $Root; & docker compose down; Pop-Location }
    if ((Get-EnvValue "SETUP_HTTPS") -eq "tailscale" -and (Have tailscale)) { & tailscale serve reset *> $null }
    Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Info "Stopped."
}

switch ($Command) {
    "stop" { Stop-All; exit 0 }
    "start" { if (-not (Test-Path $EnvFile)) { Die "No .env yet - run setup.bat first." } }
    "setup" { Write-Host "Multimodal Claw Assistant setup`n" -ForegroundColor Cyan }
}

if (-not (Test-Path $EnvFile)) { Copy-Item (Join-Path $Root ".env.example") $EnvFile }
Select-Mode
if ($Command -eq "setup") { Initialize-Env }
Select-Https
Set-Networking
Start-Tunnel
if ($Mode -eq "docker") { Start-Docker } else { Start-Native }
