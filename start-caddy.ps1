$ErrorActionPreference = "Stop"

$configPath = Join-Path $PSScriptRoot "Caddyfile"
$logDir = Join-Path $PSScriptRoot "data\caddy"
New-Item -ItemType Directory -Force $logDir | Out-Null
$logPath = Join-Path $logDir "caddy.log"
$errorLogPath = Join-Path $logDir "caddy-error.log"

$caddyPath = $null
foreach ($candidate in @((Join-Path $PSScriptRoot "caddy.exe"), "C:\Caddy\caddy.exe", "C:\Caddy\caddy_windows_amd64.exe")) {
    if (Test-Path $candidate) { $caddyPath = $candidate; break }
}
if (-not $caddyPath) {
    $cmd = Get-Command caddy.exe -ErrorAction SilentlyContinue
    if ($cmd) { $caddyPath = $cmd.Source }
}
if (-not $caddyPath) { throw "caddy.exe를 찾을 수 없습니다. C:\Caddy 에 두거나 PATH에 추가하세요." }

$listeners = Get-NetTCPConnection -LocalPort 443 -State Listen -ErrorAction SilentlyContinue
if ($listeners) {
    foreach ($ownerId in ($listeners | Select-Object -ExpandProperty OwningProcess -Unique)) {
        $owner = Get-Process -Id $ownerId -ErrorAction SilentlyContinue
        if ($owner -and $owner.ProcessName -like "caddy*") {
            Write-Output "Caddy가 이미 443 포트에서 실행 중입니다. 설정을 다시 읽습니다."
            & $caddyPath reload --config $configPath
            exit $LASTEXITCODE
        }
    }
    throw "443 포트를 다른 프로그램이 사용 중입니다."
}

& $caddyPath validate --config $configPath
if ($LASTEXITCODE -ne 0) { throw "Caddyfile 설정 오류" }

Start-Process -FilePath $caddyPath `
    -ArgumentList ('run --config "{0}"' -f $configPath) `
    -WorkingDirectory $PSScriptRoot `
    -RedirectStandardOutput $logPath `
    -RedirectStandardError $errorLogPath `
    -WindowStyle Hidden

for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 1
    if (Get-NetTCPConnection -LocalPort 443 -State Listen -ErrorAction SilentlyContinue) {
        Write-Output "Caddy 실행 완료: https://chat.xxx.kr  (로그: $errorLogPath)"
        exit 0
    }
}
throw "Caddy가 443 포트를 열지 못했습니다. $errorLogPath 를 확인하세요."
