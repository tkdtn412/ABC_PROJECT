# Windows dual-camera preview for CCTV-style YOLO11 input testing.
# Opens two DirectShow cameras on Windows, letterboxes each feed to a YOLO-sized square,
# stacks them side-by-side, and shows one live ffplay window.
# Default uses the currently available Windows cameras: Integrated Camera + HD Pro Webcam C920.

param(
    [string]$CameraA = "Integrated Camera",
    [string]$CameraB = "HD Pro Webcam C920",
    [int]$YoloSize = 640,
    [int]$Fps = 30,
    [string]$CameraACodec = "yuyv422",
    [string]$CameraBCodec = "mjpeg",
    [switch]$ProbeOnly,
    [int]$ProbeSeconds = 6
)

$ErrorActionPreference = "Stop"

$ffmpeg = Get-Command ffmpeg -ErrorAction SilentlyContinue
if (-not $ffmpeg) { throw "ffmpeg is not installed on Windows PATH." }

$filter = "[0:v]fps=$Fps,scale=${YoloSize}:${YoloSize}:force_original_aspect_ratio=decrease,pad=${YoloSize}:${YoloSize}:(ow-iw)/2:(oh-ih)/2,setsar=1[a];" +
          "[1:v]fps=$Fps,scale=${YoloSize}:${YoloSize}:force_original_aspect_ratio=decrease,pad=${YoloSize}:${YoloSize}:(ow-iw)/2:(oh-ih)/2,setsar=1[b];" +
          "[a][b]hstack=inputs=2,fps=$Fps,format=yuv420p[out]"

$commonArgs = @(
    "-hide_banner",
    "-thread_queue_size", "1024",
    "-f", "dshow", "-rtbufsize", "256M",
    "-video_size", "${YoloSize}x480", "-framerate", "$Fps", "-pixel_format", $CameraACodec,
    "-i", "video=$CameraA",
    "-thread_queue_size", "1024",
    "-f", "dshow", "-rtbufsize", "256M",
    "-video_size", "${YoloSize}x480", "-framerate", "$Fps", "-vcodec", $CameraBCodec,
    "-i", "video=$CameraB",
    "-filter_complex", $filter,
    "-map", "[out]"
)

Write-Host "Dual Windows camera preview"
Write-Host "  Camera A: $CameraA ($CameraACodec, ${YoloSize}x480 @ ${Fps}fps -> ${YoloSize}x${YoloSize} letterbox)"
Write-Host "  Camera B: $CameraB ($CameraBCodec, ${YoloSize}x480 @ ${Fps}fps -> ${YoloSize}x${YoloSize} letterbox)"
Write-Host "  Output: $($YoloSize * 2)x$YoloSize @ ${Fps}fps side-by-side"

if ($ProbeOnly) {
    $target = [Math]::Max(1, $Fps * $ProbeSeconds)
    Write-Host "Probe mode: expecting at least $target stacked frames in $ProbeSeconds seconds for ${Fps}fps target."
    & ffmpeg @commonArgs "-t" "$ProbeSeconds" "-an" "-f" "null" "-"
    exit $LASTEXITCODE
}

& ffmpeg @commonArgs "-an" "-f" "sdl" "ABC_PROJECT dual Windows cameras - YOLO${YoloSize} input preview"
