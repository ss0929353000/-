"""内置虚拟盘（模拟资金账户）交易引擎。

跨平台（Windows / macOS 均可用，无需 MT5 或交易所 API Key）：
- 维护独立虚拟资金账户（初始资金、杠杆、手续费、滑点、净值、保证金、最大回撤、资金曲线）；
- 跟随实时看盘行情自动撮合虚拟挂单（突破单/限价单）与持仓结算（止损、TP1 平半、TP2 全平）；
- 支持「半自动一键跟单 / 手动市价开平仓」与「开启 AI 自动同步虚拟盘」双模式；
- 成交结果自动汇入 Harness² 自主学习反馈闭环。
"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from sim import harness2 as H2

_STATE_FILE = Path(__file__).resolve().parent / ".paper_account.json"
_lock = threading.RLock()

_DEFAULT_CFG: dict[str, Any] = {
    "enabled": True,
    "auto_sync": False,          # 开启后自动跟随 AI 挂单/改单/撤单/平仓
    "initial_balance": 10000.0,  # 初始虚拟资金 (USD)
    "leverage": 20.0,            # 虚拟杠杆倍数
    "sizing_mode": "risk_pct",   # risk_pct | risk_money | fixed_notional
    "risk_pct": 1.0,             # 单笔止损风险占净值比例 (%)
    "risk_money": 100.0,         # 单笔固定风险金额 (USD)
    "fixed_notional": 1000.0,    # 固定名义仓位 (USD)
    "fee_bps": 4.0,              # 单边手续费 (bp, 4 = 0.04%)
    "slippage_bps": 1.0,         # 模拟滑点 (bp, 1 = 0.01%)
    "tp1_half_close": True,      # 到 TP1 自动平一半，剩半仓扛到 TP2
}


def _fresh_state(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = _clamp_cfg(cfg or {})
    bal = float(c["initial_balance"])
    now = int(time.time())
    return {
        "config": c,
        "balance": round(bal, 4),
        "peak_equity": round(bal, 4),
        "max_drawdown_pct": 0.0,
        "next_id": 1,
        "orders": [],
        "positions": [],
        "trades": [],
        "equity_curve": [{"t": now, "equity": round(bal, 2)}],
    }


def _clamp_cfg(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(_DEFAULT_CFG)
    if not isinstance(raw, dict):
        return cfg
    for k in ("enabled", "auto_sync", "tp1_half_close"):
        if k in raw:
            cfg[k] = bool(raw[k])
    mode = str(raw.get("sizing_mode", cfg["sizing_mode"])).strip()
    if mode in ("risk_pct", "risk_money", "fixed_notional"):
        cfg["sizing_mode"] = mode
    bounds = {
        "initial_balance": (100.0, 10_000_000.0, 2),
        "leverage": (1.0, 500.0, 1),
        "risk_pct": (0.1, 20.0, 2),
        "risk_money": (1.0, 1_000_000.0, 2),
        "fixed_notional": (10.0, 10_000_000.0, 2),
        "fee_bps": (0.0, 100.0, 2),
        "slippage_bps": (0.0, 100.0, 2),
    }
    for k, (lo, hi, dec) in bounds.items():
        if k in raw:
            try:
                cfg[k] = round(max(lo, min(hi, float(raw[k]))), dec)
            except (TypeError, ValueError):
                pass
    return cfg


_state_cache: dict[str, Any] | None = None
_last_prices: dict[str, float] = {}


def _load_unlocked() -> dict[str, Any]:
    global _state_cache
    if _state_cache is not None:
        return _state_cache
    try:
        raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "balance" in raw:
            st = _fresh_state(raw.get("config"))
            st["balance"] = float(raw.get("balance", st["balance"]))
            st["peak_equity"] = float(raw.get("peak_equity", st["balance"]))
            st["max_drawdown_pct"] = float(raw.get("max_drawdown_pct", 0.0))
            st["next_id"] = max(1, int(raw.get("next_id", 1)))
            st["orders"] = list(raw.get("orders") or [])
            st["positions"] = list(raw.get("positions") or [])
            st["trades"] = list(raw.get("trades") or [])[:120]
            st["equity_curve"] = list(raw.get("equity_curve") or st["equity_curve"])[-150:]
            _state_cache = st
            return _state_cache
    except (OSError, ValueError, TypeError):
        pass
    _state_cache = _fresh_state()
    return _state_cache


def _save_unlocked() -> None:
    if _state_cache is None:
        return
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state_cache, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _STATE_FILE)


def reload_from_disk() -> None:
    global _state_cache
    with _lock:
        _state_cache = None
        _load_unlocked()


def _unrealized(pos: dict[str, Any], price: float | None) -> float:
    if price is None or price <= 0:
        return 0.0
    diff = (price - float(pos["entry"])) if pos["side"] == "buy" else (float(pos["entry"]) - price)
    return diff * float(pos["qty"])


def _compute_metrics_unlocked(st: dict[str, Any]) -> dict[str, Any]:
    unreal = 0.0
    margin_used = 0.0
    lev = max(1.0, float(st["config"].get("leverage", 20.0)))
    pos_views: list[dict[str, Any]] = []
    for p in st["positions"]:
        px = _last_prices.get(p["symbol"], float(p["entry"]))
        upnl = _unrealized(p, px)
        notional = float(p["entry"]) * float(p["qty"])
        margin = notional / lev
        unreal += upnl
        margin_used += margin
        risk_unit = abs(float(p["entry"]) - float(p["sl"])) * float(p.get("initial_qty") or p["qty"])
        float_r = (upnl + float(p.get("realized_pnl", 0.0))) / risk_unit if risk_unit > 0 else 0.0
        pos_views.append({
            **p,
            "current_price": px,
            "unrealized_pnl": round(upnl, 2),
            "float_R": round(float_r, 2),
            "margin": round(margin, 2),
        })

    equity = float(st["balance"]) + unreal
    init_bal = max(1.0, float(st["config"].get("initial_balance", 10000.0)))
    if equity > st["peak_equity"]:
        st["peak_equity"] = round(equity, 4)
    dd = ((st["peak_equity"] - equity) / st["peak_equity"] * 100.0) if st["peak_equity"] > 0 else 0.0
    if dd > st["max_drawdown_pct"]:
        st["max_drawdown_pct"] = round(dd, 2)

    trades = st["trades"]
    wins = [t for t in trades if float(t.get("pnl", 0.0)) > 0]
    losses = [t for t in trades if float(t.get("pnl", 0.0)) < 0]
    gross_win = sum(float(t["pnl"]) for t in wins)
    gross_loss = abs(sum(float(t["pnl"]) for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    win_rate = round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0

    return {
        "balance": round(float(st["balance"]), 2),
        "equity": round(equity, 2),
        "unrealized_pnl": round(unreal, 2),
        "total_pnl": round(equity - init_bal, 2),
        "total_return_pct": round((equity - init_bal) / init_bal * 100.0, 2),
        "margin_used": round(margin_used, 2),
        "free_margin": round(max(0.0, equity - margin_used), 2),
        "max_drawdown_pct": round(float(st["max_drawdown_pct"]), 2),
        "trade_count": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": win_rate,
        "profit_factor": pf,
        "positions": pos_views,
        "orders": list(st["orders"]),
        "trades": list(trades[:30]),
        "equity_curve": list(st["equity_curve"][-60:]),
        "config": dict(st["config"]),
    }


def _calc_qty(st: dict[str, Any], symbol: str, entry: float, sl: float) -> tuple[float, float, dict[str, Any]]:
    cfg = st["config"]
    metrics = _compute_metrics_unlocked(st)
    equity = max(1.0, float(metrics["equity"]))
    free_margin = max(0.0, float(metrics["free_margin"]))
    lev = max(1.0, float(cfg.get("leverage", 20.0)))
    h2_pol = H2.get_execution_policy(symbol)
    r_scale = float(h2_pol.get("risk_scale", 1.0))

    sl_dist = abs(entry - sl)
    mode = cfg.get("sizing_mode", "risk_pct")
    if mode == "fixed_notional":
        notional = float(cfg.get("fixed_notional", 1000.0)) * r_scale
        qty = notional / entry if entry > 0 else 0.0
    else:
        target_risk = (equity * float(cfg.get("risk_pct", 1.0)) / 100.0 if mode == "risk_pct"
                       else float(cfg.get("risk_money", 100.0))) * r_scale
        qty = (target_risk / sl_dist) if sl_dist > 0 else 0.0

    # 按可用保证金硬上限裁剪（留 5% 安全缓冲）
    max_notional = free_margin * lev * 0.95
    if entry > 0 and qty * entry > max_notional:
        qty = max_notional / entry
    qty = round(max(0.0, qty), 6)
    est_risk = round(qty * sl_dist, 2)
    return qty, est_risk, h2_pol


def _apply_slippage(price: float, side: str, bps: float, *, is_entry: bool) -> float:
    frac = max(0.0, float(bps)) / 10000.0
    # 买入成交价略高，卖出成交价略低
    worse_up = (side == "buy") if is_entry else (side == "sell")
    return price * (1.0 + frac) if worse_up else price * (1.0 - frac)


def _open_position_unlocked(
    st: dict[str, Any],
    *,
    symbol: str,
    side: str,
    qty: float,
    raw_price: float,
    sl: float,
    tp1: float,
    tp2: float,
    trigger: str,
    comment: str = "",
) -> dict[str, Any]:
    cfg = st["config"]
    fill_px = _apply_slippage(raw_price, side, float(cfg.get("slippage_bps", 1.0)), is_entry=True)
    fee = fill_px * qty * (float(cfg.get("fee_bps", 4.0)) / 10000.0)
    st["balance"] = round(float(st["balance"]) - fee, 6)
    pid = f"P{st['next_id']}"
    st["next_id"] += 1
    pos = {
        "id": pid,
        "symbol": symbol,
        "side": side,
        "qty": round(qty, 6),
        "initial_qty": round(qty, 6),
        "entry": round(fill_px, 6),
        "sl": round(float(sl), 6),
        "tp1": round(float(tp1), 6),
        "tp2": round(float(tp2), 6),
        "half_closed": False,
        "realized_pnl": round(-fee, 4),
        "fees_paid": round(fee, 4),
        "opened_at": int(time.time()),
        "trigger": trigger,
        "comment": comment,
    }
    st["positions"].append(pos)
    return pos


def _close_position_unlocked(
    st: dict[str, Any],
    pos: dict[str, Any],
    raw_exit_price: float,
    *,
    reason: str,
    half_only: bool = False,
) -> dict[str, Any]:
    cfg = st["config"]
    qty_cur = float(pos["qty"])
    close_qty = round(qty_cur / 2.0, 6) if half_only else qty_cur
    if close_qty <= 0:
        close_qty = qty_cur
        half_only = False

    exit_px = _apply_slippage(raw_exit_price, pos["side"], float(cfg.get("slippage_bps", 1.0)), is_entry=False)
    gross = ((exit_px - float(pos["entry"])) if pos["side"] == "buy" else (float(pos["entry"]) - exit_px)) * close_qty
    exit_fee = exit_px * close_qty * (float(cfg.get("fee_bps", 4.0)) / 10000.0)
    net = gross - exit_fee
    st["balance"] = round(float(st["balance"]) + net, 6)
    pos["realized_pnl"] = round(float(pos.get("realized_pnl", 0.0)) + net, 4)
    pos["fees_paid"] = round(float(pos.get("fees_paid", 0.0)) + exit_fee, 4)

    risk_unit = abs(float(pos["entry"]) - float(pos["sl"])) * close_qty
    r_mult = round(net / risk_unit, 2) if risk_unit > 0 else 0.0

    trade = {
        "id": f"T{st['next_id']}",
        "pos_id": pos["id"],
        "symbol": pos["symbol"],
        "side": pos["side"],
        "qty": close_qty,
        "entry": round(float(pos["entry"]), 4),
        "exit": round(exit_px, 4),
        "pnl": round(net, 2),
        "fees": round(exit_fee, 2),
        "r_multiple": r_mult,
        "reason": reason,
        "trigger": pos.get("trigger", "manual"),
        "opened_at": pos.get("opened_at", 0),
        "closed_at": int(time.time()),
    }
    st["next_id"] += 1
    st["trades"].insert(0, trade)
    st["trades"] = st["trades"][:120]

    if half_only and qty_cur - close_qty > 1e-9:
        pos["qty"] = round(qty_cur - close_qty, 6)
        pos["half_closed"] = True
    else:
        st["positions"] = [x for x in st["positions"] if x["id"] != pos["id"]]

    # 更新净值曲线点
    metrics = _compute_metrics_unlocked(st)
    st["equity_curve"].append({"t": int(time.time()), "equity": metrics["equity"]})
    st["equity_curve"] = st["equity_curve"][-150:]
    return trade


def get_state(symbol: str | None = None, current_price: float | None = None) -> dict[str, Any]:
    with _lock:
        st = _load_unlocked()
        if symbol and current_price is not None and current_price > 0:
            _last_prices[symbol] = float(current_price)
        out = _compute_metrics_unlocked(st)
        out["active_symbol"] = symbol or ""
        out["current_price"] = _last_prices.get(symbol or "", current_price)
        return out


def update_config(patch: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        st = _load_unlocked()
        merged = dict(st["config"])
        if isinstance(patch, dict):
            merged.update(patch)
        st["config"] = _clamp_cfg(merged)
        _save_unlocked()
        return _compute_metrics_unlocked(st)


def reset_account(initial_balance: float | None = None) -> dict[str, Any]:
    global _state_cache
    with _lock:
        st = _load_unlocked()
        cfg = dict(st["config"])
        if initial_balance is not None:
            cfg["initial_balance"] = initial_balance
        _state_cache = _fresh_state(cfg)
        _save_unlocked()
        return _compute_metrics_unlocked(_state_cache)


def place_order(
    *,
    symbol: str,
    side: str,
    kind: str,           # market | stop | limit
    entry: float,
    sl: float,
    tp1: float,
    tp2: float | None = None,
    current_price: float | None = None,
    replace_pending: bool = True,
    trigger: str = "manual",
    comment: str = "",
) -> dict[str, Any]:
    """在虚拟盘中下挂单或市价开仓。"""
    side = str(side).lower()
    kind = str(kind).lower()
    if side not in ("buy", "sell"):
        return {"ok": False, "error": "方向必须为 buy 或 sell"}
    if kind not in ("market", "stop", "limit"):
        return {"ok": False, "error": "订单类型必须为 market/stop/limit"}

    with _lock:
        st = _load_unlocked()
        if not st["config"].get("enabled", True):
            return {"ok": False, "error": "虚拟盘开关未启用"}
        if current_price is not None and current_price > 0:
            _last_prices[symbol] = float(current_price)

        px = float(_last_prices.get(symbol) or entry) if kind == "market" else float(entry)
        sl_px = float(sl)
        tp1_px = float(tp1)
        tp2_px = float(tp2 if tp2 is not None else tp1_px)
        if side == "buy" and not (sl_px < px < tp1_px):
            return {"ok": False, "error": f"多单价位不合法：SL({sl_px:.2f}) < 入场({px:.2f}) < TP1({tp1_px:.2f})"}
        if side == "sell" and not (tp1_px < px < sl_px):
            return {"ok": False, "error": f"空单价位不合法：TP1({tp1_px:.2f}) < 入场({px:.2f}) < SL({sl_px:.2f})"}

        qty, est_risk, h2_pol = _calc_qty(st, symbol, px, sl_px)
        if qty <= 0:
            return {"ok": False, "error": "虚拟盘可用保证金不足或止损距离异常，无法计算手数"}

        if kind == "market":
            pos = _open_position_unlocked(
                st, symbol=symbol, side=side, qty=qty, raw_price=px,
                sl=sl_px, tp1=tp1_px, tp2=tp2_px, trigger=trigger, comment=comment,
            )
            _save_unlocked()
            side_cn = "做多" if side == "buy" else "做空"
            scale_txt = f"（Harness² {h2_pol['risk_scale']}x）" if h2_pol.get("active") else ""
            return {
                "ok": True,
                "message": f"虚拟盘市价{side_cn}成交：{symbol} {qty:.4g} @ {pos['entry']:.2f} | 风险约 ${est_risk}{scale_txt}",
                "position": pos,
                "state": _compute_metrics_unlocked(st),
            }

        if replace_pending:
            st["orders"] = [o for o in st["orders"] if o["symbol"] != symbol]

        oid = f"O{st['next_id']}"
        st["next_id"] += 1
        order = {
            "id": oid,
            "symbol": symbol,
            "side": side,
            "kind": kind,
            "qty": qty,
            "entry": round(px, 6),
            "sl": round(sl_px, 6),
            "tp1": round(tp1_px, 6),
            "tp2": round(tp2_px, 6),
            "est_risk": est_risk,
            "created_at": int(time.time()),
            "trigger": trigger,
            "comment": comment,
        }
        st["orders"].append(order)
        _save_unlocked()
        side_cn = "做多" if side == "buy" else "做空"
        kind_cn = "突破挂单" if kind == "stop" else "限价挂单"
        return {
            "ok": True,
            "message": f"虚拟盘已提交{side_cn}{kind_cn}：{symbol} {qty:.4g} @ {px:.2f} | SL {sl_px:.2f} | 风险约 ${est_risk}",
            "order": order,
            "state": _compute_metrics_unlocked(st),
        }


def cancel_orders(symbol: str | None = None, order_id: str | None = None) -> dict[str, Any]:
    with _lock:
        st = _load_unlocked()
        before = len(st["orders"])
        if order_id:
            st["orders"] = [o for o in st["orders"] if o["id"] != order_id]
        elif symbol:
            st["orders"] = [o for o in st["orders"] if o["symbol"] != symbol]
        else:
            st["orders"] = []
        removed = before - len(st["orders"])
        if removed:
            _save_unlocked()
        return {
            "ok": True,
            "message": f"已撤销 {removed} 笔虚拟挂单" if removed else "当前无虚拟挂单",
            "state": _compute_metrics_unlocked(st),
        }


def close_positions(
    *,
    symbol: str | None = None,
    pos_id: str | None = None,
    current_price: float | None = None,
    half_only: bool = False,
    reason: str = "手动平仓",
) -> dict[str, Any]:
    with _lock:
        st = _load_unlocked()
        if symbol and current_price is not None and current_price > 0:
            _last_prices[symbol] = float(current_price)
        targets = [
            p for p in list(st["positions"])
            if (pos_id and p["id"] == pos_id) or (not pos_id and (not symbol or p["symbol"] == symbol))
        ]
        if not targets:
            return {"ok": True, "message": "当前无虚拟持仓", "state": _compute_metrics_unlocked(st)}

        closed_trades = []
        for p in targets:
            px = float(current_price) if (current_price and p["symbol"] == symbol) else float(_last_prices.get(p["symbol"], p["entry"]))
            closed_trades.append(_close_position_unlocked(st, p, px, reason=reason, half_only=half_only))
        _save_unlocked()
        pnl_sum = round(sum(t["pnl"] for t in closed_trades), 2)
        return {
            "ok": True,
            "message": f"虚拟盘已{'平半' if half_only else '平仓'} {len(closed_trades)} 笔，净盈亏 {pnl_sum:+.2f} USD",
            "trades": closed_trades,
            "state": _compute_metrics_unlocked(st),
        }


def modify_positions_sl_tp(symbol: str, *, sl: float, tp1: float, tp2: float) -> dict[str, Any]:
    with _lock:
        st = _load_unlocked()
        updated = 0
        for p in st["positions"]:
            if p["symbol"] != symbol:
                continue
            p["sl"] = round(float(sl), 6)
            p["tp1"] = round(float(tp1), 6)
            p["tp2"] = round(float(tp2), 6)
            updated += 1
        if updated:
            _save_unlocked()
        return {
            "ok": True,
            "message": f"已同步 {updated} 笔虚拟持仓 SL/TP" if updated else "当前无对应虚拟持仓",
            "state": _compute_metrics_unlocked(st),
        }


def on_price_tick(symbol: str, price: float | None, *, high: float | None = None, low: float | None = None) -> None:
    """行情轮询实时撮合虚拟挂单与持仓止损/止盈（无触发时纯内存操作不写盘）。"""
    if not symbol or price is None or price <= 0:
        return
    hi = float(high) if (high is not None and high > 0) else float(price)
    lo = float(low) if (low is not None and low > 0) else float(price)
    if hi < price:
        hi = float(price)
    if lo > price:
        lo = float(price)

    with _lock:
        _last_prices[symbol] = float(price)
        st = _load_unlocked()
        if not st["config"].get("enabled", True):
            return
        dirty = False

        # 1. 撮合挂单
        remaining_orders = []
        for o in st["orders"]:
            if o["symbol"] != symbol:
                remaining_orders.append(o)
                continue
            entry = float(o["entry"])
            hit = (
                (o["side"] == "buy" and o["kind"] == "stop" and hi >= entry)
                or (o["side"] == "buy" and o["kind"] == "limit" and lo <= entry)
                or (o["side"] == "sell" and o["kind"] == "stop" and lo <= entry)
                or (o["side"] == "sell" and o["kind"] == "limit" and hi >= entry)
            )
            if hit:
                _open_position_unlocked(
                    st,
                    symbol=symbol,
                    side=o["side"],
                    qty=float(o["qty"]),
                    raw_price=entry,
                    sl=float(o["sl"]),
                    tp1=float(o["tp1"]),
                    tp2=float(o["tp2"]),
                    trigger=o.get("trigger", "manual"),
                    comment=o.get("comment", ""),
                )
                dirty = True
            else:
                remaining_orders.append(o)
        if dirty:
            st["orders"] = remaining_orders

        # 2. 检查持仓止损 / TP1 半仓 / TP2 全平
        tp1_half = bool(st["config"].get("tp1_half_close", True))
        for p in list(st["positions"]):
            if p["symbol"] != symbol:
                continue
            buy = p["side"] == "buy"
            sl, tp1, tp2 = float(p["sl"]), float(p["tp1"]), float(p["tp2"])
            hit_sl = (lo <= sl) if buy else (hi >= sl)
            if hit_sl:
                _close_position_unlocked(st, p, sl, reason="止损", half_only=False)
                dirty = True
                continue
            if tp1_half and not p.get("half_closed"):
                hit_tp1 = (hi >= tp1) if buy else (lo <= tp1)
                if hit_tp1:
                    if abs(tp2 - tp1) < 1e-9:
                        _close_position_unlocked(st, p, tp1, reason="止盈", half_only=False)
                    else:
                        _close_position_unlocked(st, p, tp1, reason="TP1半仓止盈", half_only=True)
                    dirty = True
                    # 同一根继续看是否直接冲到 TP2
                    if p in st["positions"]:
                        hit_tp2 = (hi >= tp2) if buy else (lo <= tp2)
                        if hit_tp2:
                            _close_position_unlocked(st, p, tp2, reason="TP2止盈", half_only=False)
                    continue
            target_tp = tp2 if (tp1_half and p.get("half_closed")) else (tp2 if not tp1_half else tp2)
            hit_tp2 = (hi >= target_tp) if buy else (lo <= target_tp)
            if hit_tp2:
                _close_position_unlocked(st, p, target_tp, reason="TP2止盈", half_only=False)
                dirty = True

        if dirty:
            _save_unlocked()


def sync_live_transition(
    *,
    symbol: str,
    price: float | None,
    previous_order,
    current_order,
    previous_position,
    current_position,
    previous_done: bool,
    current_done: bool,
    previous_half_closed: bool,
) -> None:
    """AI 自动跟单同步到虚拟盘（仅在 enabled + auto_sync 双开启时触发）。"""
    with _lock:
        st = _load_unlocked()
        if not (st["config"].get("enabled", True) and st["config"].get("auto_sync", False)):
            return

    if current_done and not previous_done:
        if previous_position is not None or current_position is not None:
            close_positions(symbol=symbol, current_price=price, half_only=False, reason="AI结束平仓")
        cancel_orders(symbol=symbol)
        return

    if previous_position is not None and current_position is not None:
        if (current_position.side == previous_position.side
                and current_position.entry == previous_position.entry
                and any(getattr(previous_position, f) != getattr(current_position, f) for f in ("sl", "tp1", "tp2"))):
            modify_positions_sl_tp(symbol, sl=current_position.sl, tp1=current_position.tp1, tp2=current_position.tp2)

    if current_order is not None and current_order != previous_order:
        reverse_exit = current_position is not None and current_order.side != current_position.side
        if not reverse_exit:
            sig = dataclasses.asdict(current_order)
            place_order(
                symbol=symbol,
                side=sig["side"],
                kind=sig["kind"],
                entry=float(sig["entry"]),
                sl=float(sig["sl"]),
                tp1=float(sig["tp1"]),
                tp2=float(sig["tp2"]),
                current_price=price,
                replace_pending=True,
                trigger="auto",
                comment="AI自动挂单",
            )
    elif previous_order is not None and current_order is None and current_position is None and previous_position is None:
        cancel_orders(symbol=symbol)


def collect_feedback(symbol: str | None = None) -> dict[str, Any]:
    """供 Harness² 自主学习采集虚拟盘近期平仓战绩（跨平台可用）。"""
    with _lock:
        st = _load_unlocked()
        sym_up = (symbol or "").strip().upper()
        trades = [
            t for t in st["trades"]
            if not sym_up or sym_up == "GLOBAL" or str(t.get("symbol", "")).upper() == sym_up
        ]
        wins = sum(1 for t in trades if float(t.get("pnl", 0.0)) > 0)
        losses = sum(1 for t in trades if float(t.get("pnl", 0.0)) < 0)
        streak = 0
        for t in trades:
            if float(t.get("pnl", 0.0)) < 0:
                streak += 1
            else:
                break
        return {
            "available": len(trades) > 0,
            "deal_count": len(trades),
            "wins": wins,
            "losses": losses,
            "loss_streak": streak,
            "net_profit": round(sum(float(t.get("pnl", 0.0)) for t in trades), 2),
            "deals": trades[:12],
        }
