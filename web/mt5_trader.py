"""MetaTrader 5 下单执行模块（仅 Windows 本机可用）。

支持：
- 半自动：根据当前看盘 AI 挂单/持仓信号，预估手数与风险后一键发送到 MT5；
- 全自动：AI 挂单、改单、撤单、改止盈止损、TP1 半仓止盈、平仓时自动同步到 MT5；
- 风控保护：默认关闭总开关、默认关闭自动跟单、实盘真钱账户二次开关、独立 Magic Number 隔离。
"""
from __future__ import annotations

import collections
import dataclasses
import json
import math
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

from sim import harness2 as H2
from web import mt5_feed as MT5

MAGIC = 20261222
COMMENT_PREFIX = "SET|"
_CFG_FILE = Path(__file__).resolve().parent / ".mt5_trade_cfg.json"

_DEFAULT_CFG: dict[str, Any] = {
    "enabled": False,
    "auto_sync": False,
    "allow_real_account": False,
    "sizing_mode": "risk_pct",   # risk_pct | risk_money | fixed_lots
    "risk_pct": 1.0,             # 账户净值百分比 (%)
    "risk_money": 100.0,         # 单笔风险金额（账户币种）
    "fixed_lots": 0.01,          # 固定手数
    "max_lots": 5.0,             # 单笔最大手数硬上限
    "tp_mode": "split",          # split (TP1+TP2 拆两笔) | tp1 | tp2
    "deviation": 30,             # 允许滑点（点）
    "symbol_override": "",       # 留空自动将当前品种映射到 MT5 品种
}

_BINANCE_TO_MT5_BASE = {
    "XAUUSDT": "XAUUSD",
    "XAUTUSDT": "XAUUSD",
    "PAXGUSDT": "XAUUSD",
    "XAGUSDT": "XAGUSD",
    "BTCUSDT": "BTCUSD",
    "ETHUSDT": "ETHUSD",
    "SOLUSDT": "SOLUSD",
    "BNBUSDT": "BNBUSD",
    "XRPUSDT": "XRPUSD",
    "EURUSDT": "EURUSD",
    "GBPUSDT": "GBPUSD",
}

_RETCODE_DESC = {
    10004: "重新报价 (REQUOTE)",
    10006: "请求被拒绝 (REJECT)",
    10007: "请求已取消 (CANCEL)",
    10008: "挂单已提交 (PLACED)",
    10009: "执行成功 (DONE)",
    10010: "部分成交 (DONE_PARTIAL)",
    10013: "无效请求参数 (INVALID)",
    10014: "无效手数 (INVALID_VOLUME)",
    10015: "无效价格 (INVALID_PRICE)",
    10016: "无效止损/止盈距离 (INVALID_STOPS)",
    10017: "交易已禁用 (TRADE_DISABLED)",
    10018: "市场休市 (MARKET_CLOSED)",
    10019: "保证金不足 (NO_MONEY)",
    10021: "无报价 (NO_QUOTES)",
    10025: "无变化 (NO_CHANGES)",
    10026: "终端未开启算法交易 (AUTOTRADING_DISABLED_BY_SERVER)",
    10027: "请在 MT5 顶部点击开启「算法交易」按钮 (CLIENT_DISABLES_AT)",
    10030: "不支持的成交模式 (INVALID_FILL)",
    10031: "未连接交易服务器 (CONNECTION)",
}

_cfg_lock = threading.RLock()
_log_lock = threading.Lock()
_logs: collections.deque[dict[str, Any]] = collections.deque(maxlen=40)


def _record(action: str, ok: bool, message: str, **extra: Any) -> dict[str, Any]:
    entry = {
        "time": int(time.time()),
        "action": action,
        "ok": bool(ok),
        "message": str(message),
        **extra,
    }
    with _log_lock:
        _logs.appendleft(entry)
    return entry


def recent_logs(limit: int = 20) -> list[dict[str, Any]]:
    with _log_lock:
        return list(_logs)[:limit]


def _clamp_cfg(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(_DEFAULT_CFG)
    if not isinstance(raw, dict):
        return cfg
    for k in ("enabled", "auto_sync", "allow_real_account"):
        if k in raw:
            cfg[k] = bool(raw[k])
    mode = str(raw.get("sizing_mode", cfg["sizing_mode"])).strip()
    if mode in ("risk_pct", "risk_money", "fixed_lots"):
        cfg["sizing_mode"] = mode
    tp_mode = str(raw.get("tp_mode", cfg["tp_mode"])).strip()
    if tp_mode in ("split", "tp1", "tp2"):
        cfg["tp_mode"] = tp_mode
    try:
        cfg["risk_pct"] = round(max(0.05, min(20.0, float(raw.get("risk_pct", cfg["risk_pct"])))), 2)
    except (TypeError, ValueError):
        pass
    try:
        cfg["risk_money"] = round(max(1.0, min(1_000_000.0, float(raw.get("risk_money", cfg["risk_money"])))), 2)
    except (TypeError, ValueError):
        pass
    try:
        cfg["fixed_lots"] = round(max(0.01, min(100.0, float(raw.get("fixed_lots", cfg["fixed_lots"])))), 4)
    except (TypeError, ValueError):
        pass
    try:
        cfg["max_lots"] = round(max(0.01, min(500.0, float(raw.get("max_lots", cfg["max_lots"])))), 4)
    except (TypeError, ValueError):
        pass
    try:
        cfg["deviation"] = max(0, min(500, int(raw.get("deviation", cfg["deviation"]))))
    except (TypeError, ValueError):
        pass
    sym_ov = raw.get("symbol_override", cfg["symbol_override"])
    if isinstance(sym_ov, str):
        cfg["symbol_override"] = sym_ov.strip()[:64]
    return cfg


def load_config() -> dict[str, Any]:
    with _cfg_lock:
        try:
            raw = json.loads(_CFG_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        return _clamp_cfg(raw)


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    with _cfg_lock:
        merged = load_config()
        if isinstance(patch, dict):
            merged.update(patch)
        cfg = _clamp_cfg(merged)
        _CFG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CFG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _CFG_FILE)
        return cfg


def map_symbol(watch_symbol: str, source: str, cfg: dict[str, Any] | None = None) -> str:
    """将当前看盘品种（如币安 XAUUSDT 或 TradingView OANDA:XAUUSD）映射为 MT5 品种基础名。"""
    cfg = cfg if cfg is not None else load_config()
    override = (cfg.get("symbol_override") or "").strip()
    if override:
        return override
    sym = (watch_symbol or "").strip()
    if ":" in sym:
        sym = sym.split(":", 1)[1].strip()
    if source == "mt5":
        return sym
    upper = sym.upper()
    if upper in _BINANCE_TO_MT5_BASE:
        return _BINANCE_TO_MT5_BASE[upper]
    if upper.endswith("USDT") and len(upper) > 4:
        return upper[:-1]  # e.g. DOGEUSDT -> DOGEUSD
    return sym


def _step_decimals(step: float) -> int:
    if step <= 0 or step >= 1:
        return 0
    s = f"{step:.8f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def _floor_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    dec = _step_decimals(step)
    # 避免浮点精度截断（如 0.3 / 0.1 = 2.9999999999999996）
    n = math.floor((value + 1e-12) / step)
    return round(n * step, dec)


def compute_lots(
    *,
    entry: float,
    sl: float,
    account_equity: float,
    tick_size: float,
    tick_value: float,
    vol_min: float,
    vol_max: float,
    vol_step: float,
    cfg: dict[str, Any],
    risk_scale: float = 1.0,
) -> dict[str, Any]:
    """按风控设置计算单笔手数与 TP1/TP2 拆单方案（支持 Harness² 动态风险缩放）。"""
    mode = cfg.get("sizing_mode", "risk_pct")
    max_lots = min(float(vol_max or 100.0), float(cfg.get("max_lots", 5.0)))
    vol_min = max(0.001, float(vol_min or 0.01))
    vol_step = max(0.001, float(vol_step or 0.01))
    risk_scale = max(0.25, min(1.5, float(risk_scale or 1.0)))

    sl_dist = abs(float(entry) - float(sl))
    risk_per_lot = 0.0
    if tick_size > 0 and tick_value > 0 and sl_dist > 0:
        risk_per_lot = (sl_dist / tick_size) * tick_value

    target_risk = 0.0
    note = ""
    if mode == "fixed_lots":
        raw_lots = float(cfg.get("fixed_lots", 0.01)) * risk_scale
        target_risk = raw_lots * risk_per_lot
    else:
        if mode == "risk_pct":
            target_risk = max(0.0, float(account_equity)) * (float(cfg.get("risk_pct", 1.0)) / 100.0) * risk_scale
        else:
            target_risk = float(cfg.get("risk_money", 100.0)) * risk_scale
        if risk_per_lot <= 0:
            raw_lots = vol_min
            note = "无法读取点值或止损距离为 0，已回退最小手数"
        else:
            raw_lots = target_risk / risk_per_lot

    lots = _floor_step(min(raw_lots, max_lots), vol_step)
    if lots < vol_min:
        lots = vol_min
        if mode != "fixed_lots" and risk_per_lot > 0 and lots * risk_per_lot > target_risk * 1.05:
            note = f"按风险计算低于最小手数 {vol_min}，已按最小手数估算（请留意实际风险）"

    est_risk = round(lots * risk_per_lot, 2) if risk_per_lot > 0 else None

    tp_mode = cfg.get("tp_mode", "split")
    legs: list[dict[str, Any]] = []
    if tp_mode == "split" and lots >= round(2 * vol_min - 1e-12, _step_decimals(vol_step) + 1):
        lot1 = _floor_step(lots / 2.0, vol_step)
        lot2 = _floor_step(lots - lot1, vol_step)
        if lot1 >= vol_min and lot2 >= vol_min:
            legs = [
                {"tag": "TP1", "lots": lot1, "tp_field": "tp1"},
                {"tag": "TP2", "lots": lot2, "tp_field": "tp2"},
            ]
    if not legs:
        field = "tp2" if tp_mode == "tp2" else "tp1"
        if tp_mode == "split" and not note:
            note = f"总手数 {lots} 不足以拆两笔（需 ≥ {round(2 * vol_min, _step_decimals(vol_step))} 手），已按单笔 TP1 执行"
        legs = [{"tag": field.upper(), "lots": lots, "tp_field": field}]

    return {
        "lots": lots,
        "legs": legs,
        "target_risk": round(target_risk, 2) if target_risk > 0 else None,
        "estimated_risk": est_risk,
        "risk_per_lot": round(risk_per_lot, 2) if risk_per_lot > 0 else None,
        "vol_min": vol_min,
        "vol_max": max_lots,
        "vol_step": vol_step,
        "note": note,
    }


def _trade_mode_label(mt5, trade_mode: int) -> tuple[str, bool]:
    demo = getattr(mt5, "ACCOUNT_TRADE_MODE_DEMO", 0)
    contest = getattr(mt5, "ACCOUNT_TRADE_MODE_CONTEST", 1)
    real = getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
    if trade_mode == demo:
        return "模拟账户", False
    if trade_mode == contest:
        return "竞赛账户", False
    if trade_mode == real:
        return "实盘账户", True
    return f"未知({trade_mode})", True


def _pick_filling(mt5, symbol_info, *, pending: bool) -> int:
    if pending:
        return getattr(mt5, "ORDER_FILLING_RETURN", 2)
    mask = int(getattr(symbol_info, "filling_mode", 0) or 0)
    if mask & 2:
        return getattr(mt5, "ORDER_FILLING_IOC", 1)
    if mask & 1:
        return getattr(mt5, "ORDER_FILLING_FOK", 0)
    return getattr(mt5, "ORDER_FILLING_RETURN", 2)


def _format_retcode(res) -> str:
    if res is None:
        return "MT5 未返回执行结果"
    code = int(getattr(res, "retcode", -1))
    desc = _RETCODE_DESC.get(code, "")
    comment = getattr(res, "comment", "") or ""
    if desc and comment:
        return f"[{code}] {desc} ({comment})"
    return f"[{code}] {desc or comment or '未知错误'}"


def _is_ok_retcode(mt5, res) -> bool:
    if res is None:
        return False
    ok_codes = {
        getattr(mt5, "TRADE_RETCODE_DONE", 10009),
        getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
        getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010),
        getattr(mt5, "TRADE_RETCODE_NO_CHANGES", 10025),
    }
    return int(getattr(res, "retcode", -1)) in ok_codes


def _resolve_mt5_symbol(mt5, watch_symbol: str, source: str, cfg: dict[str, Any]) -> str:
    base = map_symbol(watch_symbol, source, cfg)
    resolved = MT5._resolve(mt5, base)
    if not mt5.symbol_select(resolved, True):
        raise RuntimeError(f"MT5 无法选中品种 {resolved}：{mt5.last_error()}")
    return resolved


def _check_trade_guard(mt5, cfg: dict[str, Any], *, require_enabled: bool = True) -> tuple[Any, Any]:
    if sys.platform != "win32":
        raise RuntimeError("MT5 下单仅支持 Windows 本机，当前系统不支持。")
    if require_enabled and not cfg.get("enabled"):
        raise RuntimeError("MT5 下单总开关未开启，请先在「设置 → MT5 交易下单」中启用。")
    term = mt5.terminal_info()
    if term is None or not term.connected:
        raise RuntimeError("MT5 终端未连接经纪商，请检查终端登录状态。")
    if not getattr(term, "trade_allowed", True):
        raise RuntimeError("MT5 终端未开启「算法交易」，请在 MT5 顶部工具栏点击启用后再试。")
    acc = mt5.account_info()
    if acc is None:
        raise RuntimeError(f"无法读取 MT5 账户信息：{mt5.last_error()}")
    if not getattr(acc, "trade_allowed", True):
        raise RuntimeError("当前 MT5 账户未开放交易权限。")
    label, is_real = _trade_mode_label(mt5, int(getattr(acc, "trade_mode", 2)))
    if is_real and not cfg.get("allow_real_account"):
        raise RuntimeError(f"当前连接的是「{label}」(#{acc.login})，为防误操作已拦截。如需真钱下单请在设置中勾选「允许实盘真钱账户下单」。")
    return term, acc


def get_status(watch_symbol: str, source: str) -> dict[str, Any]:
    """查询 MT5 连接状态、账户信息、映射品种、本工具管理的挂单与持仓。"""
    cfg = load_config()
    mapped_base = map_symbol(watch_symbol, source, cfg)
    base_resp: dict[str, Any] = {
        "platform_supported": sys.platform == "win32",
        "connected": False,
        "error": "",
        "mapped_base": mapped_base,
        "resolved_symbol": "",
        "account": None,
        "terminal_trade_allowed": False,
        "tick": None,
        "positions": [],
        "orders": [],
        "config": cfg,
        "logs": recent_logs(20),
    }
    if sys.platform != "win32":
        base_resp["error"] = "MT5 仅支持 Windows 本机运行"
        return base_resp

    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            term = mt5.terminal_info()
            acc = mt5.account_info()
            if acc is None:
                raise RuntimeError(f"无法读取 MT5 账户：{mt5.last_error()}")
            label, is_real = _trade_mode_label(mt5, int(getattr(acc, "trade_mode", 2)))
            base_resp["connected"] = True
            base_resp["terminal_trade_allowed"] = bool(getattr(term, "trade_allowed", False))
            base_resp["account"] = {
                "login": int(acc.login),
                "server": str(acc.server),
                "currency": str(acc.currency),
                "balance": round(float(acc.balance), 2),
                "equity": round(float(acc.equity), 2),
                "margin_free": round(float(acc.margin_free), 2),
                "profit": round(float(acc.profit), 2),
                "leverage": int(getattr(acc, "leverage", 0) or 0),
                "trade_mode": label,
                "is_real": is_real,
            }
            try:
                sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
                base_resp["resolved_symbol"] = sym
                tk = mt5.symbol_info_tick(sym)
                if tk is not None:
                    base_resp["tick"] = {"bid": float(tk.bid), "ask": float(tk.ask)}
                pos_list = mt5.positions_get(symbol=sym) or ()
                for p in pos_list:
                    if int(getattr(p, "magic", 0)) != MAGIC:
                        continue
                    base_resp["positions"].append({
                        "ticket": int(p.ticket),
                        "symbol": str(p.symbol),
                        "side": "buy" if int(p.type) == getattr(mt5, "POSITION_TYPE_BUY", 0) else "sell",
                        "volume": float(p.volume),
                        "open_price": float(p.price_open),
                        "current_price": float(p.price_current),
                        "sl": float(p.sl),
                        "tp": float(p.tp),
                        "profit": round(float(p.profit), 2),
                        "comment": str(getattr(p, "comment", "")),
                    })
                ord_list = mt5.orders_get(symbol=sym) or ()
                for o in ord_list:
                    if int(getattr(o, "magic", 0)) != MAGIC:
                        continue
                    otype = int(o.type)
                    is_buy = otype in (
                        getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2),
                        getattr(mt5, "ORDER_TYPE_BUY_STOP", 4),
                    )
                    is_stop = otype in (
                        getattr(mt5, "ORDER_TYPE_BUY_STOP", 4),
                        getattr(mt5, "ORDER_TYPE_SELL_STOP", 5),
                    )
                    base_resp["orders"].append({
                        "ticket": int(o.ticket),
                        "symbol": str(o.symbol),
                        "side": "buy" if is_buy else "sell",
                        "kind": "stop" if is_stop else "limit",
                        "volume": float(o.volume_current),
                        "price": float(o.price_open),
                        "sl": float(o.sl),
                        "tp": float(o.tp),
                        "comment": str(getattr(o, "comment", "")),
                    })
            except Exception as sym_exc:
                base_resp["error"] = str(sym_exc)
    except Exception as exc:
        base_resp["error"] = str(exc)
    return base_resp


def preview_signal(watch_symbol: str, source: str, signal: dict[str, Any]) -> dict[str, Any]:
    """根据当前看盘信号预览 MT5 下单手数、拆单与风险估算（不发单）。"""
    cfg = load_config()
    try:
        side = str(signal.get("side", "")).lower()
        if side not in ("buy", "sell"):
            return {"ok": False, "error": "当前没有有效的做多/做空信号"}
        entry = float(signal["entry"])
        sl = float(signal["sl"])
        tp1 = float(signal["tp1"])
        tp2 = float(signal.get("tp2") or tp1)
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "error": "信号缺少入场价、止损或止盈参数"}

    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            acc = mt5.account_info()
            if acc is None:
                raise RuntimeError("无法读取 MT5 账户信息")
            sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
            info = mt5.symbol_info(sym)
            tk = mt5.symbol_info_tick(sym)
            if info is None or tk is None:
                raise RuntimeError(f"无法获取 MT5 品种 {sym} 规格或报价")
            h2_pol = H2.get_execution_policy(watch_symbol)
            sizing = compute_lots(
                entry=entry,
                sl=sl,
                account_equity=float(acc.equity or acc.balance),
                tick_size=float(info.trade_tick_size or info.point),
                tick_value=float(getattr(info, "trade_tick_value_loss", 0) or info.trade_tick_value),
                vol_min=float(info.volume_min),
                vol_max=float(info.volume_max),
                vol_step=float(info.volume_step),
                cfg=cfg,
                risk_scale=h2_pol["risk_scale"],
            )
            digits = int(info.digits)
            label, is_real = _trade_mode_label(mt5, int(getattr(acc, "trade_mode", 2)))
            return {
                "ok": True,
                "symbol": sym,
                "digits": digits,
                "bid": float(tk.bid),
                "ask": float(tk.ask),
                "currency": str(acc.currency),
                "account_mode": label,
                "is_real": is_real,
                "side": side,
                "kind": str(signal.get("kind") or "market"),
                "entry": round(entry, digits),
                "sl": round(sl, digits),
                "tp1": round(tp1, digits),
                "tp2": round(tp2, digits),
                "harness2": h2_pol,
                **sizing,
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _cancel_symbol_orders_unlocked(mt5, sym: str) -> tuple[int, list[str]]:
    orders = mt5.orders_get(symbol=sym) or ()
    cancelled = 0
    errors: list[str] = []
    for o in orders:
        if int(getattr(o, "magic", 0)) != MAGIC:
            continue
        req = {
            "action": getattr(mt5, "TRADE_ACTION_REMOVE", 8),
            "order": int(o.ticket),
            "symbol": sym,
            "magic": MAGIC,
        }
        res = mt5.order_send(req)
        if _is_ok_retcode(mt5, res):
            cancelled += 1
        else:
            errors.append(f"撤单 #{o.ticket} 失败：{_format_retcode(res)}")
    return cancelled, errors


def _close_position_unlocked(mt5, pos, info, deviation: int, volume: float | None = None, tag: str = "close") -> tuple[bool, str]:
    tk = mt5.symbol_info_tick(pos.symbol)
    if tk is None:
        return False, f"无法获取 {pos.symbol} 实时报价"
    is_buy = int(pos.type) == getattr(mt5, "POSITION_TYPE_BUY", 0)
    close_type = getattr(mt5, "ORDER_TYPE_SELL", 1) if is_buy else getattr(mt5, "ORDER_TYPE_BUY", 0)
    price = float(tk.bid) if is_buy else float(tk.ask)
    vol = float(pos.volume) if volume is None else float(volume)
    req = {
        "action": getattr(mt5, "TRADE_ACTION_DEAL", 1),
        "symbol": str(pos.symbol),
        "position": int(pos.ticket),
        "volume": vol,
        "type": close_type,
        "price": round(price, int(info.digits)),
        "deviation": deviation,
        "magic": MAGIC,
        "comment": f"{COMMENT_PREFIX}{tag}"[:31],
        "type_time": getattr(mt5, "ORDER_TIME_GTC", 0),
        "type_filling": _pick_filling(mt5, info, pending=False),
    }
    res = mt5.order_send(req)
    if _is_ok_retcode(mt5, res):
        return True, f"平仓 #{pos.ticket} ({vol} 手 @ {price})"
    return False, f"平仓 #{pos.ticket} 失败：{_format_retcode(res)}"


def _resolve_pending_type(mt5, side: str, kind: str, entry: float, bid: float, ask: float) -> int:
    if side == "buy":
        if kind == "stop":
            return getattr(mt5, "ORDER_TYPE_BUY_STOP", 4)
        if kind == "limit":
            return getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)
        return getattr(mt5, "ORDER_TYPE_BUY_STOP", 4) if entry >= ask else getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)
    else:
        if kind == "stop":
            return getattr(mt5, "ORDER_TYPE_SELL_STOP", 5)
        if kind == "limit":
            return getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3)
        return getattr(mt5, "ORDER_TYPE_SELL_STOP", 5) if entry <= bid else getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3)


def place_signal_order(
    watch_symbol: str,
    source: str,
    signal: dict[str, Any],
    *,
    execution_mode: str = "signal",   # signal (按AI挂单类型) | market (按当前市价)
    replace_existing_pending: bool = True,
    trigger: str = "manual",
) -> dict[str, Any]:
    """根据 AI 信号在 MT5 下单（支持挂单或市价，支持 TP1+TP2 自动拆单）。"""
    cfg = load_config()
    try:
        side = str(signal.get("side", "")).lower()
        if side not in ("buy", "sell"):
            raise ValueError("缺少有效方向 (buy/sell)")
        entry = float(signal["entry"])
        sl = float(signal["sl"])
        tp1 = float(signal["tp1"])
        tp2 = float(signal.get("tp2") or tp1)
        kind = str(signal.get("kind") or "limit").lower()
    except (KeyError, TypeError, ValueError) as exc:
        return _record("order", False, f"信号参数不完整：{exc}", trigger=trigger)

    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            _, acc = _check_trade_guard(mt5, cfg, require_enabled=True)
            sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
            info = mt5.symbol_info(sym)
            tk = mt5.symbol_info_tick(sym)
            if info is None or tk is None:
                raise RuntimeError(f"无法读取品种 {sym} 规格或实时报价")

            digits = int(info.digits)
            bid, ask = float(tk.bid), float(tk.ask)
            is_market = execution_mode == "market"
            order_price = (ask if side == "buy" else bid) if is_market else round(entry, digits)
            sl_px = round(sl, digits)
            tp_map = {"tp1": round(tp1, digits), "tp2": round(tp2, digits)}

            # 校验方向与止损止盈合法性（防反手或市价已越过止损）
            if side == "buy":
                if not (sl_px < order_price < tp_map["tp1"]):
                    raise RuntimeError(f"多单价位不合法：SL({sl_px}) < 入场({order_price}) < TP1({tp_map['tp1']})")
            else:
                if not (tp_map["tp1"] < order_price < sl_px):
                    raise RuntimeError(f"空单价位不合法：TP1({tp_map['tp1']}) < 入场({order_price}) < SL({sl_px})")

            if replace_existing_pending and not is_market:
                _cancel_symbol_orders_unlocked(mt5, sym)

            h2_pol = H2.get_execution_policy(watch_symbol)
            eff_deviation = int(cfg.get("deviation", 30)) + int(h2_pol.get("extra_deviation", 0))
            sizing = compute_lots(
                entry=order_price,
                sl=sl_px,
                account_equity=float(acc.equity or acc.balance),
                tick_size=float(info.trade_tick_size or info.point),
                tick_value=float(getattr(info, "trade_tick_value_loss", 0) or info.trade_tick_value),
                vol_min=float(info.volume_min),
                vol_max=float(info.volume_max),
                vol_step=float(info.volume_step),
                cfg=cfg,
                risk_scale=h2_pol["risk_scale"],
            )

            placed: list[dict[str, Any]] = []
            errors: list[str] = []
            for leg in sizing["legs"]:
                tp_px = tp_map[leg["tp_field"]]
                if is_market:
                    otype = getattr(mt5, "ORDER_TYPE_BUY", 0) if side == "buy" else getattr(mt5, "ORDER_TYPE_SELL", 1)
                    action = getattr(mt5, "TRADE_ACTION_DEAL", 1)
                    filling = _pick_filling(mt5, info, pending=False)
                else:
                    otype = _resolve_pending_type(mt5, side, kind, order_price, bid, ask)
                    action = getattr(mt5, "TRADE_ACTION_PENDING", 5)
                    filling = _pick_filling(mt5, info, pending=True)
                req = {
                    "action": action,
                    "symbol": sym,
                    "volume": float(leg["lots"]),
                    "type": otype,
                    "price": round(order_price, digits),
                    "sl": sl_px,
                    "tp": tp_px,
                    "deviation": eff_deviation,
                    "magic": MAGIC,
                    "comment": f"{COMMENT_PREFIX}{leg['tag']}"[:31],
                    "type_time": getattr(mt5, "ORDER_TIME_GTC", 0),
                    "type_filling": filling,
                }
                res = mt5.order_send(req)
                if _is_ok_retcode(mt5, res):
                    placed.append({
                        "ticket": int(getattr(res, "order", 0) or 0),
                        "tag": leg["tag"],
                        "lots": leg["lots"],
                        "price": order_price,
                        "sl": sl_px,
                        "tp": tp_px,
                    })
                else:
                    errors.append(f"{leg['tag']} ({leg['lots']}手) 失败：{_format_retcode(res)}")

            if placed and not errors:
                desc = " + ".join(f"{p['tag']}:{p['lots']}手(TP {p['tp']})" for p in placed)
                mode_cn = "市价" if is_market else ("突破挂单" if kind == "stop" else "限价挂单")
                side_cn = "做多" if side == "buy" else "做空"
                msg = f"{sym} {side_cn}{mode_cn} @ {order_price} | SL {sl_px} | {desc}"
                return _record("order", True, msg, symbol=sym, side=side, placed=placed, trigger=trigger)
            if placed and errors:
                msg = f"部分下单成功（{len(placed)} 笔），部分失败：{'；'.join(errors)}"
                return _record("order", False, msg, symbol=sym, side=side, placed=placed, trigger=trigger)
            return _record("order", False, "；".join(errors) or "下单失败", symbol=sym, side=side, trigger=trigger)
    except Exception as exc:
        return _record("order", False, str(exc), trigger=trigger)


def cancel_orders(watch_symbol: str, source: str, *, trigger: str = "manual") -> dict[str, Any]:
    cfg = load_config()
    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            _check_trade_guard(mt5, cfg, require_enabled=True)
            sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
            cancelled, errors = _cancel_symbol_orders_unlocked(mt5, sym)
            if errors:
                return _record("cancel", False, "；".join(errors), symbol=sym, cancelled=cancelled, trigger=trigger)
            msg = f"已撤销 {sym} {cancelled} 笔挂单" if cancelled else f"{sym} 当前无本工具挂单"
            return _record("cancel", True, msg, symbol=sym, cancelled=cancelled, trigger=trigger)
    except Exception as exc:
        return _record("cancel", False, str(exc), trigger=trigger)


def close_positions(watch_symbol: str, source: str, *, half_only: bool = False, trigger: str = "manual") -> dict[str, Any]:
    cfg = load_config()
    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            _check_trade_guard(mt5, cfg, require_enabled=True)
            sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
            info = mt5.symbol_info(sym)
            if info is None:
                raise RuntimeError(f"无法读取品种 {sym} 规格")
            pos_list = [p for p in (mt5.positions_get(symbol=sym) or ()) if int(getattr(p, "magic", 0)) == MAGIC]
            if not pos_list:
                return _record("close", True, f"{sym} 当前无本工具持仓", symbol=sym, closed=0, trigger=trigger)

            deviation = int(cfg.get("deviation", 30))
            vol_min = float(info.volume_min or 0.01)
            vol_step = float(info.volume_step or 0.01)
            ok_msgs, err_msgs = [], []
            for p in pos_list:
                if half_only:
                    # 若是拆单里的 TP1/TP2 腿，MT5 经纪商已自动处理 TP1 平半，无需再次手动平半
                    if f"{COMMENT_PREFIX}TP1" in str(getattr(p, "comment", "")) or f"{COMMENT_PREFIX}TP2" in str(getattr(p, "comment", "")):
                        continue
                    half_vol = _floor_step(float(p.volume) / 2.0, vol_step)
                    if half_vol < vol_min or float(p.volume) - half_vol < vol_min:
                        continue
                    ok, msg = _close_position_unlocked(mt5, p, info, deviation, volume=half_vol, tag="tp1")
                else:
                    ok, msg = _close_position_unlocked(mt5, p, info, deviation, volume=None, tag="close")
                (ok_msgs if ok else err_msgs).append(msg)

            if not half_only:
                _cancel_symbol_orders_unlocked(mt5, sym)

            if err_msgs:
                return _record("close", False, "；".join(err_msgs), symbol=sym, trigger=trigger)
            if not ok_msgs:
                return _record("close", True, f"{sym} 无需手动平半（已由拆单或最小手数处理）", symbol=sym, trigger=trigger)
            return _record("close", True, "；".join(ok_msgs), symbol=sym, trigger=trigger)
    except Exception as exc:
        return _record("close", False, str(exc), trigger=trigger)


def modify_positions_sl_tp(
    watch_symbol: str,
    source: str,
    *,
    sl: float,
    tp1: float,
    tp2: float,
    trigger: str = "manual",
) -> dict[str, Any]:
    cfg = load_config()
    try:
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            _check_trade_guard(mt5, cfg, require_enabled=True)
            sym = _resolve_mt5_symbol(mt5, watch_symbol, source, cfg)
            info = mt5.symbol_info(sym)
            if info is None:
                raise RuntimeError(f"无法读取品种 {sym} 规格")
            digits = int(info.digits)
            pos_list = [p for p in (mt5.positions_get(symbol=sym) or ()) if int(getattr(p, "magic", 0)) == MAGIC]
            if not pos_list:
                return _record("modify", True, f"{sym} 当前无本工具持仓可修改", symbol=sym, trigger=trigger)

            sl_px = round(float(sl), digits)
            tp1_px = round(float(tp1), digits)
            tp2_px = round(float(tp2), digits)
            updated, errors = 0, []
            for p in pos_list:
                comment = str(getattr(p, "comment", ""))
                tp_px = tp1_px if f"{COMMENT_PREFIX}TP1" in comment else tp2_px
                req = {
                    "action": getattr(mt5, "TRADE_ACTION_SLTP", 6),
                    "symbol": sym,
                    "position": int(p.ticket),
                    "sl": sl_px,
                    "tp": tp_px,
                    "magic": MAGIC,
                }
                res = mt5.order_send(req)
                if _is_ok_retcode(mt5, res):
                    updated += 1
                else:
                    errors.append(f"修改 #{p.ticket} 失败：{_format_retcode(res)}")
            if errors:
                return _record("modify", False, "；".join(errors), symbol=sym, trigger=trigger)
            return _record("modify", True, f"已同步 {sym} {updated} 笔持仓止损 {sl_px} / 止盈", symbol=sym, trigger=trigger)
    except Exception as exc:
        return _record("modify", False, str(exc), trigger=trigger)


def sync_live_transition(
    *,
    watch_symbol: str,
    source: str,
    previous_order,
    current_order,
    previous_position,
    current_position,
    previous_done: bool,
    current_done: bool,
    previous_half_closed: bool,
) -> None:
    """LiveEngine 每根非离线收盘后的自动跟单同步入口（仅在 enabled + auto_sync 双开启时触发）。"""
    cfg = load_config()
    if not (cfg.get("enabled") and cfg.get("auto_sync")):
        return

    # 1. 局结束（止损/止盈/AI 平仓/超时平仓）→ 清理该品种由本工具管理的持仓与挂单
    if current_done and not previous_done:
        if previous_position is not None or current_position is not None:
            close_positions(watch_symbol, source, half_only=False, trigger="auto")
        elif previous_order is not None:
            cancel_orders(watch_symbol, source, trigger="auto")
        return

    # 2. TP1 半仓止盈（非拆单模式下补平一半）
    if (current_position is not None and not current_done
            and getattr(current_position, "half_closed", False) and not previous_half_closed):
        close_positions(watch_symbol, source, half_only=True, trigger="auto")

    # 3. 持仓止损/止盈被 AI 修改 → 同步修改 MT5 持仓 SL/TP
    if previous_position is not None and current_position is not None:
        if (current_position.side == previous_position.side
                and current_position.entry == previous_position.entry
                and any(getattr(previous_position, f) != getattr(current_position, f) for f in ("sl", "tp1", "tp2"))):
            modify_positions_sl_tp(
                watch_symbol, source,
                sl=current_position.sl, tp1=current_position.tp1, tp2=current_position.tp2,
                trigger="auto",
            )

    # 4. 新挂单或修改挂单（排除持仓期间的反向平仓挂单，反向平仓在局结束/触价平仓时处理）
    if current_order is not None and current_order != previous_order:
        reverse_exit = current_position is not None and current_order.side != current_position.side
        if not reverse_exit:
            sig = dataclasses.asdict(current_order)
            place_signal_order(
                watch_symbol, source, sig,
                execution_mode="signal",
                replace_existing_pending=True,
                trigger="auto",
            )
    elif previous_order is not None and current_order is None and current_position is None and previous_position is None:
        # AI 主动撤单（且未成交）
        cancel_orders(watch_symbol, source, trigger="auto")


def collect_execution_feedback(watch_symbol: str, source: str, lookback_hours: int = 72) -> dict[str, Any]:
    """收集本工具在 MT5 的真实历史成交与执行日志，供 Harness² 自主学习使用。"""
    logs = recent_logs(20)
    fail_count = sum(1 for x in logs if not x.get("ok"))
    out: dict[str, Any] = {
        "available": False,
        "deal_count": 0,
        "wins": 0,
        "losses": 0,
        "loss_streak": 0,
        "net_profit": 0.0,
        "fail_count": fail_count,
        "deals": [],
        "recent_logs": logs[:8],
    }
    if sys.platform != "win32":
        return out
    try:
        cfg = load_config()
        now = time.time()
        with MT5._terminal_lock:
            mt5 = MT5._terminal()
            raw_deals = mt5.history_deals_get(now - lookback_hours * 3600, now + 3600) or ()
            mapped = map_symbol(watch_symbol, source, cfg).upper()
            deals: list[dict[str, Any]] = []
            for d in raw_deals:
                if int(getattr(d, "magic", 0)) != MAGIC:
                    continue
                dsym = str(getattr(d, "symbol", ""))
                if mapped and mapped not in dsym.upper():
                    continue
                entry_flag = int(getattr(d, "entry", -1))
                # 1 = DEAL_ENTRY_OUT, 2 = DEAL_ENTRY_INOUT
                if entry_flag not in (1, 2):
                    continue
                pnl = float(getattr(d, "profit", 0.0)) + float(getattr(d, "swap", 0.0)) + float(getattr(d, "commission", 0.0))
                deals.append({
                    "ticket": int(getattr(d, "ticket", 0)),
                    "time": int(getattr(d, "time", 0)),
                    "symbol": dsym,
                    "volume": float(getattr(d, "volume", 0.0)),
                    "price": float(getattr(d, "price", 0.0)),
                    "profit": round(pnl, 2),
                    "comment": str(getattr(d, "comment", "")),
                })
            deals.sort(key=lambda x: x["time"], reverse=True)
            wins = sum(1 for x in deals if x["profit"] > 0)
            losses = sum(1 for x in deals if x["profit"] < 0)
            streak = 0
            for x in deals:
                if x["profit"] < 0:
                    streak += 1
                else:
                    break
            out.update({
                "available": True,
                "deal_count": len(deals),
                "wins": wins,
                "losses": losses,
                "loss_streak": streak,
                "net_profit": round(sum(x["profit"] for x in deals), 2),
                "deals": deals[:12],
            })
    except Exception:
        pass
    return out
