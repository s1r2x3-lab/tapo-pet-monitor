@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在拉取最新映像並重建寵物監控容器...
docker compose pull
docker compose up -d --build
echo.
echo 更新完成！
pause
