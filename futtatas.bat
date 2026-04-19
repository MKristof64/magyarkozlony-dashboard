@echo off
setlocal
cd /d "%~dp0"
echo Magyar Kozlony AI dashboard inditasa...
echo.
echo A bongeszo automatikusan megnyilik.
echo A leallitashoz zard be ezt az ablakot vagy nyomj Ctrl+C.
echo.
py "%~dp0magyarkozlony_ai.py" dashboard --port 8788 --open-browser %*
