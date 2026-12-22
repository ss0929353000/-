"""Unit tests for web.mt5_trader (risk sizing, safety guards, mocked MT5 execution)."""
from __future__ import annotations

import dataclasses
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from web import mt5_feed, mt5_trader


class _FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_CONTEST = 1
    ACCOUNT_TRADE_MODE_REAL = 2
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    ORDER_TIME_GTC = 0
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TYPE_BUY_LIMIT = 2
    ORDER_TYPE_SELL_LIMIT = 3
    ORDER_TYPE_BUY_STOP = 4
    ORDER_TYPE_SELL_STOP = 5
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_PENDING = 5
    TRADE_ACTION_SLTP = 6
    TRADE_ACTION_REMOVE = 8
    TRADE_RETCODE_DONE = 10009
    TRADE_RETCODE_PLACED = 10008

    def __init__(self, *, trade_mode=0, trade_allowed=True):
        self.trade_mode = trade_mode
        self.trade_allowed = trade_allowed
        self.sent: list[dict] = []
        self.orders: list = []
        self.positions: list = []

    def terminal_info(self):
        return types.SimpleNamespace(connected=True, trade_allowed=self.trade_allowed)

    def account_info(self):
        return types.SimpleNamespace(
            login=123456, server="Demo-Server", currency="USD",
            balance=10000.0, equity=10000.0, margin_free=9500.0,
            profit=0.0, leverage=100, trade_mode=self.trade_mode, trade_allowed=True,
        )

    def symbols_get(self):
        return [types.SimpleNamespace(name="XAUUSDm")]

    def symbol_select(self, sym, enable):
        return sym == "XAUUSDm"

    def symbol_info(self, sym):
        return types.SimpleNamespace(
            name=sym, digits=2, point=0.01,
            trade_tick_size=0.01, trade_tick_value=1.0, trade_tick_value_loss=1.0,
            volume_min=0.01, volume_max=50.0, volume_step=0.01, filling_mode=2,
        )

    def symbol_info_tick(self, sym):
        return types.SimpleNamespace(bid=2650.00, ask=2650.20)

    def orders_get(self, symbol=None):
        return tuple(self.orders)

    def positions_get(self, symbol=None):
        return tuple(self.positions)

    def order_send(self, req):
        self.sent.append(dict(req))
        return types.SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=9000 + len(self.sent), comment="ok")

    def last_error(self):
        return (0, "ok")


class MT5TraderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_cfg = mt5_trader._CFG_FILE
        mt5_trader._CFG_FILE = Path(self._tmp.name) / ".mt5_trade_cfg.json"

    def tearDown(self):
        mt5_trader._CFG_FILE = self._orig_cfg
        self._tmp.cleanup()

    def test_symbol_mapping(self):
        self.assertEqual(mt5_trader.map_symbol("XAUUSDT", "binance", {}), "XAUUSD")
        self.assertEqual(mt5_trader.map_symbol("XAUTUSDT", "binance_spot", {}), "XAUUSD")
        self.assertEqual(mt5_trader.map_symbol("OANDA:XAUUSD", "tradingview", {}), "XAUUSD")
        self.assertEqual(mt5_trader.map_symbol("XAUUSDT", "binance", {"symbol_override": "GOLD.pro"}), "GOLD.pro")

    def test_risk_sizing_and_split(self):
        # Equity 10,000, risk 1% = $100. Entry 2650, SL 2640 -> dist 10.0.
        # tick_size 0.01, tick_value 1.0 -> 1 lot = $1000 risk -> 0.10 lot split into 0.05 + 0.05
        res = mt5_trader.compute_lots(
            entry=2650.0, sl=2640.0, account_equity=10000.0,
            tick_size=0.01, tick_value=1.0, vol_min=0.01, vol_max=50.0, vol_step=0.01,
            cfg={"sizing_mode": "risk_pct", "risk_pct": 1.0, "max_lots": 5.0, "tp_mode": "split"},
        )
        self.assertEqual(res["lots"], 0.10)
        self.assertEqual(res["estimated_risk"], 100.0)
        self.assertEqual(len(res["legs"]), 2)
        self.assertEqual(res["legs"][0]["lots"], 0.05)
        self.assertEqual(res["legs"][1]["lots"], 0.05)

    def test_real_account_guard_blocks_unless_allowed(self):
        fake = _FakeMT5(trade_mode=_FakeMT5.ACCOUNT_TRADE_MODE_REAL)
        mt5_trader.save_config({"enabled": True, "allow_real_account": False})
        sig = {"side": "buy", "kind": "limit", "entry": 2648.0, "sl": 2640.0, "tp1": 2660.0, "tp2": 2672.0}
        with mock.patch.object(mt5_feed, "_terminal", return_value=fake), mock.patch("sys.platform", "win32"):
            res = mt5_trader.place_signal_order("XAUUSDT", "binance", sig)
        self.assertFalse(res["ok"])
        self.assertIn("实盘账户", res["message"])
        self.assertEqual(len(fake.sent), 0)

    def test_demo_split_order_and_magic_isolation(self):
        fake = _FakeMT5(trade_mode=_FakeMT5.ACCOUNT_TRADE_MODE_DEMO)
        # Include one user manual order (magic=0) and one tool order (magic=MAGIC)
        fake.orders = [
            types.SimpleNamespace(ticket=111, symbol="XAUUSDm", magic=0),
            types.SimpleNamespace(ticket=222, symbol="XAUUSDm", magic=mt5_trader.MAGIC),
        ]
        mt5_trader.save_config({"enabled": True, "sizing_mode": "risk_money", "risk_money": 100.0, "tp_mode": "split"})
        sig = {"side": "buy", "kind": "limit", "entry": 2648.0, "sl": 2638.0, "tp1": 2660.0, "tp2": 2672.0}
        with mock.patch.object(mt5_feed, "_terminal", return_value=fake), mock.patch("sys.platform", "win32"):
            res = mt5_trader.place_signal_order("XAUUSDT", "binance", sig)
        self.assertTrue(res["ok"], res)
        # First request cancels ONLY ticket 222 (magic=MAGIC), never 111
        removes = [r for r in fake.sent if r["action"] == fake.TRADE_ACTION_REMOVE]
        self.assertEqual([r["order"] for r in removes], [222])
        # Next two requests place TP1 and TP2 legs of 0.05 lots each
        pendings = [r for r in fake.sent if r["action"] == fake.TRADE_ACTION_PENDING]
        self.assertEqual(len(pendings), 2)
        self.assertEqual(pendings[0]["volume"], 0.05)
        self.assertEqual(pendings[0]["tp"], 2660.0)
        self.assertEqual(pendings[1]["volume"], 0.05)
        self.assertEqual(pendings[1]["tp"], 2672.0)

    def test_auto_sync_skipped_when_disabled(self):
        fake = _FakeMT5(trade_mode=_FakeMT5.ACCOUNT_TRADE_MODE_DEMO)
        mt5_trader.save_config({"enabled": True, "auto_sync": False})
        @dataclasses.dataclass
        class _Order:
            side: str = "buy"
            kind: str = "stop"
            entry: float = 2655.0
            sl: float = 2645.0
            tp1: float = 2668.0
            tp2: float = 2680.0
        with mock.patch.object(mt5_feed, "_terminal", return_value=fake), mock.patch("sys.platform", "win32"):
            mt5_trader.sync_live_transition(
                watch_symbol="XAUUSDT", source="binance",
                previous_order=None, current_order=_Order(),
                previous_position=None, current_position=None,
                previous_done=False, current_done=False, previous_half_closed=False,
            )
        self.assertEqual(len(fake.sent), 0)


if __name__ == "__main__":
    unittest.main()
