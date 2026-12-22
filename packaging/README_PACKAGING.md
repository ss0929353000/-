# Self-Evolving Trader 桌面端打包说明（macOS & Windows）

> **为什么无法在 Windows 上直接生成 macOS 的 `.app` / `.dmg`？**
> PyInstaller 不支持跨平台交叉编译：macOS 独立应用需要 macOS 原生 Python 运行时、Mach-O 格式的二进制扩展（`numpy`、`pandas`、`pyarrow`、`pydantic_core`、`httptools`）以及 Apple 原生 `Cocoa / WKWebView`（`PyObjC`）框架，必须在 macOS 环境（本地 Mac 或 GitHub Actions `macos` 云端构建机）中编译生成。

## 方式一：在 Mac 上一键打包（推荐，约 2–3 分钟）

将整个 `Self-Evolving_Trader` 文件夹拷贝到 Mac 后，打开终端进入项目目录执行：

```bash
bash packaging/build_mac.sh
```

脚本会自动完成以下全部工作：
1. 创建独立打包虚拟环境并安装全部依赖（含 `fastapi`、`uvicorn`、`pandas`、`numpy`、`pyarrow`、`httpx`、`websocket-client`、`pywebview`、`PyObjC Cocoa/WebKit`）；
2. 将项目全部代码、`web/static`、`knowledge/seed`、`viz`、`data`、`README.md`、`LICENSE`、`qunyou` 及原生 macOS 图标 `app_icon.icns` 完整打入独立桌面应用；
3. 进行本地 `codesign` 签名，避免 Apple Silicon（M1–M4）启动闪退；
4. 在 `dist_mac/` 下同时生成：
   - `Self-Evolving_Trader.app`（原生独立桌面窗口，无浏览器、无终端黑框）
   - `Self-Evolving_Trader_macOS_<架构>.dmg`（可拖拽至「应用程序」的安装包）

> 首次运行未公证的本地应用若提示安全拦截，可在访达中**右键点击应用 → 打开**，或在终端执行：
> `xattr -cr /Applications/Self-Evolving_Trader.app`

## 方式二：没有 Mac 时，用 GitHub Actions 免费云端自动打包

1. 将 `packaging/build-desktop.yml` 复制到仓库的 `.github/workflows/build-desktop.yml`；
2. 推送到 GitHub 后，在仓库的 **Actions** 页面点击 **Build Desktop Apps (macOS & Windows)** → **Run workflow**；
3. 等待约 5 分钟即可直接下载同时构建好的：
   - Apple Silicon（M 系列）`Self-Evolving_Trader_macOS_arm64.dmg`
   - Intel Mac `Self-Evolving_Trader_macOS_x86_64.dmg`
   - Windows `Self-Evolving_Trader.exe`

## 数据保存位置
- **macOS**：若 `.app` 放在原项目文件夹中，自动读写项目目录；拖入「应用程序」后，数据自动保存在 `~/Library/Application Support/Self-Evolving_Trader/`（含设置、API Key、经验卡、实盘记录、WebView 缓存和 `trader.log`）。
- **Windows**：在原项目文件夹中运行时自动读写原目录；单独复制到其他位置运行时，在同级目录生成 `trader_data/`。
