"""Cross-platform Desktop App launcher for Self-Evolving_Trader (Windows & macOS).

Runs the embedded FastAPI backend locally and displays the trading UI inside a
native desktop window (Edge WebView2 on Windows, WKWebView/Cocoa on macOS) with
no external browser tabs and no console window.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import socket
import sys
import threading
import time
import traceback
from pathlib import Path


SPLASH_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    background: #080C13; color: #E6EDF7;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei UI", sans-serif;
    display: flex; align-items: center; justify-content: center;
    user-select: none; overflow: hidden;
  }
  .box { text-align: center; }
  .ring {
    width: 44px; height: 44px; margin: 0 auto 18px;
    border-radius: 50%;
    border: 3px solid rgba(216, 179, 106, 0.22);
    border-top-color: #F2D28B;
    border-right-color: #00E599;
    animation: spin 0.9s linear infinite;
  }
  .title { font-size: 18px; font-weight: 600; letter-spacing: 0.6px; color: #F5DCA0; }
  .sub { margin-top: 8px; font-size: 13px; color: #8B9BB4; }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
  <div class="box">
    <div class="ring"></div>
    <div class="title">Self-Evolving Trader</div>
    <div class="sub" id="status">正在初始化行情引擎与界面...</div>
  </div>
</body>
</html>
"""


def _set_windows_app_id() -> None:
    if sys.platform == "win32":
        # 防止多显卡/虚拟显示器(如 Zako/RDP)或长时间静置后 Edge WebView2 GPU 合成器掉帧黑屏
        if not os.environ.get("TRADER_WEBVIEW_GPU"):
            extra = (
                "--disable-gpu-compositing "
                "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling "
                "--disable-renderer-backgrounding "
                "--disable-background-timer-throttling "
                "--disable-backgrounding-occluded-windows"
            )
            cur = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").strip()
            os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = f"{cur} {extra}".strip()
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "SelfEvolvingTrader.Desktop.App.1"
            )
        except Exception:
            pass


def _show_error_dialog(title: str, message: str) -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            import subprocess
            safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')[:500]
            safe_title = title.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display dialog "{safe_msg}" with title "{safe_title}" buttons {{"OK"}} default button "OK"'],
                check=False,
            )
        except Exception:
            pass


def _enable_dark_title_bar(window_title: str) -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        hwnd = None
        for _ in range(30):
            hwnd = user32.FindWindowW(None, window_title)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return
        value = ctypes.c_int(1)
        for attr in (20, 19):
            res = dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
            if res == 0:
                break
    except Exception:
        pass


def _resolve_dirs(custom_data_dir: str | None) -> tuple[Path, Path]:
    if getattr(sys, "frozen", False):
        bundle_dir = Path(getattr(sys, "_MEIPASS")).resolve()
        exe_path = Path(sys.executable).resolve()
        if custom_data_dir:
            data_dir = Path(custom_data_dir).expanduser().resolve()
        elif sys.platform == "darwin":
            # Inside .app/Contents/MacOS/<bin> -> check parent of .app first, else ~/Library/Application Support
            app_parent = exe_path.parents[3] if len(exe_path.parents) > 3 and exe_path.parents[2].suffix == ".app" else exe_path.parent
            if (app_parent / "web").is_dir() or (app_parent / "knowledge").is_dir():
                data_dir = app_parent
            else:
                data_dir = Path.home() / "Library" / "Application Support" / "Self-Evolving_Trader"
        else:
            exe_dir = exe_path.parent
            if (exe_dir / "web").is_dir() or (exe_dir / "knowledge").is_dir():
                data_dir = exe_dir
            else:
                data_dir = exe_dir / "trader_data"
    else:
        bundle_dir = Path(__file__).resolve().parent.parent
        data_dir = Path(custom_data_dir).expanduser().resolve() if custom_data_dir else bundle_dir
    return bundle_dir, data_dir


def _setup_stdio(data_dir: Path) -> Path:
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "trader.log"
    if sys.stdout is None or sys.stderr is None:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1, errors="replace")
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file
    return log_path


def _replace_default(func, old_val, new_val) -> None:
    defaults = getattr(func, "__defaults__", None)
    if defaults:
        func.__defaults__ = tuple(new_val if v == old_val else v for v in defaults)
    kwdefaults = getattr(func, "__kwdefaults__", None)
    if kwdefaults:
        for k, v in list(kwdefaults.items()):
            if v == old_val:
                kwdefaults[k] = new_val


def _seed_initial_data(bundle_dir: Path, data_dir: Path) -> None:
    """Copy bundled initial snapshot DB if user's data dir does not have one yet."""
    bundled_db = bundle_dir / "data" / "market_snapshots.sqlite3"
    target_db = data_dir / "data" / "market_snapshots.sqlite3"
    if bundled_db.is_file() and not target_db.exists():
        try:
            target_db.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundled_db, target_db)
        except OSError:
            pass


def _configure_runtime_paths(bundle_dir: Path, data_dir: Path) -> None:
    if str(bundle_dir) not in sys.path:
        sys.path.insert(0, str(bundle_dir))

    for rel in (
        "web",
        "data",
        "episodes",
        "episodes_live",
        Path("knowledge") / "cards",
        Path("knowledge") / "cards_live",
        Path("knowledge") / "harness2",
        "webview_cache",
    ):
        (data_dir / rel).mkdir(parents=True, exist_ok=True)

    _seed_initial_data(bundle_dir, data_dir)

    # 1. microstructure.storage
    os.environ.setdefault("TRADER_SNAPSHOT_DB", str(data_dir / "data" / "market_snapshots.sqlite3"))

    # 2. sim.config
    from sim import config as C

    C.ROOT = data_dir
    user_seed_dir = data_dir / "knowledge" / "seed"
    if user_seed_dir.is_dir() and any(user_seed_dir.glob("*.txt")):
        C.SEED_DIR = user_seed_dir
    else:
        C.SEED_DIR = bundle_dir / "knowledge" / "seed"
    C.CARDS_DIR = data_dir / "knowledge" / "cards"
    C.EPISODES_DIR = data_dir / "episodes"
    C.EPISODES_CSV = data_dir / "episodes.csv"
    C.COMPRESSED_OUT_DIR = C.CARDS_DIR / "compressed_out"
    C.COMPRESS_LOG = C.CARDS_DIR / "_compress_log.jsonl"

    # 3. sim.llm
    from sim import llm as LLM

    LLM._CFG_FILE = data_dir / "web" / ".model_cfg.json"
    LLM._load_overrides()

    # 4. web.orderflow
    from web import orderflow as OF

    OF._HISTORY = data_dir / "episodes_live" / "derivatives.sqlite3"

    # 5. web.heat (patch BEFORE importing web.live)
    from web import heat as HEAT

    old_heat_cache = HEAT.CACHE_FILE
    new_heat_cache = data_dir / "web" / ".heat_cache.jsonl"
    HEAT.CACHE_FILE = new_heat_cache
    _replace_default(HEAT.HeatFeed.__init__, old_heat_cache, new_heat_cache)

    # 6. web.live
    from web import live as LIVE

    old_live_settings = LIVE.SETTINGS_FILE
    new_live_settings = data_dir / "web" / ".live_settings.json"
    LIVE.SETTINGS_FILE = new_live_settings
    LIVE.ROOT = data_dir
    LIVE.LIVE_EP_DIR = data_dir / "episodes_live"
    LIVE.LIVE_CARDS_DIR = data_dir / "knowledge" / "cards_live"
    _replace_default(LIVE.load_settings, old_live_settings, new_live_settings)
    _replace_default(LIVE.saved_market, old_live_settings, new_live_settings)
    _replace_default(LIVE.LiveEngine.__init__, old_live_settings, new_live_settings)
    _replace_default(LIVE.LiveEngine.__init__, old_heat_cache, new_heat_cache)

    # 7. web.markets
    from web import markets as MARKETS

    old_multi_settings = MARKETS.SETTINGS_FILE
    new_multi_settings = data_dir / "web" / ".multi_settings.json"
    MARKETS.SETTINGS_FILE = new_multi_settings
    _replace_default(MARKETS.MarketManager.__init__, old_multi_settings, new_multi_settings)
    _replace_default(MARKETS.MarketManager.__init__, old_live_settings, new_live_settings)

    # 8. web.mt5_trader
    from web import mt5_trader as MT5_TRADER

    MT5_TRADER._CFG_FILE = data_dir / "web" / ".mt5_trade_cfg.json"

    # 9. web.paper_trader
    from web import paper_trader as PAPER

    PAPER._STATE_FILE = data_dir / "web" / ".paper_account.json"
    PAPER.reload_from_disk()


def _pick_port(host: str, preferred_port: int, strict: bool) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, preferred_port))
            return preferred_port
        except OSError:
            if strict:
                raise
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.15)
    return False


def main() -> int:
    _set_windows_app_id()

    parser = argparse.ArgumentParser(description="Self-Evolving Trader Desktop")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--smoke-test-sec", type=float, default=0.0, help=argparse.SUPPRESS)
    args = parser.parse_args()

    bundle_dir, data_dir = _resolve_dirs(args.data_dir)
    log_path = _setup_stdio(data_dir)

    try:
        preferred = args.port if args.port is not None else 8777
        port = _pick_port(args.host, preferred, strict=(args.port is not None))
        url = f"http://{args.host}:{port}/"

        server_holder: dict = {"server": None, "error": None}
        server_ready = threading.Event()

        def _boot_backend() -> None:
            try:
                _configure_runtime_paths(bundle_dir, data_dir)
                from web import server as web_server
                import uvicorn

                web_server.PORT = port
                cfg = uvicorn.Config(
                    web_server.app,
                    host=args.host,
                    port=port,
                    log_level="warning",
                    log_config=None,
                    access_log=False,
                )
                uv_server = uvicorn.Server(cfg)
                uv_server.install_signal_handlers = lambda: None
                server_holder["server"] = uv_server
                server_ready.set()
                uv_server.run()
            except Exception:
                server_holder["error"] = traceback.format_exc()
                print(server_holder["error"], file=sys.stderr, flush=True)
                server_ready.set()

        backend_thread = threading.Thread(target=_boot_backend, name="trader-backend", daemon=True)
        backend_thread.start()

        import webview

        window_title = "Self-Evolving Trader"
        window = webview.create_window(
            title=window_title,
            html=SPLASH_HTML,
            width=1440,
            height=900,
            min_size=(1024, 680),
            resizable=True,
            background_color="#080C13",
            text_select=True,
            zoomable=True,
        )

        def _on_window_started() -> None:
            if sys.platform == "win32":
                threading.Thread(target=_enable_dark_title_bar, args=(window_title,), daemon=True).start()
            server_ready.wait(timeout=30.0)
            if server_holder["error"]:
                err_msg = json.dumps(f"启动失败，请查看日志：{log_path}")
                try:
                    window.evaluate_js(f"document.getElementById('status').textContent = {err_msg};")
                except Exception:
                    pass
                return

            if _wait_for_port(args.host, port, timeout=30.0):
                window.load_url(url)
            else:
                try:
                    window.evaluate_js("document.getElementById('status').textContent = '后端服务启动超时';")
                except Exception:
                    pass
                return

            if args.smoke_test_sec > 0:
                time.sleep(args.smoke_test_sec)
                result = {
                    "url": window.get_current_url(),
                    "title": window.evaluate_js("document.title"),
                    "has_root": bool(window.evaluate_js("document.body && document.body.innerText.length > 0")),
                    "port": port,
                    "data_dir": str(data_dir),
                }
                (data_dir / "_smoke_result.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                window.destroy()
                return

            # 长时间挂机渲染器健康守护：若 WebView2 渲染进程意外崩溃或空白则自动恢复
            def _watchdog() -> None:
                fail_streak = 0
                while True:
                    time.sleep(20.0)
                    try:
                        ready = window.evaluate_js("document.readyState === 'complete' && document.body && document.body.children.length > 0")
                        if ready:
                            fail_streak = 0
                        else:
                            fail_streak += 1
                    except Exception:
                        fail_streak += 1
                    if fail_streak >= 2:
                        fail_streak = 0
                        try:
                            window.load_url(url)
                        except Exception:
                            break

            threading.Thread(target=_watchdog, name="webview-watchdog", daemon=True).start()

        start_kwargs: dict = dict(
            debug=args.debug,
            private_mode=False,
            storage_path=str(data_dir / "webview_cache"),
        )
        if sys.platform == "win32":
            start_kwargs["gui"] = "edgechromium"
            icon_file = bundle_dir / "app_icon.ico"
            if icon_file.is_file():
                start_kwargs["icon"] = str(icon_file)
        elif sys.platform == "darwin":
            start_kwargs["gui"] = "cocoa"

        webview.start(_on_window_started, **start_kwargs)

        uv_server = server_holder.get("server")
        if uv_server is not None:
            uv_server.should_exit = True
            backend_thread.join(timeout=3.0)
        os._exit(0)
    except Exception:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr, flush=True)
        _show_error_dialog(
            "Self-Evolving Trader 启动失败",
            f"程序启动时发生错误，详情已写入：\n{log_path}\n\n{tb[-600:]}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
