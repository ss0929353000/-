"""Unit tests for web.paper_trader (virtual account, order matching, TP1/TP2, Harness2 feedback)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sim import config as C, harness2 as H2
from web import paper_trader as PAPER


class PaperTraderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_state = PAPER._STATE_FILE
        self._orig_root = C.ROOT
        PAPER._STATE_FILE = Path(self._tmp.name) / ".paper_account.json"
        PAPER._state_cache = None
        PAPER._last_prices.clear()
        C.ROOT = Path(self._tmp.name)
        PAPER.reset_account(10000.0)

    def tearDown(self):
        PAPER._STATE_FILE = self._orig_state
        PAPER._state_cache = None
        C.ROOT = self._orig_root
        self._tmp.cleanup()

    def test_pending_stop_trigger_tp1_half_and_tp2_full(self):
        PAPER.update_config({"fee_bps": 0.0, "slippage_bps": 0.0, "risk_pct": 1.0, "tp1_half_close": True})
        # 1% of $10,000 = $100 risk. Entry=2650, SL=2640 -> sl_dist=10 -> qty=10
        res = PAPER.place_order(
            symbol="XAUUSDT", side="buy", kind="stop",
            entry=2650.0, sl=2640.0, tp1=2665.0, tp2=2680.0,
            current_price=2648.0,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["state"]["orders"]), 1)
        self.assertEqual(res["order"]["qty"], 10.0)

        # Price below entry -> still pending
        PAPER.on_price_tick("XAUUSDT", 2649.5)
        self.assertEqual(len(PAPER.get_state("XAUUSDT")["positions"]), 0)

        # Price crosses entry -> triggers fill
        PAPER.on_price_tick("XAUUSDT", 2651.0)
        st = PAPER.get_state("XAUUSDT")
        self.assertEqual(len(st["orders"]), 0)
        self.assertEqual(len(st["positions"]), 1)
        self.assertEqual(st["positions"][0]["qty"], 10.0)

        # Price hits TP1 (2665) -> closes half (5 qty * +15 = +$75)
        PAPER.on_price_tick("XAUUSDT", 2665.5)
        st = PAPER.get_state("XAUUSDT")
        self.assertEqual(len(st["positions"]), 1)
        self.assertTrue(st["positions"][0]["half_closed"])
        self.assertEqual(st["positions"][0]["qty"], 5.0)
        self.assertAlmostEqual(st["balance"], 10075.0, places=2)

        # Price hits TP2 (2680) -> closes remaining half (5 qty * +30 = +$150) -> total $10,225
        PAPER.on_price_tick("XAUUSDT", 2681.0)
        st = PAPER.get_state("XAUUSDT")
        self.assertEqual(len(st["positions"]), 0)
        self.assertAlmostEqual(st["balance"], 10225.0, places=2)
        self.assertEqual(st["trade_count"], 2)
        self.assertEqual(st["wins"], 2)

    def test_stop_loss_and_harness2_feedback_loop(self):
        PAPER.update_config({"fee_bps": 0.0, "slippage_bps": 0.0, "risk_pct": 1.0})
        # Two consecutive stopped-out market trades -> feeds Harness2 loss streak
        for _ in range(2):
            r = PAPER.place_order(
                symbol="BTCUSDT", side="buy", kind="market",
                entry=100000.0, sl=99000.0, tp1=101500.0, tp2=103000.0,
                current_price=100000.0,
            )
            self.assertTrue(r["ok"], r)
            PAPER.on_price_tick("BTCUSDT", 98900.0)

        fb = PAPER.collect_feedback("BTCUSDT")
        self.assertTrue(fb["available"])
        self.assertEqual(fb["deal_count"], 2)
        self.assertEqual(fb["loss_streak"], 2)
        self.assertLess(fb["net_profit"], 0)

        # Harness2 learns directly from virtual paper trade losses even with zero episodes/MT5
        ev = H2.run_evolution_step(symbol="BTCUSDT", source="binance", trigger="test", use_llm=False)
        self.assertTrue(ev["ok"] and ev["adopted"], ev)
        active = H2.load_active_harness("BTCUSDT")
        self.assertLess(active["execution_policy"]["risk_scale"], 1.0)

    def test_reset_restores_clean_account(self):
        PAPER.place_order(
            symbol="XAUUSDT", side="buy", kind="market",
            entry=2650.0, sl=2640.0, tp1=2665.0, tp2=2680.0,
            current_price=2650.0,
        )
        st = PAPER.reset_account(25000.0)
        self.assertEqual(st["balance"], 25000.0)
        self.assertEqual(len(st["positions"]), 0)
        self.assertEqual(len(st["orders"]), 0)
        self.assertEqual(st["trade_count"], 0)


if __name__ == "__main__":
    unittest.main()
