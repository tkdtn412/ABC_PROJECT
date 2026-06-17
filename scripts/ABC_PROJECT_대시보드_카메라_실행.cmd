@echo off
chcp 65001 >nul
title ABC_PROJECT 대시보드+카메라 실행
echo ABC_PROJECT 대시보드와 카메라를 시작합니다...
wsl.exe -e bash -lc "cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file && bash scripts/start_dashboard_camera_oneclick.sh"
echo.
echo 창을 닫아도 서버는 백그라운드에서 계속 실행될 수 있습니다.
echo 종료하려면 WSL에서: cd /home/jjy_laptop/hrd/ABC_PROJECT/project_file ^&^& bash scripts/stop_dashboard_camera.sh
pause
