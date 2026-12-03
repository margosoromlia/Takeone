#!/usr/bin/env bash
# Собирает UxPlay (AirPlay-приёмник) под Windows и складывает его вместе со всем
# нужным GStreamer в одну переносимую папку.
# Запускать в оболочке MSYS2 UCRT64:   bash packaging/bundle_uxplay.sh <папка-вывода>
set -euo pipefail

OUT="${1:?укажите папку вывода}"
# Версия UxPlay с фрагментированной MP4-записью (файл читается во время записи)
UXPLAY_REF="${UXPLAY_REF:-05b0275cb1b726592700e47a6e0307544b3d3a52}"
P=mingw-w64-ucrt-x86_64

pacman -S --needed --noconfirm git $P-cmake $P-gcc $P-ninja $P-pkgconf $P-openssl $P-libplist \
  $P-gstreamer $P-gst-plugins-base $P-gst-plugins-good $P-gst-plugins-bad $P-gst-libav

WORK="$(mktemp -d)"
git clone --quiet https://github.com/FDH2/UxPlay "$WORK/UxPlay"
git -C "$WORK/UxPlay" checkout --quiet "$UXPLAY_REF"
cmake -S "$WORK/UxPlay" -B "$WORK/build" -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build "$WORK/build"

rm -rf "$OUT"
mkdir -p "$OUT/lib/gstreamer-1.0" "$OUT/libexec/gstreamer-1.0"
cp "$WORK/build/uxplay.exe" "$OUT/"
cp /ucrt64/lib/gstreamer-1.0/*.dll "$OUT/lib/gstreamer-1.0/"
cp /ucrt64/libexec/gstreamer-1.0/gst-plugin-scanner.exe "$OUT/libexec/gstreamer-1.0/"

# Все DLL из /ucrt64, от которых зависят uxplay.exe, плагины и сканер, — рядом с uxplay.exe.
# ldd показывает и зависимости зависимостей, поэтому одного прохода достаточно.
ldd "$OUT/uxplay.exe" "$OUT"/lib/gstreamer-1.0/*.dll "$OUT"/libexec/gstreamer-1.0/*.exe \
  | awk '{print $3}' | grep -i '^/ucrt64/' | sort -u | while read -r dll; do
    cp -n "$dll" "$OUT/"
  done
cp /ucrt64/bin/gst-inspect-1.0.exe "$OUT/"

# ldd на Windows пропускает часть зависимостей (так у плагина libav не хватало библиотек FFmpeg —
# в MSYS2 их находило через PATH, а у пользователя приёмник падал: «plugin 'libav' not found»).
# Поэтому — ещё полный обход по таблицам импорта (objdump), пока не перестанут находиться новые DLL.
deps_pass() {
  local added=0 f dll
  for f in "$OUT"/*.exe "$OUT"/*.dll "$OUT"/lib/gstreamer-1.0/*.dll "$OUT"/libexec/gstreamer-1.0/*.exe; do
    for dll in $(objdump -p "$f" 2>/dev/null | awk '/DLL Name:/ {print $3}'); do
      if [ ! -e "$OUT/$dll" ] && [ -e "/ucrt64/bin/$dll" ]; then
        cp "/ucrt64/bin/$dll" "$OUT/"
        echo "  + $dll (нужна для $(basename "$f"))"
        added=1
      fi
    done
  done
  return $((1 - added))
}
echo "Дополнительные зависимости (objdump):"
for _ in 1 2 3 4 5 6 7 8; do deps_pass || break; done

# Проверка: бинарник запускается и видит нужные плагины
export PATH="$OUT:$PATH" GST_PLUGIN_SYSTEM_PATH="$OUT/lib/gstreamer-1.0" GST_PLUGIN_PATH="$OUT/lib/gstreamer-1.0"
"$OUT/uxplay.exe" -h 2>&1 | grep -qi uxplay || { echo "uxplay.exe не запускается" >&2; exit 1; }
for el in appsrc h264parse mp4mux aacparse avdec_h264 autovideosink autoaudiosink; do
  gst-inspect-1.0 "$el" > /dev/null || { echo "нет GStreamer-элемента: $el" >&2; exit 1; }
done

# Проверка «как на чужом компьютере»: без папок MSYS2 в PATH, только сама папка приёмника и Windows.
# Не валит сборку — только предупреждение в журнале GitHub Actions (по нему видно, чего не хватает).
WINDIR_U="$(cygpath -u "${SYSTEMROOT:-C:\\Windows}")"
if PATH="$OUT:$WINDIR_U/System32:$WINDIR_U" GST_PLUGIN_SYSTEM_PATH="$(cygpath -w "$OUT/lib/gstreamer-1.0")" \
   GST_PLUGIN_PATH="" GST_REGISTRY="$(cygpath -w "$WORK/clean-registry.bin")" GST_REGISTRY_FORK=no \
   "$OUT/gst-inspect-1.0.exe" avdec_h264 > "$WORK/clean-check.txt" 2>&1; then
  echo "Проверка без MSYS2: avdec_h264 найден"
else
  echo "ПРЕДУПРЕЖДЕНИЕ: без MSYS2 в PATH плагин libav не загрузился:" >&2
  tail -20 "$WORK/clean-check.txt" >&2 || true
  # почему: загрузить сам файл плагина с подробным журналом загрузки
  PATH="$OUT:$WINDIR_U/System32:$WINDIR_U" GST_PLUGIN_SYSTEM_PATH="$(cygpath -w "$OUT/lib/gstreamer-1.0")" \
    GST_REGISTRY="$(cygpath -w "$WORK/clean-registry2.bin")" GST_REGISTRY_FORK=no GST_DEBUG="GST_PLUGIN_LOADING:4" \
    "$OUT/gst-inspect-1.0.exe" "$(cygpath -w "$OUT/lib/gstreamer-1.0/libgstlibav.dll")" 2>&1 \
    | grep -i "libav\|fail\|error\|could not" | tail -15 >&2 || true
  # каких DLL не хватает: импорты, которых нет ни в папке приёмника, ни в Windows
  for f in "$OUT/lib/gstreamer-1.0/libgstlibav.dll" "$OUT"/av*.dll "$OUT"/sw*.dll; do
    [ -e "$f" ] || continue
    for dll in $(objdump -p "$f" 2>/dev/null | awk '/DLL Name:/ {print $3}'); do
      [ -e "$OUT/$dll" ] || [ -e "$WINDIR_U/System32/$dll" ] || echo "  нет $dll (нужна для $(basename "$f"))" >&2
    done
  done
fi

echo "UxPlay собран в $OUT ($(du -sh "$OUT" | cut -f1))"
