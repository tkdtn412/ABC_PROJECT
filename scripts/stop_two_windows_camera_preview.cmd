@echo off
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'ffplay*' -and ($_.CommandLine -like '*Integrated Camera*' -or $_.CommandLine -like '*HD Pro Webcam C920*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
