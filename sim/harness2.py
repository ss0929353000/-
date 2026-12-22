"""Harness² 交易自主学习引擎（基于 google-research/harness2 双层递归框架）。

核心机制：
1. Task-level recursion（任务级递归：Propose → Probe → Compose）
   - 收集真实市场局（episodes_live/*.json，含 K 线结果、R 值、MFE/MAE、AI 决策轨迹）
     与 MT5 真实执行反馈（history_deals / 执行日志：成交盈亏、滑点、拒单、连亏状态）；
   - Propose：同时提出两路对比候选修改——
     * general（跨品种通用交易纪律与执行护栏）
     * domain（针对当前品种与市场周期的专项策略与风控）
   - Probe：用最近真实市场局与 MT5 成交记录对基线与两路候选进行对比验证（行为覆盖度、
     规则合规性、滑点/止损痛点命中率、证据支撑度）；
   - Compose：综合对比证据，将更优且有事实支撑的改动合成新版本 Harness（v1, v2, ...），
     保留完整版本树以支持随时回滚。

2. Harnessing-level recursion（经验库级递归：Domain Experience Library）
   - 参照 harness2/core/library.py 磁盘布局落盘至 `knowledge/harness2/<domain>/`：
     * INDEX.md                                — 领域演进总览
     * active_harness.json                     — 当前生效的可编辑交易 Harness
     * harnesses/<version>/harness.json        — 完整版本快照
     * harnesses/<version>/EXPERIENCE.md       — {cue, lesson, evidence} 反思记录
     * reflections.jsonl                       — Propose/Probe/Compose 对比审计日志
   - 实时闭环注入：
     * 看盘层（sim/prompt.py）：将 system_overlay + guardrails + 匹配的 {cue, lesson, evidence} 注入提示词；
     * 下单层（web/mt5_trader.py）：将 execution_policy（risk_scale / extra_deviation / 偏好）应用到风控仓位与预览提示。
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from sim import config as C, llm as LLM

_lock = threading.RLock()
_evolve_lock = threading.Lock()
_active_context: dict[str, str] = {"symbol": "", "source": "", "interval": ""}

_DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,             # 启用 Harness² 自主学习框架
    "auto_learn": True,          # 每局结束自动触发后台 Propose-Probe-Compose 学习
    "apply_to_prompt": True,     # 将当前演进 Harness 注入 AI 看盘决策提示词
    "apply_to_mt5": True,        # 将 Harness 风险系数/滑点缓冲应用到 MT5 下单
    "min_episodes_per_step": 1,  # 至少积累多少局新数据后自动演进
}

_DEFAULT_HARNESS: dict[str, Any] = {
    "version": 0,
    "version_id": "v000_baseline",
    "domain": "global",
    "updated_at": 0,
    "system_overlay": [],        # list[str] 策略与盘面观察补充规则（最多 6 条）
    "guardrails": [],            # list[str] 硬性风控/行为护栏（最多 6 条）
    "execution_policy": {
        "risk_scale": 1.0,       # 0.25 ~ 1.50：动态调整 MT5 单笔风险系数
        "extra_deviation": 0,    # 0 ~ 100：额外滑点容忍点数
        "order_preference": "auto",  # auto | stop_first | limit_in_range
        "tp_mode_hint": "split",     # split | tp1 | tp2
        "notes": "",
    },
    "memory": [],                # list[{cue, lesson, evidence, cycle, added_at}]（最多 12 条）
}


def harness_root() -> Path:
    return C.ROOT / "knowledge" / "harness2"


def config_path() -> Path:
    return harness_root() / "_config.json"


def set_active_context(*, symbol: str = "", source: str = "", interval: str = "") -> None:
    with _lock:
        if symbol:
            _active_context["symbol"] = symbol
        if source:
            _active_context["source"] = source
        if interval:
            _active_context["interval"] = interval


def get_active_context() -> dict[str, str]:
    with _lock:
        return dict(_active_context)


def domain_key(symbol: str | None) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", (symbol or "").strip().upper()).strip("_")
    return s or "GLOBAL"


def _domain_dir(symbol: str | None) -> Path:
    return harness_root() / domain_key(symbol)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def load_config() -> dict[str, Any]:
    with _lock:
        cfg = dict(_DEFAULT_CONFIG)
        try:
            raw = json.loads(config_path().read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("enabled", "auto_learn", "apply_to_prompt", "apply_to_mt5"):
                    if k in raw:
                        cfg[k] = bool(raw[k])
                if "min_episodes_per_step" in raw:
                    cfg["min_episodes_per_step"] = max(1, min(20, int(raw["min_episodes_per_step"])))
        except (OSError, ValueError, TypeError):
            pass
        return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        cfg = load_config()
        if isinstance(patch, dict):
            for k in ("enabled", "auto_learn", "apply_to_prompt", "apply_to_mt5"):
                if k in patch:
                    cfg[k] = bool(patch[k])
            if "min_episodes_per_step" in patch:
                try:
                    cfg["min_episodes_per_step"] = max(1, min(20, int(patch["min_episodes_per_step"])))
                except (TypeError, ValueError):
                    pass
        _atomic_write_json(config_path(), cfg)
        return cfg


def _sanitize_list(items: Any, limit: int, max_len: int = 180) -> list[str]:
    out: list[str] = []
    if not isinstance(items, list):
        return out
    seen: set[str] = set()
    for x in items:
        if not isinstance(x, str):
            continue
        t = re.sub(r"\s+", " ", x).strip()[:max_len]
        if t and t not in seen:
            seen.add(t)
            out.append(t)
        if len(out) >= limit:
            break
    return out


def _sanitize_memory(items: Any, limit: int = 12) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(items, list):
        return out
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        cue = re.sub(r"\s+", " ", str(item.get("cue") or "")).strip()[:120]
        lesson = re.sub(r"\s+", " ", str(item.get("lesson") or "")).strip()[:180]
        evidence = re.sub(r"\s+", " ", str(item.get("evidence") or "")).strip()[:160]
        if not (cue and lesson and evidence):
            continue
        sig = f"{cue}|{lesson}"
        if sig in seen:
            continue
        seen.add(sig)
        cycle = str(item.get("cycle") or "").strip()
        if cycle and cycle not in C.CYCLES:
            cycle = ""
        out.append({
            "cue": cue,
            "lesson": lesson,
            "evidence": evidence,
            "cycle": cycle,
            "added_at": int(item.get("added_at") or time.time()),
        })
        if len(out) >= limit:
            break
    return out


def _sanitize_policy(raw: Any) -> dict[str, Any]:
    pol = dict(_DEFAULT_HARNESS["execution_policy"])
    if not isinstance(raw, dict):
        return pol
    try:
        pol["risk_scale"] = round(max(0.25, min(1.5, float(raw.get("risk_scale", pol["risk_scale"])))), 2)
    except (TypeError, ValueError):
        pass
    try:
        pol["extra_deviation"] = max(0, min(100, int(raw.get("extra_deviation", pol["extra_deviation"]))))
    except (TypeError, ValueError):
        pass
    pref = str(raw.get("order_preference") or pol["order_preference"]).strip()
    if pref in ("auto", "stop_first", "limit_in_range"):
        pol["order_preference"] = pref
    tp_h = str(raw.get("tp_mode_hint") or pol["tp_mode_hint"]).strip()
    if tp_h in ("split", "tp1", "tp2"):
        pol["tp_mode_hint"] = tp_h
    notes = re.sub(r"\s+", " ", str(raw.get("notes") or "")).strip()[:180]
    pol["notes"] = notes
    return pol


def _sanitize_harness(raw: dict[str, Any] | None, domain: str) -> dict[str, Any]:
    h = copy.deepcopy(_DEFAULT_HARNESS)
    h["domain"] = domain
    if not isinstance(raw, dict):
        return h
    h["version"] = max(0, int(raw.get("version") or 0))
    h["version_id"] = str(raw.get("version_id") or f"v{h['version']:03d}")
    h["updated_at"] = int(raw.get("updated_at") or 0)
    h["system_overlay"] = _sanitize_list(raw.get("system_overlay"), limit=6)
    h["guardrails"] = _sanitize_list(raw.get("guardrails"), limit=6)
    h["execution_policy"] = _sanitize_policy(raw.get("execution_policy"))
    h["memory"] = _sanitize_memory(raw.get("memory"), limit=12)
    return h


def load_active_harness(symbol: str | None = None) -> dict[str, Any]:
    sym = symbol or get_active_context().get("symbol") or "GLOBAL"
    dom = domain_key(sym)
    p = _domain_dir(dom) / "active_harness.json"
    with _lock:
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        return _sanitize_harness(raw, dom)


def _list_versions(dom: str) -> list[dict[str, Any]]:
    hdir = _domain_dir(dom) / "harnesses"
    if not hdir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for sub in sorted(hdir.iterdir(), reverse=True):
        hp = sub / "harness.json"
        if not hp.is_file():
            continue
        try:
            h = json.loads(hp.read_text(encoding="utf-8"))
            exp_p = sub / "EXPERIENCE.md"
            out.append({
                "version": int(h.get("version") or 0),
                "version_id": str(h.get("version_id") or sub.name),
                "updated_at": int(h.get("updated_at") or 0),
                "guardrails_count": len(h.get("guardrails") or []),
                "memory_count": len(h.get("memory") or []),
                "risk_scale": (h.get("execution_policy") or {}).get("risk_scale", 1.0),
                "experience_preview": exp_p.read_text(encoding="utf-8")[:260] if exp_p.is_file() else "",
            })
        except (OSError, ValueError):
            continue
    return out[:20]


def _recent_reflections(dom: str, limit: int = 12) -> list[dict[str, Any]]:
    rp = _domain_dir(dom) / "reflections.jsonl"
    if not rp.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in rp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return []
    return list(reversed(rows[-limit:]))


def _rebuild_index(dom: str, active: dict[str, Any]) -> None:
    ddir = _domain_dir(dom)
    versions = _list_versions(dom)
    lines = [
        f"# Harness² Domain Experience Library — {dom}",
        "",
        f"- Active Version: `{active['version_id']}` (v{active['version']})",
        f"- Risk Scale: `{active['execution_policy']['risk_scale']}x` | Order Preference: `{active['execution_policy']['order_preference']}`",
        "",
        "## Active Guardrails",
    ]
    for g in active["guardrails"]:
        lines.append(f"- {g}")
    if not active["guardrails"]:
        lines.append("- (none)")
    lines.append("\n## Evidence-Supported Lessons (cue → lesson)")
    for m in active["memory"]:
        cyc = f"[{m['cycle']}] " if m.get("cycle") else ""
        lines.append(f"- {cyc}**Cue**: {m['cue']} → **Lesson**: {m['lesson']} *(Evidence: {m['evidence']})*")
    if not active["memory"]:
        lines.append("- (none)")
    lines.append("\n## Version History")
    for v in versions:
        lines.append(f"- `{v['version_id']}` (v{v['version']}, risk_scale={v['risk_scale']}x, lessons={v['memory_count']})")
    _atomic_write_text(ddir / "INDEX.md", "\n".join(lines) + "\n")


def _commit_harness(dom: str, harness: dict[str, Any], experience: dict[str, str], reflection: dict[str, Any]) -> dict[str, Any]:
    ddir = _domain_dir(dom)
    ver = int(harness["version"])
    vid = harness["version_id"]
    entry = ddir / "harnesses" / vid
    entry.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(entry / "harness.json", harness)
    exp_md = (
        f"# Experience — {vid}\n\n"
        f"- **Domain**: {dom}\n"
        f"- **Cue**: {experience.get('cue', '')}\n"
        f"- **Lesson**: {experience.get('lesson', '')}\n"
        f"- **Evidence**: {experience.get('evidence', '')}\n"
    )
    _atomic_write_text(entry / "EXPERIENCE.md", exp_md)
    _atomic_write_json(ddir / "active_harness.json", harness)

    rp = ddir / "reflections.jsonl"
    rp.parent.mkdir(parents=True, exist_ok=True)
    with rp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(reflection, ensure_ascii=False) + "\n")
    _rebuild_index(dom, harness)
    return harness


# ---------------- 证据采集（市场局 + MT5 真实执行） ----------------

def collect_market_evidence(symbol: str | None, limit: int = 12) -> dict[str, Any]:
    """从 episodes_live 与 episodes 采集近期真实市场局表现（R值、MFE/MAE、周期、下单类型与结局）。"""
    dom = domain_key(symbol)
    folders = [C.ROOT / "episodes_live", C.EPISODES_DIR]
    files: list[Path] = []
    for folder in folders:
        if folder.is_dir():
            files.extend(p for p in folder.glob("*.json") if not p.name.startswith("."))
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    episodes: list[dict[str, Any]] = []
    for p in files:
        if len(episodes) >= limit:
            break
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        ep_sym = domain_key(d.get("symbol") or (d.get("meta") or {}).get("symbol") or "")
        if dom != "GLOBAL" and ep_sym not in (dom, "GLOBAL"):
            continue
        steps = d.get("steps") or []
        order_kinds: list[str] = []
        actions: list[str] = []
        last_reason = ""
        for s in steps:
            dec = s.get("decision") or {}
            act = dec.get("action")
            if act:
                actions.append(act)
                if act in ("place_stop", "place_limit"):
                    order_kinds.append(act)
            if dec.get("reason"):
                last_reason = str(dec["reason"])[:160]
        labels = d.get("labels") or {}
        episodes.append({
            "episode_id": d.get("episode_id") or p.stem,
            "symbol": ep_sym,
            "cycle": (d.get("plan") or {}).get("cycle") or "",
            "outcome": d.get("outcome") or "",
            "R": d.get("net_R") if d.get("net_R") is not None else d.get("result_R"),
            "mfe_R": labels.get("mfe_R"),
            "mae_R": labels.get("mae_R"),
            "tb_label": labels.get("tb_label"),
            "order_kinds": order_kinds[-3:],
            "action_count": len(actions),
            "last_reason": last_reason,
        })

    r_vals = [float(e["R"]) for e in episodes if isinstance(e.get("R"), (int, float))]
    wins = sum(1 for r in r_vals if r > 0)
    losses = sum(1 for r in r_vals if r < 0)
    loss_streak = 0
    for r in r_vals:
        if r < 0:
            loss_streak += 1
        else:
            break
    early_stop_count = sum(
        1 for e in episodes
        if isinstance(e.get("R"), (int, float)) and e["R"] < 0
        and isinstance(e.get("mfe_R"), (int, float)) and e["mfe_R"] >= 0.8
    )
    limit_losses = sum(
        1 for e in episodes
        if isinstance(e.get("R"), (int, float)) and e["R"] < 0 and "place_limit" in e.get("order_kinds", [])
    )
    stop_losses = sum(
        1 for e in episodes
        if isinstance(e.get("R"), (int, float)) and e["R"] < 0 and "place_stop" in e.get("order_kinds", [])
    )
    return {
        "domain": dom,
        "episode_count": len(episodes),
        "scored_count": len(r_vals),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(r_vals), 3) if r_vals else None,
        "total_R": round(sum(r_vals), 2) if r_vals else 0.0,
        "loss_streak": loss_streak,
        "early_stop_count": early_stop_count,
        "limit_losses": limit_losses,
        "stop_losses": stop_losses,
        "episodes": episodes[:8],
    }


def _collect_mt5_evidence(symbol: str | None, source: str) -> dict[str, Any]:
    mt5_ev: dict[str, Any] = {"available": False, "deal_count": 0, "wins": 0, "losses": 0,
                              "loss_streak": 0, "net_profit": 0.0, "fail_count": 0, "deals": [], "recent_logs": []}
    try:
        from web import mt5_trader as MT5_TRADER
        mt5_ev = MT5_TRADER.collect_execution_feedback(symbol or "", source or "binance")
    except Exception:
        pass
    try:
        from web import paper_trader as PAPER
        paper_ev = PAPER.collect_feedback(symbol or "")
        if paper_ev.get("deal_count", 0) > 0:
            mt5_ev["paper_deal_count"] = paper_ev["deal_count"]
            mt5_ev["paper_net_profit"] = paper_ev["net_profit"]
            # 当 MT5 未连接或无成交时，自动合并虚拟盘成交作为真实执行反馈闭环
            mt5_ev["available"] = True
            mt5_ev["deal_count"] = int(mt5_ev.get("deal_count", 0)) + int(paper_ev["deal_count"])
            mt5_ev["wins"] = int(mt5_ev.get("wins", 0)) + int(paper_ev["wins"])
            mt5_ev["losses"] = int(mt5_ev.get("losses", 0)) + int(paper_ev["losses"])
            mt5_ev["loss_streak"] = max(int(mt5_ev.get("loss_streak", 0)), int(paper_ev["loss_streak"]))
            mt5_ev["net_profit"] = round(float(mt5_ev.get("net_profit", 0.0)) + float(paper_ev["net_profit"]), 2)
            mt5_ev["deals"] = (list(mt5_ev.get("deals") or []) + list(paper_ev.get("deals") or []))[:12]
    except Exception:
        pass
    return mt5_ev


# ---------------- Task-Level Recursion: Propose → Probe → Compose ----------------

def _deterministic_candidates(baseline: dict[str, Any], market_ev: dict[str, Any], mt5_ev: dict[str, Any]) -> list[dict[str, Any]]:
    """无模型响应或作为保底对比时的确定性候选生成（严格基于量化统计证据）。"""
    dom = baseline["domain"]
    loss_streak = int(market_ev.get("loss_streak") or 0)
    mt5_loss_streak = int(mt5_ev.get("loss_streak") or 0)
    effective_streak = max(loss_streak, mt5_loss_streak)
    fail_count = int(mt5_ev.get("fail_count") or 0)
    limit_losses = int(market_ev.get("limit_losses") or 0)
    early_stops = int(market_ev.get("early_stop_count") or 0)

    # Candidate A: general (通用风控纪律)
    cand_g = copy.deepcopy(baseline)
    g_rules = list(cand_g["guardrails"])
    g_pol = dict(cand_g["execution_policy"])
    g_mem = list(cand_g["memory"])
    g_rationale = "保持基线风控参数"

    if effective_streak >= 2:
        g_pol["risk_scale"] = round(max(0.5, min(g_pol["risk_scale"], 0.7 if effective_streak == 2 else 0.5)), 2)
        g_pol["notes"] = f"连续亏损 {effective_streak} 笔，自动下调风险系数至 {g_pol['risk_scale']}x"
        g_rules.append("连续亏损阶段严格过滤弱信号，无大周期顺势共振与饱满信号棒时优先 hold。")
        g_mem.insert(0, {
            "cue": f"连续出现 {effective_streak} 笔亏损后再次出现边际交易机会",
            "lesson": f"降低单笔风险系数至 {g_pol['risk_scale']}x，只做大周期顺势且结构清晰的高胜率突破单。",
            "evidence": f"近期统计连亏 {effective_streak} 笔，累计 {market_ev.get('total_R', 0):+.2f}R / MT5净盈亏 {mt5_ev.get('net_profit', 0):+.2f}",
            "cycle": "",
            "added_at": int(time.time()),
        })
        g_rationale = f"检测到连亏 {effective_streak} 笔，提出降仓位风险系数与收紧入场过滤的通用护栏。"
    elif (market_ev.get("win_rate") or 0) >= 0.6 and market_ev.get("scored_count", 0) >= 4 and g_pol["risk_scale"] < 1.0:
        g_pol["risk_scale"] = round(min(1.0, g_pol["risk_scale"] + 0.2), 2)
        g_pol["notes"] = f"近 {market_ev['scored_count']} 局胜率 {market_ev['win_rate']:.0%}，逐步恢复风险系数至 {g_pol['risk_scale']}x"
        g_rationale = "近期胜率恢复，逐步回升风险系数至标准 1.0x。"

    if fail_count >= 2:
        g_pol["extra_deviation"] = min(60, max(g_pol["extra_deviation"], 20))
        g_rules.append("高波动或经纪商重报价频发时段，避免贴着现价挂极近止损单。")

    cand_g["guardrails"] = _sanitize_list(g_rules, 6)
    cand_g["execution_policy"] = _sanitize_policy(g_pol)
    cand_g["memory"] = _sanitize_memory(g_mem, 12)

    # Candidate B: domain (当前品种/周期专项改进)
    cand_d = copy.deepcopy(baseline)
    d_over = list(cand_d["system_overlay"])
    d_pol = dict(cand_d["execution_policy"])
    d_mem = list(cand_d["memory"])
    d_rationale = f"{dom} 专项观察微调"

    if limit_losses >= 2:
        d_pol["order_preference"] = "stop_first"
        d_over.append(f"{dom} 近期限价单逆势接飞刀亏损偏多，除极清晰震荡边界外优先使用顺势突破单（place_stop）。")
        d_mem.insert(0, {
            "cue": f"{dom} 在通道或疑似震荡中准备挂限价单接回调",
            "lesson": "优先改用突破单等待顺势信号棒确认，避免被单边扫损。",
            "evidence": f"近期 {dom} 统计中限价单亏损 {limit_losses} 笔",
            "cycle": "",
            "added_at": int(time.time()),
        })
        d_rationale = f"{dom} 限价单亏损 {limit_losses} 笔，专项强化突破单优先策略。"
    elif early_stops >= 1:
        d_over.append(f"{dom} 近期出现先浮盈后被扫损的局，止损需留足结构外缓冲，避免贴均线或前一根影线过紧放置。")
        d_mem.insert(0, {
            "cue": f"{dom} 波动放大、K 线影线较长时设定初始止损",
            "lesson": "将止损放到更完整波段结构外侧而非贴近入场价，防止正常回撤扫损。",
            "evidence": f"近期 {early_stops} 局最大浮盈 ≥0.8R 却最终止损出局",
            "cycle": "",
            "added_at": int(time.time()),
        })
        d_rationale = f"{dom} 存在 {early_stops} 局先盈后亏，提出结构外止损缓冲规则。"

    cand_d["system_overlay"] = _sanitize_list(d_over, 6)
    cand_d["execution_policy"] = _sanitize_policy(d_pol)
    cand_d["memory"] = _sanitize_memory(d_mem, 12)

    return [
        {"kind": "general", "rationale": g_rationale, "harness": cand_g},
        {"kind": "domain", "rationale": d_rationale, "harness": cand_d},
    ]


def _llm_propose_candidates(baseline: dict[str, Any], market_ev: dict[str, Any], mt5_ev: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Harness² Propose 阶段：调用大模型并行提出 general 与 domain 两路对比候选 Harness。"""
    sys_prompt = (
        "你是 Harness²（Recursive Agent Harnessing）交易系统演进优化器。\n"
        "模型权重固定，你只优化围绕模型的外壳（Harness）：system_overlay（盘面策略规则）、"
        "guardrails（硬性风控护栏）、execution_policy（MT5 执行风控参数）、memory（必须含 cue/lesson/evidence 三元组）。\n"
        "严格要求：\n"
        "1. 只能基于提供的真实市场局统计与 MT5 成交反馈提出改动，禁止编造不存在的数据或数字；\n"
        "2. 提出两路对比候选：general（通用风控与交易纪律）和 domain（当前品种专项适配）；\n"
        "3. execution_policy.risk_scale 必须在 0.25~1.5 之间，extra_deviation 在 0~100 之间；\n"
        "4. 只输出一个 JSON，格式如下：\n"
        "{\n"
        '  "general": {"rationale":"...", "system_overlay":[...], "guardrails":[...], "execution_policy":{"risk_scale":1.0,"extra_deviation":0,"order_preference":"auto","tp_mode_hint":"split","notes":"..."}, "memory":[{"cue":"...","lesson":"...","evidence":"...","cycle":""}]},\n'
        '  "domain":  {"rationale":"...", "system_overlay":[...], "guardrails":[...], "execution_policy":{...}, "memory":[{"cue":"...","lesson":"...","evidence":"...","cycle":""}]}\n'
        "}"
    )
    user_payload = {
        "domain": baseline["domain"],
        "current_harness": baseline,
        "recent_market_evidence": market_ev,
        "recent_mt5_execution_evidence": {
            "available": mt5_ev.get("available"),
            "deal_count": mt5_ev.get("deal_count", 0),
            "net_profit": mt5_ev.get("net_profit", 0.0),
            "wins": mt5_ev.get("wins", 0),
            "losses": mt5_ev.get("losses", 0),
            "loss_streak": mt5_ev.get("loss_streak", 0),
            "fail_count": mt5_ev.get("fail_count", 0),
            "deals_sample": (mt5_ev.get("deals") or [])[:6],
            "recent_errors": [x.get("message") for x in (mt5_ev.get("recent_logs") or []) if not x.get("ok")][:5],
        },
    }
    try:
        txt, _ = LLM.chat(sys_prompt, json.dumps(user_payload, ensure_ascii=False), temperature=0.3, max_tokens=1600)
        parsed = LLM.extract_json(txt)
    except Exception:
        return None

    out: list[dict[str, Any]] = []
    for kind in ("general", "domain"):
        part = parsed.get(kind)
        if not isinstance(part, dict):
            continue
        merged = copy.deepcopy(baseline)
        if isinstance(part.get("system_overlay"), list):
            merged["system_overlay"] = _sanitize_list(part["system_overlay"], 6)
        if isinstance(part.get("guardrails"), list):
            merged["guardrails"] = _sanitize_list(part["guardrails"], 6)
        if isinstance(part.get("execution_policy"), dict):
            merged["execution_policy"] = _sanitize_policy(part["execution_policy"])
        if isinstance(part.get("memory"), list):
            merged["memory"] = _sanitize_memory(part["memory"] + baseline.get("memory", []), 12)
        out.append({
            "kind": kind,
            "rationale": str(part.get("rationale") or f"LLM {kind} proposal")[:240],
            "harness": merged,
        })
    return out if out else None


def _probe_candidate(cand: dict[str, Any], baseline: dict[str, Any], market_ev: dict[str, Any], mt5_ev: dict[str, Any]) -> dict[str, Any]:
    """Harness² Probe 阶段：基于真实市场与下单痛点对候选 Harness 进行可验证对比打分。"""
    h = cand["harness"]
    score = 50.0
    checks: list[str] = []

    loss_streak = max(int(market_ev.get("loss_streak") or 0), int(mt5_ev.get("loss_streak") or 0))
    risk_scale = float(h["execution_policy"]["risk_scale"])
    base_scale = float(baseline["execution_policy"]["risk_scale"])

    # 1. 连亏期风控保护（不可在连亏时加杠杆）
    if loss_streak >= 2:
        if risk_scale < base_scale or risk_scale <= 0.75:
            score += 18.0
            checks.append(f"连亏 {loss_streak} 笔期正确收紧风险系数 ({risk_scale}x)")
        elif risk_scale > base_scale:
            score -= 25.0
            checks.append(f"风险警告：连亏期不应放大风险系数 ({risk_scale}x)")
    else:
        if 0.5 <= risk_scale <= 1.25:
            score += 6.0

    # 2. 限价单逆势亏损痛点覆盖
    if int(market_ev.get("limit_losses") or 0) >= 2:
        blob = " ".join(h["system_overlay"] + h["guardrails"])
        if h["execution_policy"]["order_preference"] == "stop_first" or "突破" in blob or "限价" in blob:
            score += 14.0
            checks.append("命中近期限价单亏损痛点，强化突破单筛选")

    # 3. 先盈后损 / 止损过紧痛点覆盖
    if int(market_ev.get("early_stop_count") or 0) >= 1:
        blob = " ".join(h["system_overlay"] + h["guardrails"])
        if "止损" in blob or "缓冲" in blob or "结构" in blob:
            score += 12.0
            checks.append("命中先盈后损痛点，补充止损结构缓冲规则")

    # 4. MT5 拒单/滑点痛点覆盖
    if int(mt5_ev.get("fail_count") or 0) >= 2:
        if int(h["execution_policy"]["extra_deviation"]) > int(baseline["execution_policy"]["extra_deviation"]):
            score += 10.0
            checks.append("针对 MT5 拒单/滑点自动增加滑点缓冲")

    # 5. 证据质量：新增的 memory 条目必须具备具体 cue/lesson/evidence
    base_mem_count = len(baseline.get("memory") or [])
    new_mem_count = max(0, len(h.get("memory") or []) - base_mem_count)
    if new_mem_count > 0:
        score += min(15.0, new_mem_count * 7.5)
        checks.append(f"新增 {new_mem_count} 条带证据反思记忆")

    # 6. 是否有实质变化（避免空迭代）
    changed = (
        h["system_overlay"] != baseline["system_overlay"]
        or h["guardrails"] != baseline["guardrails"]
        or h["execution_policy"] != baseline["execution_policy"]
        or h["memory"] != baseline["memory"]
    )
    if not changed:
        score -= 10.0
        checks.append("与基线无实质差异")

    return {
        "kind": cand["kind"],
        "score": round(score, 1),
        "changed": changed,
        "checks": checks,
        "rationale": cand["rationale"],
    }


def _compose_harness(baseline: dict[str, Any], candidates: list[dict[str, Any]], probes: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """Harness² Compose 阶段：综合对比探针得分，合成新版本 Harness。"""
    ranked = sorted(zip(candidates, probes), key=lambda x: x[1]["score"], reverse=True)
    best_cand, best_probe = ranked[0]
    composed = copy.deepcopy(baseline)

    # 采纳得分最高且优于基线(>=55 且有变化)的候选；若两路都有正贡献，合并两路非冲突规则与记忆
    adopted_kinds: list[str] = []
    for cand, pr in ranked:
        if not pr["changed"] or pr["score"] < 55.0:
            continue
        adopted_kinds.append(cand["kind"])
        ch = cand["harness"]
        composed["system_overlay"] = _sanitize_list(ch["system_overlay"] + composed["system_overlay"], 6)
        composed["guardrails"] = _sanitize_list(ch["guardrails"] + composed["guardrails"], 6)
        composed["memory"] = _sanitize_memory(ch["memory"] + composed["memory"], 12)
        if cand is best_cand:
            composed["execution_policy"] = _sanitize_policy(ch["execution_policy"])
        else:
            # 另一路如果给出了更保守的风险系数或更大的滑点缓冲，取安全并集
            composed["execution_policy"]["risk_scale"] = min(
                composed["execution_policy"]["risk_scale"],
                ch["execution_policy"]["risk_scale"],
            )
            composed["execution_policy"]["extra_deviation"] = max(
                composed["execution_policy"]["extra_deviation"],
                ch["execution_policy"]["extra_deviation"],
            )
            if composed["execution_policy"]["order_preference"] == "auto" and ch["execution_policy"]["order_preference"] != "auto":
                composed["execution_policy"]["order_preference"] = ch["execution_policy"]["order_preference"]

    if not adopted_kinds:
        return baseline, {}, {"adopted": False, "reason": "对比探针未发现优于当前基线的有效改动，保持原版本。", "probes": probes}

    now = int(time.time())
    next_ver = int(baseline["version"]) + 1
    composed["version"] = next_ver
    composed["version_id"] = f"v{next_ver:03d}_{time.strftime('%m%d_%H%M%S', time.localtime(now))}"
    composed["updated_at"] = now

    top_mem = composed["memory"][0] if composed["memory"] else {}
    experience = {
        "cue": top_mem.get("cue") or f"{baseline['domain']} 盘面与执行反思",
        "lesson": top_mem.get("lesson") or best_probe["rationale"],
        "evidence": top_mem.get("evidence") or "；".join(best_probe["checks"]) or "对比验证通过",
    }
    reflection = {
        "time": now,
        "domain": baseline["domain"],
        "from_version": baseline["version_id"],
        "to_version": composed["version_id"],
        "adopted": True,
        "adopted_kinds": adopted_kinds,
        "probes": probes,
        "experience": experience,
    }
    return composed, experience, reflection


def run_evolution_step(
    *,
    symbol: str | None = None,
    source: str = "binance",
    trigger: str = "manual",
    use_llm: bool = True,
) -> dict[str, Any]:
    """执行一轮完整的 Harness² 自主学习（Propose → Probe → Compose → Library Update）。"""
    if not _evolve_lock.acquire(blocking=False):
        return {"ok": False, "error": "已有一轮 Harness² 自主学习正在运行中，请稍候。"}
    try:
        ctx = get_active_context()
        sym = symbol or ctx.get("symbol") or "GLOBAL"
        src = source or ctx.get("source") or "binance"
        dom = domain_key(sym)
        baseline = load_active_harness(dom)
        market_ev = collect_market_evidence(dom, limit=12)
        mt5_ev = _collect_mt5_evidence(sym, src)

        if market_ev["episode_count"] == 0 and int(mt5_ev.get("deal_count") or 0) == 0 and int(mt5_ev.get("fail_count") or 0) == 0:
            return {
                "ok": False,
                "error": f"当前 {dom} 还没有已结束的市场局或 MT5 成交记录，积累至少 1 笔市场/下单反馈后即可开始演进。",
                "market_evidence": market_ev,
                "mt5_evidence": mt5_ev,
            }

        proposer_mode = "deterministic"
        candidates: list[dict[str, Any]] | None = None
        if use_llm:
            candidates = _llm_propose_candidates(baseline, market_ev, mt5_ev)
            if candidates:
                proposer_mode = "llm"
        if not candidates:
            candidates = _deterministic_candidates(baseline, market_ev, mt5_ev)

        probes = [_probe_candidate(c, baseline, market_ev, mt5_ev) for c in candidates]
        composed, experience, reflection = _compose_harness(baseline, candidates, probes)
        reflection["trigger"] = trigger
        reflection["proposer_mode"] = proposer_mode

        if reflection.get("adopted"):
            _commit_harness(dom, composed, experience, reflection)
            return {
                "ok": True,
                "adopted": True,
                "proposer_mode": proposer_mode,
                "version_id": composed["version_id"],
                "message": f"Harness² 演进完成：已升级至 {composed['version_id']}（采纳 {', '.join(reflection['adopted_kinds'])}）",
                "reflection": reflection,
                "state": get_state(sym, src),
            }
        # 未采纳也记录反思轨迹，不升级版本
        rp = _domain_dir(dom) / "reflections.jsonl"
        rp.parent.mkdir(parents=True, exist_ok=True)
        with rp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**reflection, "time": int(time.time()), "domain": dom}, ensure_ascii=False) + "\n")
        return {
            "ok": True,
            "adopted": False,
            "proposer_mode": proposer_mode,
            "version_id": baseline["version_id"],
            "message": reflection.get("reason") or "本轮对比探针认为当前基线更优，保持版本不变。",
            "reflection": reflection,
            "state": get_state(sym, src),
        }
    finally:
        _evolve_lock.release()


def rollback_harness(symbol: str | None, version_id: str | None = None) -> dict[str, Any]:
    """回滚到指定历史版本；version_id 为空或 'baseline' 时重置为 v000 初始基线。"""
    dom = domain_key(symbol or get_active_context().get("symbol"))
    ddir = _domain_dir(dom)
    with _lock:
        if not version_id or version_id in ("baseline", "v000_baseline"):
            base = _sanitize_harness(None, dom)
            _atomic_write_json(ddir / "active_harness.json", base)
            _rebuild_index(dom, base)
            return {"ok": True, "message": f"已重置 {dom} Harness 为初始基线 v000", "harness": base}
        hp = ddir / "harnesses" / version_id / "harness.json"
        if not hp.is_file():
            return {"ok": False, "error": f"找不到版本 {version_id}"}
        h = _sanitize_harness(json.loads(hp.read_text(encoding="utf-8")), dom)
        _atomic_write_json(ddir / "active_harness.json", h)
        _rebuild_index(dom, h)
        return {"ok": True, "message": f"已回滚 {dom} Harness 到 {version_id}", "harness": h}


# ---------------- 闭环注入：看盘 Prompt + MT5 执行风控 ----------------

def render_prompt_injection(symbol: str | None = None, cycle: str | None = None) -> str:
    """将当前生效的 Harness² 规则与证据记忆渲染为紧凑提示词片段，注入 AI 看盘。"""
    cfg = load_config()
    if not (cfg.get("enabled") and cfg.get("apply_to_prompt")):
        return ""
    h = load_active_harness(symbol)
    if h["version"] == 0 and not (h["system_overlay"] or h["guardrails"] or h["memory"]):
        return ""

    lines = [f"【Harness² 自主演进外壳（{h['domain']} · {h['version_id']}，来自历史市场与实盘下单反思）】"]
    if h["guardrails"]:
        lines.append("风控与纪律护栏：")
        for g in h["guardrails"]:
            lines.append(f"- {g}")
    if h["system_overlay"]:
        lines.append("盘面策略补充：")
        for s in h["system_overlay"]:
            lines.append(f"- {s}")
    pol = h["execution_policy"]
    pref_map = {"stop_first": "顺势优先突破单", "limit_in_range": "震荡边界优先限价单", "auto": "按结构自适应"}
    lines.append(f"当前执行风控状态：风险系数 {pol['risk_scale']}x | 订单偏好 {pref_map.get(pol['order_preference'], '自适应')}"
                 + (f" | 说明：{pol['notes']}" if pol.get("notes") else ""))

    # 筛选与当前周期匹配或通用（cycle=""）的最近记忆
    mems = [m for m in h["memory"] if not m.get("cycle") or not cycle or m["cycle"] == cycle][:6]
    if mems:
        lines.append("已验证经验记忆（情境 → 教训｜证据）：")
        for m in mems:
            lines.append(f"- 情境：{m['cue']} → 教训：{m['lesson']}（证据：{m['evidence']}）")
    return "\n".join(lines)


def get_execution_policy(symbol: str | None = None) -> dict[str, Any]:
    """供 MT5 下单模块读取动态风控系数与滑点缓冲。"""
    cfg = load_config()
    h = load_active_harness(symbol)
    active = bool(cfg.get("enabled") and cfg.get("apply_to_mt5") and h["version"] > 0)
    pol = dict(h["execution_policy"])
    return {
        "active": active,
        "domain": h["domain"],
        "version_id": h["version_id"],
        "risk_scale": pol["risk_scale"] if active else 1.0,
        "extra_deviation": pol["extra_deviation"] if active else 0,
        "order_preference": pol["order_preference"],
        "tp_mode_hint": pol["tp_mode_hint"],
        "notes": pol["notes"] if active else "",
    }


def get_state(symbol: str | None = None, source: str = "binance") -> dict[str, Any]:
    ctx = get_active_context()
    sym = symbol or ctx.get("symbol") or "GLOBAL"
    src = source or ctx.get("source") or "binance"
    dom = domain_key(sym)
    return {
        "domain": dom,
        "config": load_config(),
        "active_harness": load_active_harness(dom),
        "versions": _list_versions(dom),
        "reflections": _recent_reflections(dom, limit=10),
        "market_evidence": collect_market_evidence(dom, limit=12),
        "mt5_evidence": _collect_mt5_evidence(sym, src),
        "busy": _evolve_lock.locked(),
    }
