param(
    [switch]$TestConnection,
    [switch]$ConfigureFirewall,
    [switch]$EnableRealMode,
    [switch]$EnableSimMode,
    [switch]$StartBridge,
    [switch]$StartWatcher,
    [string]$ControllerHost = "192.168.1.105",
    [int]$ControllerPort = 8500
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = "C:\Users\Rafael\anaconda3\python.exe"
$ConfigPath = Join-Path $Root "config.json"

if (-not (Test-Path $Python)) {
    $Python = "python"
}

if ($ConfigureFirewall) {
    $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $isAdmin) {
        Write-Error "Este comando exige PowerShell aberto como Administrador (clique direito -> Executar como administrador)."
        exit 1
    }
    Write-Host "Abrindo portas TCP 2121-2130 (Receptor FTP + PASV do Keyence LJ-X8000) no Firewall do Windows..." -ForegroundColor Cyan
    $existing = Get-NetFirewallRule -DisplayName "Keyence LJ-X8000 FTP Receiver" -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Remove-NetFirewallRule -DisplayName "Keyence LJ-X8000 FTP Receiver" -ErrorAction Stop | Out-Null
    }
    New-NetFirewallRule -DisplayName "Keyence LJ-X8000 FTP Receiver" -Direction Inbound -Protocol TCP -LocalPort 2121-2130 -Action Allow -ErrorAction Stop | Out-Null
    Write-Host "OK: Regra de firewall criada (TCP 2121-2130)." -ForegroundColor Green
    Get-NetConnectionProfile | Where-Object { $_.InterfaceAlias -match "Wi-Fi|Ethernet" -and $_.NetworkCategory -eq "Public" } | ForEach-Object {
        Set-NetConnectionProfile -InterfaceIndex $_.InterfaceIndex -NetworkCategory Private -ErrorAction SilentlyContinue
        Write-Host "OK: Perfil da rede '$($_.InterfaceAlias)' alterado para Private." -ForegroundColor Green
    }
}

if ($EnableRealMode) {
    $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $cfg.mode = "tcp"
    $cfg.controller_host = $ControllerHost
    $cfg.controller_port = $ControllerPort
    $cfg | ConvertTo-Json -Depth 5 | Set-Content $ConfigPath -Encoding UTF8
    Write-Host "OK: config.json atualizado para mode='tcp' ($ControllerHost`:$ControllerPort)." -ForegroundColor Green
}

if ($EnableSimMode) {
    $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $cfg.mode = "sim"
    $cfg | ConvertTo-Json -Depth 5 | Set-Content $ConfigPath -Encoding UTF8
    Write-Host "OK: config.json atualizado para mode='sim' (simulador offline)." -ForegroundColor Green
}

if ($TestConnection) {
    Write-Host "Testando conexao Ethernet TCP com o LJ-X8000 ($ControllerHost`:$ControllerPort)..." -ForegroundColor Cyan
    & $Python (Join-Path $Root "test_connection.py") --host $ControllerHost --port $ControllerPort
}

if ($StartBridge) {
    Write-Host "Iniciando bridge_server.py (HTTP :8081)..." -ForegroundColor Cyan
    & $Python (Join-Path $Root "bridge_server.py") --config $ConfigPath
}

if ($StartWatcher) {
    Write-Host "Iniciando auto_watcher.py (monitoramento automatico do SD2 do LJ-X8000)..." -ForegroundColor Cyan
    & $Python (Join-Path $Root "auto_watcher.py") --config $ConfigPath
}

if (-not ($TestConnection -or $ConfigureFirewall -or $EnableRealMode -or $EnableSimMode -or $StartBridge -or $StartWatcher)) {
    Write-Host "Uso do setup_lab.ps1 (Keyence LJ-X8000 MCP):" -ForegroundColor Yellow
    Write-Host "  .\setup_lab.ps1 -TestConnection                 # Testa TCP 8500 no LJ-X8000 (192.168.1.105)"
    Write-Host "  .\setup_lab.ps1 -ConfigureFirewall              # (Admin) Libera porta FTP 2121 no Windows"
    Write-Host "  .\setup_lab.ps1 -EnableRealMode                 # Muda config.json para mode='tcp'"
    Write-Host "  .\setup_lab.ps1 -EnableSimMode                  # Volta config.json para mode='sim'"
    Write-Host "  .\setup_lab.ps1 -StartBridge                    # Inicia ponte HTTP :8081"
    Write-Host "  .\setup_lab.ps1 -StartWatcher                   # Monitora SD2 e analisa leituras novas automaticamente"
}
