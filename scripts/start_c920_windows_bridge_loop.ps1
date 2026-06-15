# Logitech C920 Windows -> WSL MJPEG bridge with auto-restart.
# Run from WSL via powershell.exe or directly in Windows PowerShell.
# Keeps the camera on Windows and exposes a local/private MJPEG feed for WSL:
#   http://<windows-host-ip>:8090/feed.mjpg from WSL
# Stop with Ctrl+C or by killing the PowerShell/ffmpeg process.

param(
    [string]$CameraName = "HD Pro Webcam C920",
    [int]$Port = 8090,
    [int]$Width = 640,
    [int]$Height = 480,
    [int]$Fps = 30,
    [string]$BindAddress = "0.0.0.0",
    [int]$RestartDelaySeconds = 1
)

$ErrorActionPreference = "Continue"
$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ffmpeg) {
    Write-Error "ffmpeg is not installed on Windows PATH. Install once with: winget install --id Gyan.FFmpeg -e"
    exit 1
}

Write-Host "Checking DirectShow camera names..."
try {
    & ffmpeg -hide_banner -list_devices true -f dshow -i dummy 2>&1 | Select-String -Pattern "video|Camera|Webcam|C920" | ForEach-Object { Write-Host $_ }
} catch {
    # ffmpeg intentionally exits non-zero for device listing; keep going.
    Write-Host "DirectShow listing completed with non-zero ffmpeg exit; continuing."
}
$LASTEXITCODE = 0
Write-Host "Starting restartable MJPEG bridge for '$CameraName' at http://${BindAddress}:$Port/feed.mjpg"
Write-Host "Keep this PowerShell window open while WSL reads the stream. Stop with Ctrl+C."

while ($true) {
    Write-Host "[$(Get-Date -Format o)] ffmpeg bridge waiting for one WSL client..."
    & ffmpeg -hide_banner -loglevel warning `
        -f dshow `
        -video_size "${Width}x${Height}" `
        -framerate $Fps `
        -vcodec mjpeg `
        -i "video=$CameraName" `
        -an -vcodec mjpeg -q:v 5 -f mpjpeg -listen 1 "http://${BindAddress}:$Port/feed.mjpg"
    $exitCode = $LASTEXITCODE
    Write-Host "[$(Get-Date -Format o)] ffmpeg bridge exited with code $exitCode; restarting in $RestartDelaySeconds second(s)."
    Start-Sleep -Seconds $RestartDelaySeconds
}
