param(
    [string]$ServerUrl = $env:ANALYSIS_SERVER_URL,
    [string]$CameraId = $env:CAMERA_ID,
    [string]$CameraName = $env:CAMERA_NAME,
    [string]$CameraLocation = $env:CAMERA_LOCATION,
    [int]$DeviceIndex = 0,
    [switch]$ProbeCamera,
    [switch]$CaptureFrame,
    [string]$CaptureDir = $env:CAMERA_CAPTURE_DIR,
    [switch]$WindowsDshow,
    [string]$WindowsDeviceName = $env:CAMERA_WINDOWS_DEVICE_NAME,
    [string]$FfmpegCmd = $env:FFMPEG_CMD,
    [switch]$ListWindowsCameras,
    [switch]$DevCameraCheck,
    [switch]$Heartbeat,
    [switch]$DetectMetadata,
    [switch]$SyncSettings,
    [double]$MotionScore = 0.0,
    [double]$ObstructionScore = 0.0,
    [switch]$Loop
)

if (-not $ServerUrl) { $ServerUrl = "http://127.0.0.1:9620" }
if (-not $CameraId) { $CameraId = "laptop-cam-1" }
if (-not $CameraName) { $CameraName = "노트북 카메라" }
if (-not $CameraLocation) { $CameraLocation = "Windows laptop" }
if (-not $FfmpegCmd) { $FfmpegCmd = "ffmpeg" }

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir
$Sender = Join-Path $ProjectRoot "scripts\camera_sender.py"

$ArgsList = @(
    $Sender,
    "--server-url", $ServerUrl,
    "--camera-id", $CameraId,
    "--name", $CameraName,
    "--location", $CameraLocation,
    "--device-index", $DeviceIndex
)

if ($ProbeCamera) { $ArgsList += "--probe-camera" }
if ($WindowsDshow) { $ArgsList += "--windows-dshow" }
if ($WindowsDeviceName) { $ArgsList += @("--windows-device-name", $WindowsDeviceName) }
if ($FfmpegCmd) { $ArgsList += @("--ffmpeg-cmd", $FfmpegCmd) }
if ($ListWindowsCameras) { $ArgsList += "--list-windows-cameras" }
if ($DevCameraCheck) { $ArgsList += "--dev-camera-check" }
if ($CaptureFrame) {
    $ArgsList += "--capture-frame"
    if ($CaptureDir) { $ArgsList += @("--capture-dir", $CaptureDir) }
}
if ($Heartbeat) { $ArgsList += "--heartbeat" }
if ($DetectMetadata) { $ArgsList += @("--detect-metadata", "--motion-score", $MotionScore, "--obstruction-score", $ObstructionScore) }
if ($SyncSettings) { $ArgsList += "--sync-settings" }
if ($Loop) { $ArgsList += "--loop" }

Write-Host "ABC_ROAD_CCTV camera sender starting (metadata-only API; optional local private frame capture)"
Write-Host "Server: $ServerUrl"
Write-Host "Camera: $CameraId"
python @ArgsList
