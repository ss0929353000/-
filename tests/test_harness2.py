"""Unit tests for sim.harness2 (Propose-Probe-Compose, domain library, prompt & MT5 integration)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sim import config as C, harness2 as H2
from web import mt5_trader


class Harness2Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_root = C.ROOT
        self._orig_ep = C.EPISODES_DIR
        C.ROOT = Path(self._tmp.name)
        C.EPISODES_DIR = C.ROOT / "episodes"
        (C.ROOT / "episodes_live").mkdir(parents=True, exist_ok=True)
        C.EPISODES_DIR.mkdir(parents=True, exist_ok=True)
        H2.set_active_context(symbol="XAUUSDT", source="binance", interval="15m")

    def tearDown(self):
        C.ROOT = self._orig_root
        C.EPISODES_DIR = self._orig_ep
        self._tmp.cleanup()

    def _write_episode(self, name: str, *, r: float, mfe_r: float = 0.0, order_kind: str = "place_limit"):
        doc = {
            "episode_id": name,
            "symbol": "XAUUSDT",
            "plan": {"cycle": "下跌通道"},
            "outcome": "止损" if r < 0 else "止盈",
            "result_R": r,
            "net_R": r,
            "labels": {"mfe_R": mfe_r, "mae_R": -1.0, "tb_label": -1 if r < 0 else 1},
            "steps": [{"decision": {"action": order_kind, "reason": "测试理由"}}],
        }
        (C.ROOT / "episodes_live" / f"{name}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def test_propose_probe_compose_and_library_layout(self):
        # 3 consecutive losses with limit orders + early stop (mfe_R >= 0.8)
        self._write_episode("live_1", r=-1.0, mfe_r=0.9, order_kind="place_limit")
        self._write_episode("live_2", r=-1.0, mfe_r=0.2, order_kind="place_limit")
        self._write_episode("live_3", r=-1.0, mfe_r=0.3, order_kind="place_limit")

        with mock.patch.object(H2, "_collect_mt5_evidence", return_value={
            "available": True, "deal_count": 2, "wins": 0, "losses": 2,
            "loss_streak": 2, "net_profit": -180.0, "fail_count": 2, "deals": [], "recent_logs": [],
        }):
            res = H2.run_evolution_step(symbol="XAUUSDT", source="binance", trigger="test", use_llm=False)

        self.assertTrue(res["ok"], res)
        self.assertTrue(res["adopted"], res)
        vid = res["version_id"]

        # Verify Harness2 Library disk structure
        ddir = C.ROOT / "knowledge" / "harness2" / "XAUUSDT"
        self.assertTrue((ddir / "INDEX.md").is_file())
        self.assertTrue((ddir / "active_harness.json").is_file())
        self.assertTrue((ddir / "harnesses" / vid / "harness.json").is_file())
        self.assertTrue((ddir / "harnesses" / vid / "EXPERIENCE.md").is_file())
        self.assertTrue((ddir / "reflections.jsonl").is_file())

        active = H2.load_active_harness("XAUUSDT")
        self.assertEqual(active["version"], 1)
        self.assertLess(active["execution_policy"]["risk_scale"], 1.0)
        self.assertGreater(active["execution_policy"]["extra_deviation"], 0)
        self.assertEqual(active["execution_policy"]["order_preference"], "stop_first")
        self.assertTrue(len(active["memory"]) >= 1)

        # Prompt injection contains guardrails + Cue/Lesson/Evidence
        inj = H2.render_prompt_injection("XAUUSDT", "下跌通道")
        self.assertIn("Harness²", inj)
        self.assertIn("情境：", inj)

        # MT5 lot sizing scales down according to Harness2 risk_scale
        pol = H2.get_execution_policy("XAUUSDT")
        self.assertTrue(pol["active"])
        base_lots = mt5_trader.compute_lots(
            entry=2650.0, sl=2640.0, account_equity=10000.0,
            tick_size=0.01, tick_value=1.0, vol_min=0.01, vol_max=50.0, vol_step=0.01,
            cfg={"sizing_mode": "risk_pct", "risk_pct": 1.0, "max_lots": 5.0, "tp_mode": "split"},
            risk_scale=1.0,
        )["lots"]
        scaled_lots = mt5_trader.compute_lots(
            entry=2650.0, sl=2640.0, account_equity=10000.0,
            tick_size=0.01, tick_value=1.0, vol_min=0.01, vol_max=50.0, vol_step=0.01,
            cfg={"sizing_mode": "risk_pct", "risk_pct": 1.0, "max_lots": 5.0, "tp_mode": "split"},
            risk_scale=pol["risk_scale"],
        )["lots"]
        self.assertLess(scaled_lots, base_lots)

        # Rollback to baseline works cleanly
        rb = H2.rollback_harness("XAUUSDT", "baseline")
        self.assertTrue(rb["ok"])
        self.assertEqual(H2.load_active_harness("XAUUSDT")["version"], 0)
        # Rollback back to v1 works cleanly
        rb2 = H2.rollback_harness("XAUUSDT", vid)
        self.assertTrue(rb2["ok"])
        self.assertEqual(H2.load_active_harness("XAUUSDT")["version"], 1)

    def test_llm_proposer_integration(self):
        self._write_episode("live_10", r=-1.0, mfe_r=1.1, order_kind="place_limit")
        self._write_episode("live_11", r=-1.0, mfe_r=0.2, order_kind="place_limit")
        fake_llm_json = json.dumps({
            "general": {
                "rationale": "连亏期缩仓并等待突破确认",
                "system_overlay": ["顺势通道中优先突破单"],
                "guardrails": ["连亏 2 笔后单笔风险减半，禁止逆势限价接飞刀"],
                "execution_policy": {"risk_scale": 0.6, "extra_deviation": 15, "order_preference": "stop_first", "tp_mode_hint": "split", "notes": "连亏降风险"},
                "memory": [{"cue": "连亏两笔后下跌通道出现反抽", "lesson": "宁可错过不挂逆势限价单", "evidence": "live_10/live_11 连续止损", "cycle": "下跌通道"}],
            },
            "domain": {
                "rationale": "黄金止损放结构外侧",
                "system_overlay": ["XAUUSDT 止损留足影线外缓冲"],
                "guardrails": [],
                "execution_policy": {"risk_scale": 0.7, "extra_deviation": 10, "order_preference": "stop_first", "tp_mode_hint": "split", "notes": "防毛刺扫损"},
                "memory": [{"cue": "XAUUSDT 先浮盈 1R 后被回撤扫损", "lesson": "初始止损放在波段结构外而非贴近均线", "evidence": "live_10 MFE 1.1R 但最终 -1R", "cycle": "下跌通道"}],
            },
        }, ensure_ascii=False)
        with mock.patch("sim.llm.chat", return_value=(fake_llm_json, {})), \
             mock.patch.object(H2, "_collect_mt5_evidence", return_value={"available": False, "deal_count": 0, "fail_count": 0, "loss_streak": 0, "net_profit": 0.0}):
            res = H2.run_evolution_step(symbol="XAUUSDT", source="binance", trigger="manual", use_llm=True)
        self.assertTrue(res["ok"] and res["adopted"])
        self.assertEqual(res["proposer_mode"], "llm")
        active = H2.load_active_harness("XAUUSDT")
        self.assertEqual(active["execution_policy"]["risk_scale"], 0.6)
        self.assertGreaterEqual(len(active["memory"]), 2)


if __name__ == "__main__":
    unittest.main()
