@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
echo GeoLocator verification > verify_log.txt
echo date=%DATE% %TIME% >> verify_log.txt
.venv\Scripts\python.exe -V >> verify_log.txt 2>&1
echo py_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe -m compileall -q -x "(\.venv|dist|build|assets)" . >> verify_log.txt 2>&1
echo compile_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_address.py >> verify_log.txt 2>&1
echo test_address_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_cancel.py >> verify_log.txt 2>&1
echo test_cancel_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_coarse.py >> verify_log.txt 2>&1
echo test_coarse_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_coords.py >> verify_log.txt 2>&1
echo test_coords_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_fallback_msg.py >> verify_log.txt 2>&1
echo test_fallback_msg_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_geo_rank.py >> verify_log.txt 2>&1
echo test_geo_rank_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_geomap.py >> verify_log.txt 2>&1
echo test_geomap_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_llm_mock.py >> verify_log.txt 2>&1
echo test_llm_mock_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_llm_cancel.py >> verify_log.txt 2>&1
echo test_llm_cancel_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_llm_retry.py >> verify_log.txt 2>&1
echo test_llm_retry_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ocr_zoom.py >> verify_log.txt 2>&1
echo test_ocr_zoom_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ocrvision.py >> verify_log.txt 2>&1
echo test_ocrvision_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ranked.py >> verify_log.txt 2>&1
echo test_ranked_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_revzones.py >> verify_log.txt 2>&1
echo test_revzones_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_settings_key.py >> verify_log.txt 2>&1
echo test_settings_key_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ui_ranked.py >> verify_log.txt 2>&1
echo test_ui_ranked_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ui_verify.py >> verify_log.txt 2>&1
echo test_ui_verify_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_verify.py >> verify_log.txt 2>&1
echo test_verify_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ui_upgrade.py >> verify_log.txt 2>&1
echo test_ui_upgrade_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_ui_stale_map.py >> verify_log.txt 2>&1
echo test_ui_stale_map_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_dnd.py >> verify_log.txt 2>&1
echo test_dnd_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_e2e.py --no-rev >> verify_log.txt 2>&1
echo test_e2e_exit=%ERRORLEVEL% >> verify_log.txt
.venv\Scripts\python.exe test_gui_flow.py >> verify_log.txt 2>&1
echo test_gui_flow_exit=%ERRORLEVEL% >> verify_log.txt
echo done >> verify_log.txt
findstr /C:"_exit=" verify_log.txt
pause
