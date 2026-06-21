@echo off
setlocal
REM Starts two independent Windows ffplay preview windows at 640x480@30fps.
REM This is the lowest-latency preview mode; YOLO11 should letterbox/resize these frames to 640 input.

start "ABC Camera A - Integrated 640x480@30" ffplay -hide_banner -loglevel warning -fflags nobuffer -flags low_delay -f dshow -video_size 640x480 -framerate 30 -pixel_format yuyv422 -i video="Integrated Camera"
start "ABC Camera B - C920 640x480@30" ffplay -hide_banner -loglevel warning -fflags nobuffer -flags low_delay -f dshow -video_size 640x480 -framerate 30 -vcodec mjpeg -i video="HD Pro Webcam C920"
