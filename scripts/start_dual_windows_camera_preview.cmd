@echo off
setlocal
REM ABC_PROJECT dual Windows camera preview for YOLO11-style 640x640 inputs.
REM Current available Windows devices: Integrated Camera + HD Pro Webcam C920.

ffmpeg -hide_banner -thread_queue_size 1024 -f dshow -rtbufsize 256M -video_size 640x480 -framerate 30 -pixel_format yuyv422 -i video="Integrated Camera" -thread_queue_size 1024 -f dshow -rtbufsize 256M -video_size 640x480 -framerate 30 -vcodec mjpeg -i video="HD Pro Webcam C920" -filter_complex "[0:v]fps=30,scale=640:640:force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2,setsar=1[a];[1:v]fps=30,scale=640:640:force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2,setsar=1[b];[a][b]hstack=inputs=2,fps=30,format=yuv420p[out]" -map "[out]" -an -f nut - | ffplay -hide_banner -loglevel warning -fflags nobuffer -flags low_delay -window_title "ABC_PROJECT dual Windows cameras - YOLO11 640 preview" -
