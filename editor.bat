@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "HERE=%~dp0"
set PYTHONIOENCODING=utf-8
REM yt-dlp의 유튜브 추출에 JS 런타임(deno)이 필요하다(없으면 일부 포맷 누락/403 위험).
REM winget 설치본이 Links 별칭 없이 Packages 폴더에만 있어 PATH에 직접 추가한다.
set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Packages\DenoLand.Deno_Microsoft.Winget.Source_8wekyb3d8bbwe;%PATH%"
REM Claude CLI: 네이티브 설치본(.local\bin)과 npm 전역 설치본(%APPDATA%\npm) 위치를 얹는다.
REM 서버(src/highlights.py)가 shutil.which("claude")로 찾으므로 이 프로세스의 PATH에 있어야 한다.
set "PATH=%USERPROFILE%\.local\bin;%APPDATA%\npm;%PATH%"

echo ================================================
echo church-shorts editor
echo http://localhost:5000
echo ================================================
echo.

REM venv가 없으면(다른 PC에서 처음 클론한 경우) 설치부터 안내한다.
if not exist "%HERE%venv\Scripts\python.exe" (
  echo [i] first run on this pc - starting setup...
  call "%HERE%install.bat"
  echo.
  echo [i] setup script finished. run this file again to open the editor.
  pause
  goto :eof
)

REM 코드 자동 업데이트(2026-09-21): "여기서 고친 게 상대방한테도 자동으로 가야지" 요청으로
REM 추가. 매 실행마다 GitHub 최신 코드로 조용히 갱신한다(사용자 영상·설정·비밀키·가상환경은
REM 절대 안 건드림, editor.bat/install.bat 자기 자신도 실행 중 수정 위험 때문에 제외).
REM 오프라인 등으로 실패해도 조용히 넘어가고 에디터 실행은 계속된다.
"%HERE%venv\Scripts\python.exe" "%HERE%scripts\auto_update.py"
if errorlevel 1 (
  echo [i] code updated just now - if the editor was already running, close it and run this file again.
)

REM Claude CLI가 없으면 AI 분석이 안 되므로 미리 알려준다(install.bat이 설치해 준다).
REM 2026-12-28: Claude API 키(secrets\anthropic_api_key.txt 또는 ANTHROPIC_API_KEY)가 있으면 CLI 없이도 돈다.
REM 둘 다 없어도 막지 않고 안내만 한다 - 편집기 첫 화면 '고급 옵션'에서 키를 넣을 수 있다.
where claude >nul 2>&1
if errorlevel 1 (
  if not exist "secrets\anthropic_api_key.txt" (
    if "%ANTHROPIC_API_KEY%"=="" (
      echo [i] Claude Code CLI not found and no Claude API key saved.
      echo     open the editor, click the advanced options, and paste your Claude API key.
    )
  )
)

REM 이미 편집기가 떠 있으면(5000 응답) 브라우저만 연다.
powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://localhost:5000/' -TimeoutSec 2 -UseBasicParsing | Out-Null; exit 0 } catch { exit 1 }"
if not errorlevel 1 (
  echo [i] editor already running. opening browser...
  start "" "http://localhost:5000/"
  goto :end
)

echo [i] starting editor...
start "church-shorts editor" "%HERE%venv\Scripts\python.exe" -m src.web_app

REM 서버가 뜰 때까지 최대 20초 대기 후 브라우저 열기
for /l %%i in (1,1,20) do (
  powershell -NoProfile -Command "try { Invoke-WebRequest -Uri 'http://localhost:5000/' -TimeoutSec 1 -UseBasicParsing | Out-Null; exit 0 } catch { exit 1 }"
  if not errorlevel 1 (
    start "" "http://localhost:5000/"
    echo [ok] editor ready.
    goto :end
  )
  timeout /t 1 >nul
)
echo [!] editor did not respond in time. check the server window.

:end
echo.
pause
