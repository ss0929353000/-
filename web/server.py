"""实战看盘服务。启动：python -m web.server  然后打开 http://127.0.0.1:8777/

只绑定 127.0.0.1。/replay/ 下是原来的回放器（viz 目录）。
"""
from __future__ import annotations
import sys
from uuid import uuid4
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from sim import config as C, harness2 as H2
from sim.config import CYCLES
from web.card_browser import browse_cards
from web.live import LiveEngine, saved_market
from web import mt5_trader as MT5_TRADER
from web import paper_trader as PAPER
from web import model_discovery as MODEL_DISC

STATIC = Path(__file__).resolve().parent / "static"
BINANCE_GUIDE = STATIC / "binance-guide"
CLOUD_GUIDE = STATIC / "cloud-guide"
VIZ = ROOT / "viz"
PORT = 8777
RUN_ID = uuid4().hex

app = FastAPI(title="Self-Evolving Trader Live")
manager = None
if C.MULTI_MARKET_ENABLED:
    from web.markets import MarketManager
    manager = MarketManager()
else:
    symbol, interval, source = saved_market()
    engine = LiveEngine(symbol, interval, source=source)


@app.on_event("startup")
def _start():
    import threading
    threading.Thread(target=(manager or engine).start, daemon=True).start()


@app.on_event('shutdown')
def _stop():
    (manager or engine).stop()


if manager is not None:
    @app.get('/api/markets')
    def api_markets():
        return manager.list_markets()

    @app.post('/api/markets')
    async def api_add_markets(req: Request):
        return await run_in_threadpool(manager.add, await req.json())

    @app.post('/api/markets/{market_id}/select')
    def api_select_market(market_id: str):
        return manager.select(market_id)

    @app.delete('/api/markets/{market_id}')
    def api_remove_market(market_id: str):
        return manager.remove(market_id)


def _read(method, *args):
    if manager is not None:
        data = manager.read(method, *args)
    else:
        data = getattr(engine, method)(*args)
        if method in ('state', 'get_config'):
            data = dict(data, multi_market=False)
    if method == 'state':
        data['run_id'] = RUN_ID
    return JSONResponse(data)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state():
    return _read('state')


@app.get("/api/bars")
def api_bars():
    return _read('bars')


@app.get("/api/heat")
def api_heat(since: int = 0):
    return _read('heat_payload', since)


@app.get("/api/trace")
def api_trace():
    return _read('trace')


@app.post("/api/toggle")
def api_toggle(req: Request):
    if manager is not None:
        return JSONResponse(manager.toggle(req.headers.get('x-market-id')))
    return JSONResponse({"paused": engine.toggle_pause()})


@app.post("/api/switch")
async def api_switch(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'), switch_only=True)
    return JSONResponse(engine.request_switch(body.get("symbol"), body.get("interval"), body.get("source")))


@app.get("/api/config")
def api_config():
    return _read('get_config')


@app.post("/api/config")
async def api_set_config(req: Request):
    body = await req.json()
    if manager is not None:
        return await run_in_threadpool(manager.set_config, body, req.headers.get('x-market-id'))
    result = engine.set_config(body)
    if result.get('config') is not None:
        result['config']['multi_market'] = False
    return JSONResponse(result)


@app.get("/api/experience-cards")
def api_experience_cards(source: str = "backtest", cycle: str = CYCLES[0], page: int = Query(1, ge=1)):
    if source not in ("backtest", "live") or cycle not in CYCLES:
        return JSONResponse({"error": "无效的经验卡来源或市场周期"}, status_code=400)
    return JSONResponse(browse_cards(source, cycle, page), headers={"Cache-Control": "no-store"})


@app.post("/api/feishu/test")
def api_feishu_test(req: Request):
    if req.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        return JSONResponse({"ok": False, "error": "请从飞书通知设置中发起测试"}, status_code=415)
    target = manager.selected()[1] if manager is not None else engine
    return JSONResponse(target.test_feishu())


def _active_engine():
    return manager.selected()[1] if manager is not None else engine


@app.get("/api/mt5/status")
async def api_mt5_status():
    target = _active_engine()
    data = await run_in_threadpool(MT5_TRADER.get_status, target.symbol, target.source)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/api/mt5/config")
async def api_mt5_config(req: Request):
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效的配置格式"}, status_code=400)
    cfg = MT5_TRADER.save_config(body)
    target = _active_engine()
    status = await run_in_threadpool(MT5_TRADER.get_status, target.symbol, target.source)
    return JSONResponse({"ok": True, "config": cfg, "status": status})


@app.post("/api/mt5/preview")
async def api_mt5_preview(req: Request):
    target = _active_engine()
    try:
        body = await req.json()
    except Exception:
        body = {}
    signal = body.get("signal") if isinstance(body, dict) and isinstance(body.get("signal"), dict) else target.current_trade_signal()
    if not signal:
        return JSONResponse({"ok": False, "error": "当前暂无 AI 挂单或持仓信号可预览"})
    data = await run_in_threadpool(MT5_TRADER.preview_signal, target.symbol, target.source, signal)
    return JSONResponse(data)


@app.post("/api/mt5/execute")
async def api_mt5_execute(req: Request):
    target = _active_engine()
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效的下单请求"}, status_code=400)
    action = str(body.get("action") or "place_pending").strip()
    if action == "cancel_orders":
        res = await run_in_threadpool(MT5_TRADER.cancel_orders, target.symbol, target.source, trigger="manual")
    elif action == "close_positions":
        res = await run_in_threadpool(
            MT5_TRADER.close_positions, target.symbol, target.source,
            half_only=bool(body.get("half_only")), trigger="manual",
        )
    elif action == "sync_sltp":
        sig = target.current_trade_signal()
        if not sig:
            return JSONResponse({"ok": False, "error": "当前暂无 AI 持仓/挂单信号"})
        res = await run_in_threadpool(
            MT5_TRADER.modify_positions_sl_tp, target.symbol, target.source,
            sl=sig["sl"], tp1=sig["tp1"], tp2=sig["tp2"], trigger="manual",
        )
    elif action in ("place_pending", "place_market"):
        sig = body.get("signal") if isinstance(body.get("signal"), dict) else target.current_trade_signal()
        if not sig:
            return JSONResponse({"ok": False, "error": "当前暂无 AI 挂单或持仓信号"})
        mode = "market" if action == "place_market" else "signal"
        res = await run_in_threadpool(
            MT5_TRADER.place_signal_order, target.symbol, target.source, sig,
            execution_mode=mode, replace_existing_pending=(mode != "market"), trigger="manual",
        )
    else:
        return JSONResponse({"ok": False, "error": f"不支持的动作：{action}"}, status_code=400)
    status = await run_in_threadpool(MT5_TRADER.get_status, target.symbol, target.source)
    return JSONResponse({"ok": bool(res.get("ok")), "result": res, "status": status})


@app.get("/api/harness2/state")
async def api_harness2_state():
    target = _active_engine()
    data = await run_in_threadpool(H2.get_state, target.symbol, target.source)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.post("/api/harness2/config")
async def api_harness2_config(req: Request):
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效的配置格式"}, status_code=400)
    cfg = H2.save_config(body)
    target = _active_engine()
    st = await run_in_threadpool(H2.get_state, target.symbol, target.source)
    return JSONResponse({"ok": True, "config": cfg, "state": st})


@app.post("/api/harness2/evolve")
async def api_harness2_evolve(req: Request):
    target = _active_engine()
    try:
        body = await req.json()
    except Exception:
        body = {}
    use_llm = bool(body.get("use_llm", True)) if isinstance(body, dict) else True
    res = await run_in_threadpool(
        H2.run_evolution_step,
        symbol=target.symbol,
        source=target.source,
        trigger="manual",
        use_llm=use_llm,
    )
    return JSONResponse(res)


@app.post("/api/harness2/rollback")
async def api_harness2_rollback(req: Request):
    target = _active_engine()
    body = await req.json()
    vid = body.get("version_id") if isinstance(body, dict) else None
    res = H2.rollback_harness(target.symbol, vid)
    st = await run_in_threadpool(H2.get_state, target.symbol, target.source)
    return JSONResponse({**res, "state": st})


@app.get("/api/paper/state")
def api_paper_state():
    target = _active_engine()
    return JSONResponse(PAPER.get_state(target.symbol, target.price), headers={"Cache-Control": "no-store"})


@app.post("/api/paper/config")
async def api_paper_config(req: Request):
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效的虚拟盘配置"}, status_code=400)
    st = PAPER.update_config(body)
    return JSONResponse({"ok": True, "state": st})


@app.post("/api/paper/reset")
async def api_paper_reset(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    init_bal = body.get("initial_balance") if isinstance(body, dict) else None
    st = PAPER.reset_account(init_bal)
    return JSONResponse({"ok": True, "message": f"虚拟盘已重置，初始资金 ${st['balance']}", "state": st})


@app.post("/api/model/list")
async def api_model_list(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效请求", "models": []}, status_code=400)
    res = await run_in_threadpool(
        MODEL_DISC.fetch_models,
        body.get("base"),
        body.get("port"),
        body.get("key"),
    )
    return JSONResponse(res, headers={"Cache-Control": "no-store"})


@app.post("/api/paper/order")
async def api_paper_order(req: Request):
    target = _active_engine()
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "无效的虚拟盘请求"}, status_code=400)
    action = str(body.get("action") or "place_pending").strip()
    cur_px = target.price
    if action == "cancel_order":
        res = PAPER.cancel_orders(symbol=target.symbol, order_id=body.get("order_id"))
        return JSONResponse(res)
    if action == "close_position":
        res = PAPER.close_positions(
            symbol=target.symbol,
            pos_id=body.get("pos_id"),
            current_price=cur_px,
            half_only=bool(body.get("half_only")),
            reason="手动平半" if body.get("half_only") else "手动平仓",
        )
        return JSONResponse(res)
    if action == "sync_sltp":
        sig = target.current_trade_signal()
        if not sig:
            return JSONResponse({"ok": False, "error": "当前暂无 AI 持仓或挂单信号"})
        return JSONResponse(PAPER.modify_positions_sl_tp(target.symbol, sl=sig["sl"], tp1=sig["tp1"], tp2=sig["tp2"]))
    if action in ("place_pending", "place_market"):
        sig = body.get("signal") if isinstance(body.get("signal"), dict) else target.current_trade_signal()
        if not sig:
            return JSONResponse({"ok": False, "error": "当前暂无 AI 挂单或持仓信号"})
        kind = "market" if action == "place_market" else str(sig.get("kind") or "limit")
        return JSONResponse(PAPER.place_order(
            symbol=target.symbol, side=sig["side"], kind=kind,
            entry=float(sig["entry"]), sl=float(sig["sl"]),
            tp1=float(sig["tp1"]), tp2=float(sig.get("tp2") or sig["tp1"]),
            current_price=cur_px, replace_pending=(kind != "market"),
            trigger="manual", comment="跟随AI信号",
        ))
    if action in ("manual_buy", "manual_sell"):
        if cur_px is None or cur_px <= 0:
            return JSONResponse({"ok": False, "error": "行情尚未就绪，暂无最新价格"})
        side = "buy" if action == "manual_buy" else "sell"
        st_view = target.state()
        atr = float(st_view.get("atr") or 0.0)
        if atr <= 0:
            atr = cur_px * 0.004
        sl_dist = max(atr * 1.5, cur_px * 0.002)
        tp1_dist = sl_dist * 1.5
        tp2_dist = sl_dist * 3.0
        sl = float(body["sl"]) if body.get("sl") else (cur_px - sl_dist if side == "buy" else cur_px + sl_dist)
        tp1 = float(body["tp1"]) if body.get("tp1") else (cur_px + tp1_dist if side == "buy" else cur_px - tp1_dist)
        tp2 = float(body["tp2"]) if body.get("tp2") else (cur_px + tp2_dist if side == "buy" else cur_px - tp2_dist)
        return JSONResponse(PAPER.place_order(
            symbol=target.symbol, side=side, kind="market",
            entry=cur_px, sl=sl, tp1=tp1, tp2=tp2,
            current_price=cur_px, replace_pending=False,
            trigger="manual", comment="手动虚拟市价单",
        ))
    return JSONResponse({"ok": False, "error": f"不支持的虚拟盘操作：{action}"}, status_code=400)


@app.get("/api/stream")
def api_stream():
    """AI 实时分析：SSE 流式推送（思考 + 正文增量）。"""
    return StreamingResponse((manager or engine).stream_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
if BINANCE_GUIDE.exists():
    app.mount("/binance-guide", StaticFiles(directory=BINANCE_GUIDE, html=True), name="binance-guide")
if CLOUD_GUIDE.exists():
    app.mount("/cloud-guide", StaticFiles(directory=CLOUD_GUIDE, html=True), name="cloud-guide")
if VIZ.exists():
    app.mount("/replay", StaticFiles(directory=VIZ, html=True), name="replay")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
