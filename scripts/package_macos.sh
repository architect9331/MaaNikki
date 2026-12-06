#!/usr/bin/env bash
# Build a local macOS (Apple silicon) test package: artifacts/MaaNikki.app and a zip of it.
#
# The release client treats the directory of its executable as the program root
# (commands::utils::get_exe_directory), so the client and the runtime that sits next to
# MaaNikki.exe on Windows go together into MaaNikki.app/Contents/Resources/app/: agent/,
# resource/, tasks/, options/, interface.json, maafw/ (MaaFramework dylibs) and python/ (a
# relocatable CPython 3.12 with requirements.txt installed; the client starts
# python/bin/python3 on Unix). Contents/MacOS/MaaNikki is a two-line launcher: codesign treats
# everything next to a bundle's main executable as nested code and rejects the data files.
#
# The app is signed ad hoc, not notarized: the first launch needs
#   xattr -dr com.apple.quarantine MaaNikki.app
# and the user has to grant Screen Recording and Accessibility (see docs/macos.md).
#
# Usage: scripts/package_macos.sh [--python <CPython 3.12 install dir>] [--skip-build]
#   --python      A relocatable CPython 3.12 (python-build-standalone layout, e.g. what
#                 `uv python install 3.12.10` puts under ~/.local/share/uv/python/). Defaults
#                 to the interpreter behind the development venv in ./python.
#   --skip-build  Reuse client/src-tauri/target/release/mxu instead of rebuilding it.
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"

python_home=""
skip_build=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) python_home="$2"; shift 2 ;;
    --skip-build) skip_build=1; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

[[ "$(uname -s)" == "Darwin" && "$(uname -m)" == "arm64" ]] || { echo "Apple silicon macOS only." >&2; exit 1; }

if [[ -z "$python_home" ]]; then
  # The development venv records the standalone interpreter it was made from.
  home_line="$(grep '^home = ' python/pyvenv.cfg 2>/dev/null || true)"
  [[ -n "$home_line" ]] || { echo "Pass --python <CPython 3.12 dir>; ./python/pyvenv.cfg has no home." >&2; exit 1; }
  python_home="$(cd "${home_line#home = }/.." && pwd -P)"
else
  python_home="$(cd "$python_home" && pwd -P)"
fi
[[ -x "$python_home/bin/python3" ]] || { echo "No bin/python3 under $python_home" >&2; exit 1; }
"$python_home/bin/python3" -c 'import sys; assert sys.version_info[:2] == (3, 12), sys.version' \
  || { echo "CPython 3.12 required." >&2; exit 1; }

version="$("$python_home/bin/python3" -c 'import json; print(json.load(open("interface.json", encoding="utf-8-sig"))["version"])')"
client_version="$("$python_home/bin/python3" -c 'import json; print(json.load(open("client/src-tauri/tauri.conf.json", encoding="utf-8-sig"))["version"])')"
out="artifacts"
app="$out/MaaNikki.app"
bin_dir="$app/Contents/Resources/app"
zip_name="MaaNikki-v${version}-macos-arm64.zip"

if [[ $skip_build -eq 0 ]]; then
  echo "== Building the client (release)"
  (cd client && pnpm install --frozen-lockfile && pnpm build:app)
fi
client_bin="client/src-tauri/target/release/mxu"
[[ -x "$client_bin" ]] || { echo "Missing $client_bin" >&2; exit 1; }

echo "== Assembling $app"
rm -rf "$app" "$out/$zip_name"
mkdir -p "$bin_dir" "$app/Contents/MacOS"
cp "$client_bin" "$bin_dir/MaaNikki"
cat > "$app/Contents/MacOS/MaaNikki" <<'LAUNCH'
#!/bin/sh
# Pass a normalised absolute path: the client derives its root from it and rejects "..".
dir="$(cd "$(dirname "$0")/../Resources/app" && pwd -P)"
exec "$dir/MaaNikki" "$@"
LAUNCH
chmod +x "$app/Contents/MacOS/MaaNikki"
for item in agent ai resource tasks options licenses interface.json LICENSE THIRD_PARTY_NOTICES.md; do
  [[ -e "$item" ]] && cp -R "$item" "$bin_dir/"
done
find "$bin_dir/agent" -name '__pycache__' -type d -prune -exec rm -rf {} +
if [[ -f client/src-tauri/icons/icon.icns ]]; then
  cp client/src-tauri/icons/icon.icns "$app/Contents/Resources/MaaNikki.icns"
else
  icon_src=""
  # The client icon has the transparent margin macOS expects; resource/icon.png is full-bleed
  # and macOS draws it shrunk inside a grey rounded square.
  for cand in client/src-tauri/icons/icon.png resource/icon.png; do
    [[ -f "$cand" ]] && { icon_src="$cand"; break; }
  done
  [[ -n "$icon_src" ]] || { echo "Missing app icon source PNG" >&2; exit 1; }
  iconset="$out/MaaNikki.iconset"
  rm -rf "$iconset"
  mkdir -p "$iconset"
  for sz in 16 32 128 256 512; do
    sips -s format png -z "$sz" "$sz" "$icon_src" --out "$iconset/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -s format png -z "$sz2" "$sz2" "$icon_src" --out "$iconset/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$iconset" -o "$app/Contents/Resources/MaaNikki.icns"
  rm -rf "$iconset"
fi
[[ -s "$app/Contents/Resources/MaaNikki.icns" ]] || { echo "Missing $app/Contents/Resources/MaaNikki.icns" >&2; exit 1; }

cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>MaaNikki</string>
  <key>CFBundleDisplayName</key><string>MaaNikki</string>
  <key>CFBundleIdentifier</key><string>org.maanikki.desktop</string>
  <key>CFBundleExecutable</key><string>MaaNikki</string>
  <key>CFBundleIconFile</key><string>MaaNikki</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${version}</string>
  <key>CFBundleVersion</key><string>${client_version}</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

echo "== Python runtime from $python_home"
cp -R "$python_home" "$bin_dir/python"
# The copy is ours: drop the uv/PEP 668 marker so pip may install into it.
rm -f "$bin_dir"/python/lib/python3.*/EXTERNALLY-MANAGED
py="$bin_dir/python/bin/python3"
if "$py" -m pip --version >/dev/null 2>&1; then
  "$py" -m pip install --quiet --disable-pip-version-check --no-warn-script-location -r requirements.txt
elif command -v uv >/dev/null 2>&1; then
  uv pip install --quiet --system --python "$py" -r requirements.txt
else
  "$py" -m ensurepip --upgrade
  "$py" -m pip install --quiet --disable-pip-version-check --no-warn-script-location -r requirements.txt
fi
find "$bin_dir/python" -name '__pycache__' -type d -prune -exec rm -rf {} +

echo "== MaaFramework dylibs"
maa_bin="$("$py" -c 'import maa, os; print(os.path.join(os.path.dirname(maa.__file__), "bin"))')"
mkdir -p "$bin_dir/maafw"
cp "$maa_bin"/*.dylib "$bin_dir/maafw/"

echo "== Checking the agent imports with the bundled Python"
(cd "$bin_dir/agent" && "../python/bin/python3" -I -B -c \
  'import sys; sys.path.insert(0, "."); import maa, cv2, numpy, macos_window, daily.runtime, navigation.controller; print("agent imports ok")')

echo "== Signing ad hoc and zipping"
# Contents/MacOS also holds Python, resources and Tcl/Tk folders, which a deep bundle signature
# rejects. Apple silicon only needs every Mach-O file signed, so sign each one ad hoc; the
# main executable is signed last with the bundle identifier the Info.plist declares.
while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q 'Mach-O'; then
    codesign --force --sign - "$f" 2>/dev/null || { echo "codesign failed: $f" >&2; exit 1; }
  fi
done < <(find "$bin_dir" -type f -print0)
codesign --force --sign - --identifier org.maanikki.desktop "$bin_dir/MaaNikki"
codesign --verify "$bin_dir/MaaNikki"
ditto -c -k --keepParent "$app" "$out/$zip_name"
(cd "$out" && shasum -a 256 "$zip_name" > "MaaNikki-v${version}-macos-arm64-SHA256SUMS.txt")
du -sh "$app" "$out/$zip_name"
echo "Done: $out/$zip_name"
