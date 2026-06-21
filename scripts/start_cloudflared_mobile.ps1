<#
.SYNOPSIS
  Start a privacy-safe Cloudflare Quick Tunnel for the ABC_PROJECT mobile dashboard.

.DESCRIPTION
  This helper exposes ONLY the existing local mobile dashboard/API at
  http://127.0.0.1:9510 through a temporary trycloudflare.com URL.

  It is intentionally limited to synthetic/aggregate/status data. It does not
  start or enable live camera streaming, does not bind the dashboard to 0.0.0.0,
  and does not serve the repository root or any private capture folder.

  Start the local server from WSL first when needed:
    HOST=127.0.0.1 PORT=9510 EVENT_FEED_MODE=synthetic ./scripts/start_mobile_test_server.sh

  Then run this script from Windows PowerShell:
    powershell -ExecutionPolicy Bypass -File scripts/start_cloudflared_mobile.ps1
#>
[CmdletBinding()]
param(
    [string]$LocalUrl = "http://127.0.0.1:9510",
    [switch]$SkipLocalValidation,
    [switch]$SkipPublicValidation,
    [int]$StartupTimeoutSeconds = 45,
    [string]$WslProjectPath = "/home/jjy_laptop/hrd/ABC_PROJECT/project_file"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$AllowedLocalUrl = "http://127.0.0.1:9510"
$ForbiddenLocalFragments = @("0.0.0.0", "file://", "/home/", "/mnt/", "C:\Users", "ABC_PROJECT_PRIVATE")
$ForbiddenResponsePattern = "/home/|/mnt/|C:\\Users|ABC_PROJECT_PRIVATE|file://|Bearer |ffmpeg -f dshow|\.jpg|\.jpeg|\.png|\.bmp|\.webp|\.mp4|\.avi|\.mov|\.mkv|\.webm"

function Fail([string]$Message) {
    Write-Error $Message
    exit 1
}

function Invoke-TextRequest([string]$Url) {
    try {
        return Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 15
    }
    catch {
        Fail "요청 실패: $Url — $($_.Exception.Message)"
    }
}

function Assert-NoForbiddenResponse([string]$Content, [string]$Label) {
    if ($Content -match $ForbiddenResponsePattern) {
        Fail "개인정보/미디어 금지 패턴 감지: $Label"
    }
}

function Assert-LocalUrlSafe([string]$Url) {
    if ($Url.TrimEnd("/") -ne $AllowedLocalUrl) {
        Fail "Cloudflare 터널 upstream은 $AllowedLocalUrl 만 허용됩니다. 입력값: $Url"
    }
    foreach ($fragment in $ForbiddenLocalFragments) {
        if ($Url -like "*$fragment*") {
            Fail "터널 upstream에 허용되지 않는 경로/호스트 조각이 포함되어 있습니다: $fragment"
        }
    }
}

function Test-LocalDashboardPrivacy([string]$BaseUrl) {
    Write-Host "[ABC_PROJECT] 로컬 대시보드 privacy-safe 사전 점검: $BaseUrl"

    $home = Invoke-TextRequest "$($BaseUrl.TrimEnd('/'))/"
    if ($home.StatusCode -ne 200 -or $home.Content -notmatch "ABC_PROJECT") {
        Fail "로컬 모바일 대시보드가 정상 응답하지 않습니다. 먼저 scripts/start_mobile_test_server.sh 를 실행하세요."
    }
    Assert-NoForbiddenResponse $home.Content "local html"

    $events = Invoke-TextRequest "$($BaseUrl.TrimEnd('/'))/api/v1/road-hazard-events"
    Assert-NoForbiddenResponse $events.Content "local road-hazard-events"
    $eventsJson = $events.Content | ConvertFrom-Json
    if ($eventsJson.privacy.contains_real_camera_pixels -ne $false -or
        $eventsJson.privacy.contains_private_paths -ne $false -or
        $eventsJson.privacy.publishable -ne $true) {
        Fail "road-hazard-events privacy flags가 public-safe 상태가 아닙니다."
    }

    $status = Invoke-TextRequest "$($BaseUrl.TrimEnd('/'))/api/v1/project-status"
    Assert-NoForbiddenResponse $status.Content "local project-status"
    $statusJson = $status.Content | ConvertFrom-Json
    if ($statusJson.privacy.contains_real_camera_pixels -ne $false -or
        $statusJson.privacy.contains_private_paths -ne $false -or
        $statusJson.privacy.publishable -ne $true) {
        Fail "project-status privacy flags가 public-safe 상태가 아닙니다."
    }

    try {
        Invoke-WebRequest -Uri "$($BaseUrl.TrimEnd('/'))/api/v1/cctv-stream" -UseBasicParsing -TimeoutSec 15 | Out-Null
        Fail "cctv-stream은 기본적으로 403이어야 하는데 성공 응답을 반환했습니다."
    }
    catch {
        $response = $_.Exception.Response
        if ($null -eq $response -or [int]$response.StatusCode -ne 403) {
            Fail "cctv-stream 기본 차단 검증 실패: $($_.Exception.Message)"
        }
    }

    Write-Host "[ABC_PROJECT] 로컬 사전 점검 통과: synthetic/aggregate/status only, cctv-stream 403"
}

function Get-CloudflaredLaunchSpec() {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($null -ne $cmd) {
        return [pscustomobject]@{
            FilePath = $cmd.Source
            ArgumentList = @("tunnel", "--url", $AllowedLocalUrl)
            Mode = "native"
        }
    }

    $wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
    if ($null -ne $wsl) {
        $linuxCommand = 'export PATH="$HOME/.hermes/profiles/manager/home/bin:$PATH"; cd ' + "'" + $WslProjectPath + "'" + ' 2>/dev/null || true; cloudflared tunnel --url ' + $AllowedLocalUrl
        return [pscustomobject]@{
            FilePath = $wsl.Source
            ArgumentList = @("bash", "-lc", $linuxCommand)
            Mode = "wsl"
        }
    }

    Fail "cloudflared 명령을 찾지 못했습니다. Windows PATH에 cloudflared를 설치하거나 WSL의 cloudflared를 사용할 수 있게 wsl.exe를 활성화하세요."
}

Assert-LocalUrlSafe $LocalUrl

if (-not $SkipLocalValidation) {
    Test-LocalDashboardPrivacy $LocalUrl
}

$launchSpec = Get-CloudflaredLaunchSpec
Write-Host "[ABC_PROJECT] Cloudflare Quick Tunnel 시작"
Write-Host "[ABC_PROJECT] 실행 모드: $($launchSpec.Mode)"
Write-Host "[ABC_PROJECT] upstream: $AllowedLocalUrl"
Write-Host "[ABC_PROJECT] 공개 범위: synthetic/aggregate/status only; live camera/frame/video 없음"

$outFile = [System.IO.Path]::GetTempFileName()
$errFile = [System.IO.Path]::GetTempFileName()
$process = $null
try {
    $process = Start-Process -FilePath $launchSpec.FilePath `
        -ArgumentList $launchSpec.ArgumentList `
        -NoNewWindow `
        -RedirectStandardOutput $outFile `
        -RedirectStandardError $errFile `
        -PassThru

    $publicUrl = $null
    $deadline = (Get-Date).AddSeconds($StartupTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($process.HasExited) {
            $combined = ((Get-Content -Raw -ErrorAction SilentlyContinue $outFile) + "`n" + (Get-Content -Raw -ErrorAction SilentlyContinue $errFile))
            Fail "cloudflared가 URL 생성 전에 종료되었습니다.`n$combined"
        }
        $combined = ((Get-Content -Raw -ErrorAction SilentlyContinue $outFile) + "`n" + (Get-Content -Raw -ErrorAction SilentlyContinue $errFile))
        $match = [regex]::Match($combined, "https://[A-Za-z0-9-]+\.trycloudflare\.com")
        if ($match.Success) {
            $publicUrl = $match.Value
            break
        }
        Start-Sleep -Milliseconds 500
    }

    if (-not $publicUrl) {
        Fail "제한 시간 내 trycloudflare.com URL을 찾지 못했습니다."
    }

    Write-Host "[ABC_PROJECT] 모바일 테스트 링크: $publicUrl/"
    Write-Host "[ABC_PROJECT] 프로젝트 대시보드: $publicUrl/project"
    Write-Host "[ABC_PROJECT] 헤르메스 현황: $publicUrl/hermes"

    if (-not $SkipPublicValidation) {
        $wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
        if ($null -ne $wsl) {
            Write-Host "[ABC_PROJECT] WSL check_mobile_link.sh 공개 링크 검증 실행"
            $bashCommand = "cd '$WslProjectPath' && LOCAL_URL='$AllowedLocalUrl/' ./scripts/check_mobile_link.sh '$publicUrl/'"
            & $wsl.Source bash -lc $bashCommand
            if ($LASTEXITCODE -ne 0) {
                Fail "공개 링크 privacy/mobile smoke check 실패"
            }
        }
        else {
            Write-Warning "wsl.exe를 찾지 못해 공개 링크 자동 검증은 건너뜁니다. WSL에서 ./scripts/check_mobile_link.sh '$publicUrl/' 를 실행하세요."
        }
    }

    Write-Host "[ABC_PROJECT] Ctrl+C로 터널을 종료할 때까지 대기합니다."
    while (-not $process.HasExited) {
        Start-Sleep -Seconds 1
    }
}
finally {
    if ($null -ne $process -and -not $process.HasExited) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $outFile, $errFile
}
