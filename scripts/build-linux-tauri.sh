#!/usr/bin/env bash
# aulos Linux Tauri 打包: PyInstaller 冻结后端 + Tauri AppImage + 更新签名
#
# 用法: ./scripts/build-linux-tauri.sh [x.y.z]
#   传版本号会先同步 package.json / tauri.conf.json / Cargo.toml /
#   pyproject.toml (scripts/set-version.js + npm version); 不传维持当前版本。
# 产物 (dist/):
#   Aulos_<ver>_amd64.deb          Debian 包 (+ .deb.sig 更新签名)
#   安装即用系统 WebKitGTK/GStreamer, apt 按 Depends 自动拉齐运行时依赖
#   (音频开箱即用, 无 AppImage 的库遮蔽问题)。
# 依赖: uv, Node.js, Rust 工具链, dpkg-deb —— 必须在 Debian 系 Linux 上运行
#       (PyInstaller 无法跨平台构建)。
# 与 build-mac-tauri.sh 同款对齐策略: 冻结后端沿用 "aulos-server.exe"
# 文件名 (Linux 上只是名字), tauri.conf.json / main.rs 零改动。
set -euo pipefail
cd "$(dirname "$0")/.."

VERSION="${1:-}"
if [ -n "$VERSION" ]; then
  echo "[0/4] Setting version $VERSION (package.json, tauri.conf.json, Cargo.toml, pyproject.toml)..."
  npm version "$VERSION" --no-git-tag-version --allow-same-version
  node scripts/set-version.js "$VERSION"
fi

echo "[1/4] Syncing project venv and installing PyInstaller..."
if [ "${AULOS_BUNDLE_BROWSER:-}" = "1" ]; then
  uv sync --extra browser
else
  uv sync
fi
uv pip install --python .venv/bin/python pyinstaller

echo "[2/4] Freezing Python backend (static/ bundled, onedir)..."
mkdir -p build/server
rm -f build/server/aulos-server.exe
rm -rf build/server/aulos-server
# --onedir: 启动免解压。playwright driver（~90MB）默认不收集;
# 需要浏览器工具的定制包: AULOS_BUNDLE_BROWSER=1 ./scripts/build-linux-tauri.sh
# 默认必须整个排除: 只不写 --collect-all 的话 PyInstaller 的 playwright hook
# 仍会把 driver 收进来。
BROWSER_ARG=(--exclude-module playwright)
if [ "${AULOS_BUNDLE_BROWSER:-}" = "1" ]; then BROWSER_ARG=(--collect-all playwright); fi
.venv/bin/python -m PyInstaller --noconfirm --clean --onedir \
  --name aulos-server \
  --distpath build/server --workpath build/pyinstaller --specpath build/pyinstaller \
  --add-data "$PWD/static:static" \
  --add-data "$PWD/pyproject.toml:." \
  "${BROWSER_ARG[@]}" \
  --hidden-import uvicorn.logging \
  --hidden-import uvicorn.loops \
  --hidden-import uvicorn.loops.asyncio \
  --hidden-import uvicorn.protocols \
  --hidden-import uvicorn.protocols.http \
  --hidden-import uvicorn.protocols.http.auto \
  --hidden-import uvicorn.protocols.websockets \
  --hidden-import uvicorn.protocols.websockets.auto \
  --hidden-import uvicorn.protocols.websockets.websockets_impl \
  --hidden-import uvicorn.lifespan \
  --hidden-import uvicorn.lifespan.on \
  server.py

echo "[3/4] Staging backend dir + pets into src-tauri (Tauri resources)..."
# onedir: 整个 aulos-server/ 目录（可执行文件 + _internal）都要进包。
rm -rf src-tauri/server
mkdir -p src-tauri/server
cp -R build/server/aulos-server/. src-tauri/server/
mv src-tauri/server/aulos-server src-tauri/server/aulos-server.exe   # 文件名与 Windows 对齐
rm -rf src-tauri/pets
cp -R pets src-tauri/pets

echo "[4/4] Building Tauri deb (updater artifact signed)..."
if [ -n "${TAURI_SIGNING_PRIVATE_KEY:-}" ]; then
  echo "[sign] Using TAURI_SIGNING_PRIVATE_KEY from environment"
else
  echo "[warn] No signing key in environment - build succeeds but produces no .sig"
fi
npm install --no-save @tauri-apps/cli@2
npx tauri build --bundles deb

echo "Staging artifacts into dist/..."
mkdir -p dist
cp src-tauri/target/release/bundle/deb/*.deb dist/
cp src-tauri/target/release/bundle/deb/*.deb.sig dist/ 2>/dev/null || true
ls -1 dist/*.deb* 2>/dev/null || true
