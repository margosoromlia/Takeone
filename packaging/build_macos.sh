#!/usr/bin/env bash
# Сборка Takeone для macOS: Takeone.app и образ Takeone-<версия>-macOS-<arch>.dmg
#
#   bash packaging/build_macos.sh
#
# Нужно: Python 3.10+ с tkinter (python.org или actions/setup-python), Xcode Command Line Tools.
# Собирается под архитектуру текущего Mac (Apple Silicon → arm64, Intel → x86_64).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="$ROOT/build"
BIN="$BUILD/bin"
SCRCPY="v5.0.1"
ARCH="$(uname -m)"
case "$ARCH" in
  arm64) SARCH=aarch64 ;;
  x86_64) SARCH=x86_64 ;;
  *) echo "неизвестная архитектура $ARCH" >&2; exit 1 ;;
esac
VERSION="$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$ROOT/app/takeone.py")"
PY="${PYTHON:-python3}"
echo "== Takeone $VERSION для macOS $ARCH"

rm -rf "$BUILD"
mkdir -p "$BIN/scrcpy" "$BIN/ffmpeg"

echo "== Python-зависимости"
"$PY" -m pip install --quiet --upgrade pip
"$PY" -m pip install --quiet pyinstaller imageio-ffmpeg pillow av numpy sounddevice \
  pyobjc-core pyobjc-framework-Cocoa pyobjc-framework-Quartz
"$PY" -c "import tkinter" || { echo "у этого Python нет tkinter — поставьте Python с python.org" >&2; exit 1; }

echo "== scrcpy $SCRCPY (с adb)"
curl -fsSL "https://github.com/Genymobile/scrcpy/releases/download/$SCRCPY/scrcpy-macos-$SARCH-$SCRCPY.tar.gz" \
  | tar xz -C "$BUILD"
cp -R "$BUILD/scrcpy-macos-$SARCH-$SCRCPY/." "$BIN/scrcpy/"
rm -f "$BIN/scrcpy/scrcpy.1"

echo "== ffmpeg"
cp "$("$PY" -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" "$BIN/ffmpeg/ffmpeg"
chmod +x "$BIN/ffmpeg/ffmpeg" "$BIN/scrcpy/scrcpy" "$BIN/scrcpy/adb"

echo "== Подпись"
# Постоянный ключ из секрета GitHub (MACOS_SIGN_P12 — base64 файла .p12, MACOS_SIGN_PASSWORD — пароль).
# С ним у всех сборок одна «личность», и macOS не забывает разрешение на камеру после обновления.
# Без секрета — как раньше, ad-hoc подпись (разрешение придётся давать заново после каждой сборки).
SIGN_ID="-"
if [ -n "${MACOS_SIGN_P12:-}" ]; then
  KC="$BUILD/sign.keychain-db"
  KCPASS="takeone-ci-$$"
  echo "$MACOS_SIGN_P12" | base64 --decode > "$BUILD/sign.p12"
  security create-keychain -p "$KCPASS" "$KC"
  security set-keychain-settings -lut 3600 "$KC"
  security unlock-keychain -p "$KCPASS" "$KC"
  security import "$BUILD/sign.p12" -k "$KC" -P "${MACOS_SIGN_PASSWORD:-}" -T /usr/bin/codesign
  security set-key-partition-list -S apple-tool:,apple:,codesign: -s -k "$KCPASS" "$KC" > /dev/null
  security list-keychains -d user -s "$KC" $(security list-keychains -d user | tr -d '"')
  # самоподписанный сертификат: доверяем ему для подписи кода (только на этой машине сборки)
  security find-certificate -c "Takeone Local Signing" -p "$KC" > "$BUILD/sign.pem"
  sudo security add-trusted-cert -d -r trustRoot -p codeSign -k /Library/Keychains/System.keychain "$BUILD/sign.pem"
  SIGN_ID="$(security find-identity -v -p codesigning "$KC" | awk '/Takeone Local Signing/ {print $2; exit}')"
  rm -f "$BUILD/sign.p12"
  if [ -z "$SIGN_ID" ]; then echo "не найден ключ «Takeone Local Signing» в секрете" >&2; exit 1; fi
  echo "подпись постоянным ключом: $SIGN_ID"
else
  echo "секрета MACOS_SIGN_P12 нет — подпись ad-hoc"
fi

echo "== iOS-хелпер (запись iPhone по USB)"
# имя файла видно в Dock у окна iPhone — поэтому «Takeone iPhone», а не ios_capture
# macOS 11+: значки кнопок (SF Symbols) и переключатель в окне iPhone
swiftc -O -target "$(uname -m)-apple-macos11.0" "$ROOT/app/ios_capture.swift" -o "$BIN/Takeone iPhone"

# Каждый исполняемый файл должен быть подписан (хотя бы ad-hoc), иначе macOS его не запустит
for f in "$BIN/scrcpy/scrcpy" "$BIN/scrcpy/adb" "$BIN/ffmpeg/ffmpeg" "$BIN/Takeone iPhone"; do
  xattr -c "$f" 2>/dev/null || true
  codesign --force --sign "$SIGN_ID" "$f"
done

echo "== Иконка"
"$PY" "$ROOT/packaging/make_icon.py" "$BUILD"

echo "== PyInstaller"
"$PY" -m PyInstaller --noconfirm --clean --windowed --name Takeone \
  --icon "$BUILD/icon.icns" --osx-bundle-identifier app.takeone \
  --distpath "$BUILD/dist" --workpath "$BUILD/work" --specpath "$BUILD" \
  --add-data "$BIN:bin" \
  --paths "$ROOT/app" --hidden-import android_view --hidden-import ui_kit --hidden-import editor --hidden-import save_dialog --hidden-import app_icon --hidden-import airplay_rtp --hidden-import clipimg --hidden-import crashlog --collect-submodules av \
  --hidden-import mac_video --hidden-import objc --hidden-import AppKit --hidden-import Foundation \
  --hidden-import Quartz \
  "$ROOT/app/takeone.py"

APPDIR="$BUILD/dist/Takeone.app"
PLIST="$APPDIR/Contents/Info.plist"
# Без этих строк macOS не даст захватывать экран iPhone по USB (он считается «камерой»)
plutil -replace NSCameraUsageDescription -string "Takeone показывает и записывает экран iPhone/iPad, подключённого по USB." "$PLIST"
plutil -replace NSMicrophoneUsageDescription -string "Takeone записывает звук iPhone/iPad, подключённого по USB." "$PLIST"
# Чёткий интерфейс и видео на Retina
plutil -replace NSHighResolutionCapable -bool true "$PLIST"
plutil -replace NSAppSleepDisabled -bool true "$PLIST"  # без App Nap: свёрнутое окно не должно «засыпать»
plutil -replace CFBundleShortVersionString -string "$VERSION" "$PLIST"
plutil -replace CFBundleVersion -string "$VERSION" "$PLIST"
# PyAV для Apple Silicon собран под macOS 14+, для Intel — под 11+
if [ "$ARCH" = arm64 ]; then MINOS=14.0; else MINOS=11.0; fi
plutil -replace LSMinimumSystemVersion -string "$MINOS" "$PLIST"
codesign --force --deep --sign "$SIGN_ID" "$APPDIR"
codesign --verify --deep "$APPDIR"
codesign -d -r- "$APPDIR" 2>&1 | grep -i designated || true

echo "== DMG"
STAGE="$BUILD/dmg"
mkdir -p "$STAGE"
cp -R "$APPDIR" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
DMG="$BUILD/Takeone-$VERSION-macOS-$ARCH.dmg"
# На серверах GitHub hdiutil иногда случайно падает с «Resource busy» — пробуем несколько раз
for i in 1 2 3 4 5; do
  if hdiutil create -volname "Takeone" -srcfolder "$STAGE" -ov -format UDZO "$DMG" > /dev/null; then break; fi
  [ "$i" = 5 ] && { echo "не удалось создать DMG" >&2; exit 1; }
  echo "hdiutil занят, повтор через 10 с ($i/5)…"; sleep 10
done

echo "== Готово: $DMG"
