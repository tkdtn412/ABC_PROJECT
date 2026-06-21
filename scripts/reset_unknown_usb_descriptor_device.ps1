$ErrorActionPreference = 'Continue'
$target = Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -like 'USB\VID_0000&PID_0002*' -or
    $_.FriendlyName -like '*장치 설명자 요청 실패*' -or
    $_.FriendlyName -like '*Device Descriptor Request Failed*'
} | Select-Object -First 1
if (-not $target) {
    Write-Output 'unknown_descriptor_device_not_found'
    exit 2
}
Write-Output "resetting $($target.InstanceId)"
Disable-PnpDevice -InstanceId $target.InstanceId -Confirm:$false
Start-Sleep -Seconds 3
Enable-PnpDevice -InstanceId $target.InstanceId -Confirm:$false
Start-Sleep -Seconds 5
Write-Output 'reset_done'
