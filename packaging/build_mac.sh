#!/usr/bin/env bash
set -euo pipefail

# One-click macOS build script for Self-Evolving Trader
# Outputs:
#   dist_mac/Self-Evolving_Trader.app  (Standalone native desktop app)
#   dist_mac/Self-Evolving_Trader.dmg  (Drag-to-Applications installer)

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_DIR="$SCRIPT_DIR/.venv_mac_build"
WORK_DIR="$SCRIPT_DIR/.work_mac"
DIST_DIR="$PROJECT_ROOT/dist_mac"
ARCH="$(uname -m)"

echo "============================================================"
echo " Self-Evolving Trader - macOS 独立桌面应用打包脚本"
echo " 项目目录 : $PROJECT_ROOT"
echo " 系统架构 : $ARCH"
echo "============================================================"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "[ERROR] 此脚本需要在 macOS 上运行。"
  exit 1
fi

PYTHON_BIN=""
for cand in python3 python3.12 python3.13 python3.11 python3.10; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 10) else 1)"; then
      PYTHON_BIN="$cand"
      break
    fi
  fi
done

if [[ -z "$PYTHON_BIN" ]]; then
  echo "[ERROR] 未找到 Python 3.10+。请先从 https://www.python.org/downloads/macos/ 或 brew install python 安装。"
  exit 1
fi

echo "[1/5] 使用 Python: $($PYTHON_BIN --version)"
if [[ ! -d "$VENV_DIR" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "[2/5] 安装运行与打包依赖..."
python -m pip install --upgrade pip wheel setuptools
python -m pip install \
  fastapi \
  "uvicorn[standard]" \
  pandas \
  numpy \
  pyarrow \
  httpx \
  websocket-client \
  certifi \
  tzdata \
  pywebview \
  pyobjc-core \
  pyobjc-framework-Cocoa \
  pyobjc-framework-WebKit \
  pyinstaller

if [[ ! -f "$SCRIPT_DIR/app_icon.icns" ]]; then
  echo "[INFO] 重新生成 app_icon.icns..."
  python -m pip install pillow
  python "$SCRIPT_DIR/make_icons.py"
fi

echo "[3/5] 使用 PyInstaller 打包 Self-Evolving_Trader.app..."
rm -rf "$WORK_DIR" "$DIST_DIR"
pyinstaller --noconfirm --clean \
  --workpath "$WORK_DIR" \
  --distpath "$DIST_DIR" \
  "$SCRIPT_DIR/Self-Evolving_Trader_mac.spec"

APP_PATH="$DIST_DIR/Self-Evolving_Trader.app"
if [[ ! -d "$APP_PATH" ]]; then
  echo "[ERROR] 未生成 $APP_PATH"
  exit 1
fi

echo "[4/5] 进行本地 ad-hoc 签名（避免 Apple Silicon 启动拦截）..."
codesign --force --deep --sign - "$APP_PATH" || true

echo "[5/5] 封装 DMG 安装包..."
DMG_STAGE="$WORK_DIR/dmg_stage"
DMG_OUT="$DIST_DIR/Self-Evolving_Trader_macOS_${ARCH}.dmg"
rm -rf "$DMG_STAGE" "$DMG_OUT"
mkdir -p "$DMG_STAGE"
cp -R "$APP_PATH" "$DMG_STAGE/"
ln -s /Applications "$DMG_STAGE/Applications"

for attempt in 1 2 3; do
  if hdiutil create \
    -volname "Self-Evolving Trader" \
    -srcfolder "$DMG_STAGE" \
    -ov -format UDZO \
    "$DMG_OUT"; then
    break
  fi
  if [[ "$attempt" -eq 3 ]]; then
    echo "[ERROR] hdiutil create failed after 3 attempts"
    exit 1
  fi
  echo "[WARN] hdiutil busy, retrying in 3s..."
  sleep 3
done

echo ""
echo "============================================================"
echo " [OK] macOS 打包完成！"
echo " App : $APP_PATH"
echo " DMG : $DMG_OUT"
echo "============================================================"
echo " 首次打开如提示“无法验证开发者”，请在访达中右键点击应用 -> 打开，"
echo " 或执行：xattr -cr \"$APP_PATH\""
