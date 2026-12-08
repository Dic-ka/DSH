@echo off
setlocal
cd /d "%~dp0"
if not exist config.json copy config.example.json config.json >nul
echo ============================================
echo   Companion - local game buddy
echo ============================================
echo Open http://127.0.0.1:7861/ after it starts.
echo Config: config.json   Persona: persona.md
python app.py
pause
