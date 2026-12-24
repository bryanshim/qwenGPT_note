$ErrorActionPreference = "Stop"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "관리자 권한 PowerShell에서 실행하세요."
}

$port = 3000
$allow = "Qwen RAG Chat LAN $port"
$block = "Qwen RAG Chat Block Internet $port"

Get-NetFirewallRule -DisplayName $allow -ErrorAction SilentlyContinue | Remove-NetFirewallRule
Get-NetFirewallRule -DisplayName $block -ErrorAction SilentlyContinue | Remove-NetFirewallRule

# 같은 네트워크(사내망/공유기 내부)의 기기만 접속 허용
New-NetFirewallRule -DisplayName $allow -Direction Inbound -Protocol TCP `
    -LocalPort $port -RemoteAddress LocalSubnet -Action Allow -Profile Any | Out-Null

# 외부 인터넷에서 들어오는 접속은 차단
New-NetFirewallRule -DisplayName $block -Direction Inbound -Protocol TCP `
    -LocalPort $port -RemoteAddress Internet -Action Block -Profile Any | Out-Null

# Caddy HTTPS (https://chat.xxx.kr): 인증서 발급(80)과 접속(443)은 외부에서도 들어와야 함
$https = "Qwen RAG Caddy HTTPS 80-443"
Get-NetFirewallRule -DisplayName $https -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName $https -Direction Inbound -Protocol TCP `
    -LocalPort 80,443 -Action Allow -Profile Any | Out-Null
Write-Output "80/443 포트(Caddy HTTPS) 허용 완료"

$ips = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254*' -and $_.InterfaceAlias -notlike 'vEthernet*' } |
    ForEach-Object { "http://$($_.IPAddress):$port" }

Write-Output "같은 네트워크에서 접속 허용 완료. 접속 주소:"
$ips
