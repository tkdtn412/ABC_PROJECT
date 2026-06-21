$ErrorActionPreference = 'Continue'
$target = Get-PnpDevice -PresentOnly | Where-Object {
    $_.InstanceId -like 'USB\VID_046D&PID_08E5*'
} | Select-Object -First 1
if (-not $target) {
    Write-Output 'second_c920_not_found'
    exit 2
}
Write-Output "resetting $($target.InstanceId)"
Disable-PnpDevice -InstanceId $target.InstanceId -Confirm:$false
Start-Sleep -Seconds 2
Enable-PnpDevice -InstanceId $target.InstanceId -Confirm:$false
Start-Sleep -Seconds 2
Write-Output 'reset_done'
