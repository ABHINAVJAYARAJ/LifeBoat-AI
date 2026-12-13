<#
One command to start LifeBoat on Windows (PowerShell 5.1 or later): control plane and terminal.
Usage and modes: DEMO.md, section 5.

  scripts\demo.ps1               Devnet when a payer wallet exists, otherwise OFFLINE CONTINGENCY
  scripts\demo.ps1 -NewWallet    create the Devnet payer wallet, print its address, and exit
  scripts\demo.ps1 -Offline      never use a chain; settlement is the labelled simulated ledger
  scripts\demo.ps1 -Check        start, verify both services answer, then stop (exit 0 = healthy)

Nothing here is paid. The wallet key file is created outside the repository, is never printed and is
never given to the terminal. Devnet is a public test network: no real funds, not mainnet.
#>
param([switch]$NewWallet, [switch]$Offline, [switch]$Check)
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$OnWindows = ($env:OS -eq 'Windows_NT')
$State = Join-Path $Root 'var/demo'
$Logs = Join-Path $State 'logs'
$ApiPort = 8000   # fixed: the terminal's /api proxy (apps/web/vite.config.ts) targets this port
$WebPort = 5173
$Wallet = if ($env:LIFEBOAT_PAYER_KEYPAIR) { $env:LIFEBOAT_PAYER_KEYPAIR } else { Join-Path $HOME '.lifeboat/devnet-payer.json' }
$DevnetRpc = 'https://api.devnet.solana.com'
$DevnetProgram = 'DLJakY5aPt25HH2PZorWzYVLACr7cx1VFYFfSQaQte5H'
$MinLamports = 50000000   # the control plane reports degraded below 0.05 SOL

function Say($text) { Write-Host "demo: $text" }
function Die($text) { Write-Host "demo: $text" -ForegroundColor Red; exit 1 }
function Need($name, $hint) { if (-not (Get-Command $name -ErrorAction SilentlyContinue)) { Die "$name is not installed. $hint" } }
function PortInUse($port) {
  $client = New-Object System.Net.Sockets.TcpClient
  try { $client.Connect('127.0.0.1', $port); return $true } catch { return $false } finally { $client.Close() }
}
function Rpc($url, $method, $params) {
  $body = @{ jsonrpc = '2.0'; id = 1; method = $method; params = $params } | ConvertTo-Json -Depth 6 -Compress
  (Invoke-RestMethod -Uri $url -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 15).result
}

# --- install (first run only) -------------------------------------------------------------------
Need node 'Install Node.js 22.18 or later from https://nodejs.org'
Need npm 'Install Node.js 22.18 or later from https://nodejs.org'
$Py = if ($OnWindows) { Join-Path $Root '.venv\Scripts\python.exe' } else { Join-Path $Root '.venv/bin/python' }
if (-not (Test-Path $Py)) {
  Say 'creating .venv and installing the control plane (first run only)'
  if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 -m venv .venv }
  elseif (Get-Command python -ErrorAction SilentlyContinue) { & python -m venv .venv }
  elseif (Get-Command python3 -ErrorAction SilentlyContinue) { & python3 -m venv .venv }
  else { Die 'Python 3.10 or later is not installed. Install it from https://www.python.org' }
  if ($LASTEXITCODE -ne 0) { Die 'could not create .venv' }
}
# A native command's stderr must not stop the script (Windows PowerShell 5.1 turns it into an error).
$ErrorActionPreference = 'Continue'
& $Py -c 'import lifeboat_control, solders' 2>&1 | Out-Null
$installed = ($LASTEXITCODE -eq 0)
$ErrorActionPreference = 'Stop'
if (-not $installed) {
  & $Py -m pip install --quiet -e '.[chain]'
  if ($LASTEXITCODE -ne 0) { Die 'pip install failed' }
}
if (-not (Test-Path (Join-Path $Root 'apps/web/node_modules/vite'))) {
  Say 'installing the terminal (first run only)'
  Push-Location (Join-Path $Root 'apps/web')
  try { & npm ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) { Die 'npm ci failed' } } finally { Pop-Location }
}

# --- wallet -------------------------------------------------------------------------------------
$AddressOf = 'import json,sys; from solders.keypair import Keypair; print(Keypair.from_bytes(bytes(json.load(open(sys.argv[1])))).pubkey())'
if ($NewWallet) {
  if (Test-Path $Wallet) { Say "a wallet already exists at $Wallet; it was not replaced" }
  else {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Wallet) | Out-Null
    # The empty file is locked to this account first; the key is written into it afterwards.
    # No double quotes in the Python: Windows PowerShell 5.1 strips them from native arguments.
    New-Item -ItemType File -Path $Wallet | Out-Null
    if ($OnWindows) { & icacls $Wallet /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null } else { & chmod 600 $Wallet }
    if ($LASTEXITCODE -ne 0) { Remove-Item -Force $Wallet; Die 'could not restrict access to the wallet file' }
    & $Py -c 'import json,sys; from solders.keypair import Keypair; open(sys.argv[1], chr(119)).write(json.dumps(list(bytes(Keypair()))))' $Wallet
    if ($LASTEXITCODE -ne 0) { Remove-Item -Force $Wallet; Die 'could not create the wallet' }
  }
  $address = & $Py -c $AddressOf $Wallet
  Say "wallet file   $Wallet   (private key: never share, paste or commit this file)"
  Say "address       $address   (public: safe to share)"
  Say 'fund it on Devnet with at least 0.05 SOL: https://faucet.solana.com (choose Devnet, paste the address)'
  Say 'then run scripts\demo.ps1'
  exit 0
}

# --- mode ---------------------------------------------------------------------------------------
$Mode = 'devnet'; $Reason = ''
if ($Offline -or $env:LIFEBOAT_CHAIN_MODE -eq 'offline') { $Mode = 'offline'; $Reason = 'requested' }
elseif (-not (Test-Path $Wallet)) { $Mode = 'offline'; $Reason = "no payer wallet at $Wallet (create one with -NewWallet)" }
if ($Mode -eq 'devnet') {
  $env:LIFEBOAT_CHAIN_MODE = 'devnet'
  if (-not $env:LIFEBOAT_RPC_URL) { $env:LIFEBOAT_RPC_URL = $DevnetRpc }
  if (-not $env:LIFEBOAT_PROGRAM_ID) { $env:LIFEBOAT_PROGRAM_ID = $DevnetProgram }
  $env:LIFEBOAT_NETWORK_ID = '1'
  $env:LIFEBOAT_PAYER_KEYPAIR = $Wallet
  $address = & $Py -c $AddressOf $Wallet
  if ($LASTEXITCODE -ne 0) { Die "the wallet file $Wallet is not a Solana keypair file" }
  try { $lamports = (Rpc $env:LIFEBOAT_RPC_URL 'getBalance' @($address)).value }
  catch { Die "Devnet did not answer at $($env:LIFEBOAT_RPC_URL). Retry, or start with -Offline (simulated settlement)." }
  if ($lamports -lt $MinLamports) {
    Die "wallet $address holds $([math]::Round($lamports / 1e9, 4)) SOL on Devnet; it needs at least 0.05. Fund it at https://faucet.solana.com (Devnet) and retry."
  }
} else {
  $env:LIFEBOAT_CHAIN_MODE = 'offline'
}
if (-not $env:LIFEBOAT_DEMO_UNITS) { $env:LIFEBOAT_DEMO_UNITS = '100' }
$env:LIFEBOAT_DEMO_OPERATOR = '1'

# --- start --------------------------------------------------------------------------------------
foreach ($port in $ApiPort, $WebPort) { if (PortInUse $port) { Die "port $port is in use; stop the process using it (an earlier demo?) and retry" } }
New-Item -ItemType Directory -Force -Path $Logs | Out-Null
Get-ChildItem $State -Filter 'lifeboat.sqlite3*' -ErrorAction SilentlyContinue | Remove-Item -Force
$env:LIFEBOAT_API_TOKEN = & $Py -c 'import secrets; print(secrets.token_urlsafe(32))'
$env:LIFEBOAT_DB = Join-Path $State 'lifeboat.sqlite3'
$env:LIFEBOAT_HOST = '127.0.0.1'
$env:LIFEBOAT_PORT = "$ApiPort"

$Procs = @()
function StopAll {
  foreach ($p in $Procs) {
    if ($p -and -not $p.HasExited) {
      if ($OnWindows) { & taskkill /PID $p.Id /T /F 2>$null | Out-Null } else { Stop-Process -Id $p.Id -ErrorAction SilentlyContinue }
    }
  }
}
function WaitFor($url, $name, $proc) {
  foreach ($i in 1..90) {
    if ($proc.HasExited) { Die "$name stopped while starting; see $Logs" }
    try { Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 3 | Out-Null; return } catch { Start-Sleep -Seconds 1 }
  }
  Die "$name did not answer at $url within 90 s; see $Logs"
}

$code = 0
try {
  $control = Start-Process -FilePath $Py -ArgumentList '-m', 'lifeboat_control' -WorkingDirectory $Root -PassThru -NoNewWindow `
    -RedirectStandardOutput (Join-Path $Logs 'control.log') -RedirectStandardError (Join-Path $Logs 'control.err.log')
  $Procs += $control
  WaitFor "http://127.0.0.1:$ApiPort/health" 'the control plane' $control
  $web = Start-Process -FilePath 'node' -ArgumentList 'node_modules/vite/bin/vite.js', '--host', '127.0.0.1', '--port', "$WebPort", '--strictPort' `
    -WorkingDirectory (Join-Path $Root 'apps/web') -PassThru -NoNewWindow `
    -RedirectStandardOutput (Join-Path $Logs 'web.log') -RedirectStandardError (Join-Path $Logs 'web.err.log')
  $Procs += $web
  WaitFor "http://127.0.0.1:$WebPort/api/health" 'the terminal' $web

  # What settles is what the control plane reports, never what this script chose.
  $health = Invoke-RestMethod -Uri "http://127.0.0.1:$ApiPort/health" -TimeoutSec 30
  Say ''
  Say "  Terminal       http://127.0.0.1:$WebPort   (press Start demonstration)"
  Say "  Control plane  http://127.0.0.1:$ApiPort/health"
  if ($Mode -eq 'devnet') {
    Say "  Chain          DEVNET at $($env:LIFEBOAT_RPC_URL), programme $($env:LIFEBOAT_PROGRAM_ID), payer $address (test network, no real funds)"
    if ($health.settlement_mode -eq 'devnet' -and $health.status -eq 'ok') {
      Say '  Settlement     the control plane reports settlement_mode=devnet, status=ok'
    } else {
      Say "  Settlement     NOT READY: the control plane reports settlement_mode=$($health.settlement_mode), status=$($health.status)."
      Say '                 Do not start a run. Check the wallet balance and Devnet, or restart with -Offline.'
      $code = 1
    }
  } else {
    Say "  Chain          OFFLINE CONTINGENCY: no chain is used ($Reason)"
    Say "  Settlement     SIMULATED: the control plane reports settlement_mode=$($health.settlement_mode)."
    Say '                 Any ledger is the control plane''s own arithmetic; no transaction exists.'
  }
  Say "  Units per run  $($env:LIFEBOAT_DEMO_UNITS)"
  Say "  Negotiation    $(if ($env:FEATHERLESS_API_KEY) { 'Featherless key set' } else { 'no FEATHERLESS_API_KEY: deterministic fallback' }); deterministic policy decides either way"
  Say "  Logs           $Logs"
  if ($Check) { Say 'check: both services answered; stopping' }
  else {
    Say '  Ctrl-C stops everything.'
    while ($true) {
      foreach ($p in $Procs) { if ($p.HasExited) { Say "a service stopped unexpectedly; see $Logs"; $code = 1; break } }
      if ($code -ne 0) { break }
      Start-Sleep -Seconds 1
    }
  }
} finally { StopAll }
exit $code
