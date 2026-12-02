@echo off
cd /d %~dp0
python baemin_reply.py --auto --headless >> run_log.txt 2>&1
