# Помощник «iPhone по кабелю на Windows (бета)»: app\iosusb_helper.py + pymobiledevice3 → папка ios_usb.
#
#   powershell -ExecutionPolicy Bypass -File packaging\build_iosusb.ps1 [-OutDir build-iosusb]
#
# Собирается в своём виртуальном окружении — его зависимости не смешиваются с Takeone. Готовая папка
# появляется в <OutDir>\ios_usb только если собранный помощник прошёл самопроверку (ios_usb.exe selftest);
# иначе её нет, и build_windows.ps1 соберёт Takeone без беты — всё остальное работает как раньше.
param([string]$OutDir = "build-iosusb")
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$Root = Split-Path -Parent $PSScriptRoot
$Out  = if ([IO.Path]::IsPathRooted($OutDir)) { $OutDir } else { Join-Path $Root $OutDir }
$Work = Join-Path $Out "work"
$Pmd  = "pymobiledevice3==11.69.0"   # проверенная версия; новую — только после проверки на iPhone

if (Test-Path $Out) { Remove-Item -Recurse -Force $Out }
New-Item -ItemType Directory -Force $Work | Out-Null

Write-Host "== Окружение для помощника ($Pmd)"
python -m venv (Join-Path $Work "venv")
$Py = Join-Path $Work "venv\Scripts\python.exe"
& $Py -m pip install --quiet --upgrade pip
& $Py -m pip install --quiet $Pmd truststore pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install не удался" }

Write-Host "== PyInstaller"
# Звук декодирует сам Takeone, поэтому FFmpeg (av), numpy и PIL помощнику не нужны: минус ~180 МБ.
& $Py -m PyInstaller --noconfirm --clean --onedir --console --name ios_usb `
    --distpath (Join-Path $Work "dist") --workpath (Join-Path $Work "build") --specpath $Work `
    --collect-all pymobiledevice3 --collect-all pytun_pmd3 --collect-all developer_disk_image `
    --collect-all ipsw_parser --collect-all pmd_pytcp --collect-all pmd_net_addr --collect-all pmd_net_proto `
    --collect-all qh3 --collect-all pyimg4 --collect-all truststore `
    --exclude-module av --exclude-module numpy --exclude-module PIL --exclude-module IPython `
    --exclude-module jedi --exclude-module matplotlib --exclude-module tkinter --exclude-module pytest `
    "$Root\app\iosusb_helper.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller завершился с ошибкой" }

Write-Host "== Самопроверка"
$exe = Join-Path $Work "dist\ios_usb\ios_usb.exe"
$res = & $exe selftest | Out-String
Write-Host $res
if ($LASTEXITCODE -ne 0 -or $res -notmatch "selftest ok") { throw "помощник не прошёл самопроверку" }

Move-Item (Join-Path $Work "dist\ios_usb") (Join-Path $Out "ios_usb")
Remove-Item -Recurse -Force $Work
Write-Host "== Готово: $Out\ios_usb"
