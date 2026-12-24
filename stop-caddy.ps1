$caddy = Get-Process -Name caddy* -ErrorAction SilentlyContinue
if ($caddy) { $caddy | Stop-Process -Force; Write-Output "Caddy 종료" } else { Write-Output "실행 중인 Caddy가 없습니다." }
