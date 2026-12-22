# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for Windows native standalone desktop exe (Self-Evolving_Trader.exe)."""
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT_ROOT = SPEC_DIR.parent

datas = [
    (str(PROJECT_ROOT / "web" / "static"), "web/static"),
    (str(PROJECT_ROOT / "knowledge" / "seed"), "knowledge/seed"),
    (str(PROJECT_ROOT / "viz"), "viz"),
    (str(PROJECT_ROOT / "README.md"), "."),
    (str(PROJECT_ROOT / "LICENSE"), "."),
    (str(SPEC_DIR / "app_icon.ico"), "."),
]
if (PROJECT_ROOT / "data" / "market_snapshots.sqlite3").is_file():
    datas.append((str(PROJECT_ROOT / "data" / "market_snapshots.sqlite3"), "data"))
if (PROJECT_ROOT / "qunyou").is_dir():
    datas.append((str(PROJECT_ROOT / "qunyou"), "qunyou"))

binaries = []
hiddenimports = [
    # Uvicorn dynamic imports
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.http.httptools_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    # Async / HTTP / WebSocket
    "anyio._backends._asyncio",
    "h11",
    "httptools",
    "websockets",
    "websocket",
    # pywebview + pythonnet + clr_loader
    "clr",
    "cffi",
    "_cffi_backend",
    "bottle",
    "proxy_tools",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    # Project modules
    "web.markets",
    "web.card_browser",
    "web.binance_feed",
    "web.binance_spot",
    "web.mt5_feed",
    "web.mt5_trader",
    "web.paper_trader",
    "web.model_discovery",
    "MetaTrader5",
    "web.tradingview_feed",
    "web.heat",
    "web.live",
    "web.live_checkpoint",
    "web.orderflow",
    "web.server",
    "sim.ai_decider",
    "sim.cards",
    "sim.card_features",
    "sim.chart_data",
    "sim.config",
    "sim.data",
    "sim.dummy_decider",
    "sim.engine",
    "sim.environment_stats",
    "sim.free_pool",
    "sim.harness2",
    "sim.labels",
    "sim.llm",
    "sim.prompt",
    "sim.request_policy",
    "sim.rules",
    "sim.store",
    "sim._channels",
    "microstructure.context",
    "microstructure.options",
    "microstructure.orderbook",
    "microstructure.profile",
    "microstructure.replay",
    "microstructure.storage",
    "microstructure.stream",
    "microstructure.symbols",
    "microstructure.tradeflow",
]

datas += collect_data_files("certifi")
datas += collect_data_files("tzdata")

for pkg in ("webview", "pythonnet", "clr_loader"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_bins
    hiddenimports += pkg_hidden

excludes = [
    "cv2",
    "PIL",
    "matplotlib",
    "scipy",
    "tkinter",
    "ttkbootstrap",
    "PyAutoGUI",
    "pynput",
    "mss",
    "lxml",
    "capstone",
    "docx",
    "pytest",
    "watchfiles",
    "IPython",
    "notebook",
    "jupyter",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "gi",
    "cefpython3",
]

a = Analysis(
    [str(SPEC_DIR / "trader_launcher.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="Self-Evolving_Trader",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(SPEC_DIR / "app_icon.ico"),
)
