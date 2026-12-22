/* Self-Evolving Trader · 实战看盘前端
   轮询 /api/state（1s）和 /api/bars（2.5s），画 M15/H1、区间带、价位线、事件竖线。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const LW = window.LightweightCharts;
  const CSS = getComputedStyle(document.documentElement);
  const col = n => CSS.getPropertyValue(n).trim();
  const C = {
    up: col("--up"), down: col("--down"), ema: col("--ema"), res: col("--res"), sup: col("--sup"),
    entry: col("--entry"), sl: col("--sl"), tp: col("--tp"),
    order: col("--ev-order"), cancel: col("--ev-cancel"), fill: col("--ev-fill"), tp1: col("--ev-tp1"), exit: col("--ev-exit"), accent: col("--accent"),
  };
  const CYCLE_COLOR = { "极速上涨": "#34f5c8", "极速下跌": "#ff5c7a", "上涨通道": "#4ade80",
                        "下跌通道": "#f87171", "震荡区间": "#a78bfa" };
  const ACT = { hold: "不动", place_stop: "挂突破单", place_limit: "挂限价单", cancel: "撤单",
                modify: "延伸止盈", close: "平仓", filled: "成交", tp1_partial: "TP1平半仓", auto_exit: "出场" };
  const EVT = { init_zone: "给出区间", rezone: "换区间", skip: "跳过" };

  const pad = n => String(n).padStart(2, "0");
  const fmtCountdown = sec => {
    const s = Math.max(0, Math.floor(sec));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
  };
  const hm = t => { const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const mdhm = t => { const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm(t)}`; };
  const fx = (v, d = 2) => (v === null || v === undefined || v === 0 || isNaN(v)) ? "—" : Number(v).toFixed(d);
  const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

  /* ---------------- 图表 ---------------- */
  function makeChart(el, opts = {}) {
    return LW.createChart(el, Object.assign({
      autoSize: true,
      layout: { background: { type: "solid", color: "transparent" }, textColor: "#7a8a9e",
                fontFamily: "JetBrains Mono, Consolas, monospace", fontSize: 11, attributionLogo: false },
      grid: { vertLines: { color: "rgba(120,190,235,0.05)" }, horzLines: { color: "rgba(120,190,235,0.06)" } },
      rightPriceScale: { borderColor: "rgba(120,190,235,0.14)", scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 14, barSpacing: 8,
                   timeVisible: true, secondsVisible: false,
                   tickMarkFormatter: t => hm(t) },
      crosshair: { mode: LW.CrosshairMode.Normal,
                   vertLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" },
                   horzLine: { color: "rgba(94,234,212,0.35)", labelBackgroundColor: "#0d9488" } },
      localization: { timeFormatter: t => mdhm(t), priceFormatter: p => p.toFixed(2) },
    }, opts));
  }
  const candleOpts = { upColor: C.up, downColor: C.down, borderUpColor: C.up, borderDownColor: C.down,
                       wickUpColor: C.up, wickDownColor: C.down, priceLineColor: C.accent };

  const m15 = makeChart($("m15Chart"));
  const m15c = m15.addCandlestickSeries(candleOpts);
  const m15e = m15.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                   lastValueVisible: false, crosshairMarkerVisible: false });
  const h1 = makeChart($("h1Chart"), { timeScale: { borderColor: "rgba(120,190,235,0.14)", rightOffset: 8,
                       barSpacing: 6, timeVisible: true, tickMarkFormatter: t => hm(t) } });
  const h1c = h1.addCandlestickSeries(candleOpts);
  const h1e = h1.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false,
                                 lastValueVisible: false, crosshairMarkerVisible: false });

  // 副图：成交量柱（主周期每根的成交量，涨绿跌红）+ 蓝色 CVD 累计主动净量曲线。和大周期二选一，默认成交量。
  const h1v = h1.addHistogramSeries({ priceFormat: { type: "volume" }, priceLineVisible: false,
                                      lastValueVisible: false });
  const h1cvd = h1.addLineSeries({ priceScaleId: "cvd", color: "#38bdf8", lineWidth: 2,
                                   priceLineVisible: false, lastValueVisible: false,
                                   crosshairMarkerVisible: true });
  h1.priceScale("cvd").applyOptions({ visible: false, scaleMargins: { top: 0.1, bottom: 0.1 } });
  let subMode = localStorage.getItem("subMode") === "htf" ? "htf" : "vol";
  let lastH1Len = 0, baseTagTxt = "", highTagTxt = "";
  let lastM15Bars = [], lastH1Bars = [], lastForming = null, lastFormingH1 = null;
  let lastClosedCvd = 0, hasCvdData = false;
  const volBar = b => ({ time: b.time, value: b.vol ?? b.tick_volume ?? 0,
                         color: b.close >= b.open ? "rgba(46,230,182,0.55)" : "rgba(255,92,122,0.55)" });

  function buildCvdSeries(bars) {
    let acc = 0, any = false;
    const pts = [];
    for (const b of bars) {
      if (b.delta != null && isFinite(b.delta)) {
        acc += Number(b.delta);
        any = true;
        pts.push({ time: b.time, value: acc });
      }
    }
    return { pts, end: acc, any };
  }

  // 副图只放当前模式那一路数据：两路混在同一张图会撑出不同的时间轴点集，柱子就和主图错位。
  function renderSubBars() {
    const vol = subMode === "vol";
    const m15bars = lastForming ? lastM15Bars.concat([lastForming]) : lastM15Bars;
    const h1bars = lastFormingH1 ? lastH1Bars.concat([lastFormingH1]) : lastH1Bars;
    h1v.setData(vol ? m15bars.map(volBar) : []);
    const closedCvd = buildCvdSeries(lastM15Bars);
    lastClosedCvd = closedCvd.end;
    hasCvdData = closedCvd.any || (lastForming != null && lastForming.delta != null && isFinite(lastForming.delta));
    if (vol && hasCvdData) {
      const pts = closedCvd.pts.slice();
      if (lastForming && lastForming.delta != null && isFinite(lastForming.delta)) {
        pts.push({ time: lastForming.time, value: lastClosedCvd + Number(lastForming.delta) });
      }
      h1cvd.setData(pts);
    } else {
      h1cvd.setData([]);
    }
    if (vol) $("h1Title").textContent = hasCvdData ? "成交量 · CVD" : "成交量";
    h1c.setData(vol ? [] : h1bars.map(b => ({ time: b.time, open: b.open, high: b.high,
                                              low: b.low, close: b.close })));
    h1e.setData(vol ? [] : h1bars.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
  }

  function applySubMode() {
    const vol = subMode === "vol";
    h1c.applyOptions({ visible: !vol }); h1e.applyOptions({ visible: !vol });
    h1v.applyOptions({ visible: vol }); h1cvd.applyOptions({ visible: vol });
    renderSubBars();
    $("h1Title").textContent = vol ? (hasCvdData ? "成交量 · CVD" : "成交量") : "大方向";
    $("highTag").textContent = vol ? baseTagTxt : highTagTxt;
    const r = vol ? m15.timeScale().getVisibleLogicalRange()
                  : (lastH1Len ? { from: lastH1Len - 120, to: lastH1Len + 8 } : null);
    if (r) h1.timeScale().setVisibleLogicalRange(r);
  }
  // 成交量模式下，副图时间轴跟着主图走（两边根数一致，逻辑区间直接复用）
  m15.timeScale().subscribeVisibleLogicalRangeChange(r => {
    if (subMode === "vol" && r) h1.timeScale().setVisibleLogicalRange(r);
  });
  applySubMode();

  let barTimes = new Set();
  let lastM15Len = 0, lastM15T = 0, firstLoad = true, lastBarT = 0, lastMarket = "";

  // 每次换市场或变更品种/周期都开启新一代视图，旧请求即使晚到也不能覆盖它。
  let view = new AbortController(), activeId = null, stream = null, mutating = false;
  let marketTimer = null, marketData = null, marketVersion = 0;
  const marketHeaders = () => activeId ? { "X-Market-Id": activeId } : {};
  const displayKey = key => activeId ? `market:${activeId}:${key}` : key;
  const matchesView = data => !data.market_id || data.market_id === activeId;
  const pendingReads = new Map();
  async function readView(path) {
    const { signal } = view;
    const key = path.split('?')[0];
    if (pendingReads.get(key) === signal) return;
    pendingReads.set(key, signal);
    try {
      const res = await fetch(path, { cache: 'no-store', signal });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || '服务未连接');
      if (!signal.aborted && (key === '/api/state' || matchesView(data))) return data;
    } catch (e) {
      if (!signal.aborted && key === '/api/state') setAi({ err: '服务未连接' });
    } finally {
      if (pendingReads.get(key) === signal) pendingReads.delete(key);
    }
  }

  async function loadBars() {
    if (!S || mutating) return;
    const current = view, d = await readView('/api/bars');
    if (!d || view !== current) return;
    if (d.booting) {
      if (lastMarket) {
        [m15c, m15e, h1c, h1e, h1v, h1cvd].forEach(series => series.setData([]));
        startMarket("");
      }
      return;
    }
    const market = JSON.stringify(d.market || []);
    if (d.market && market !== JSON.stringify([S.source, S.symbol, S.interval])) return;
    if (market !== lastMarket) startMarket(market);
    const m = d.m15.map(b => ({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close }));
    const lastT = m.length ? m[m.length - 1].time : 0;
    if (m.length !== lastM15Len || lastT !== lastM15T) {
      m15c.setData(m);
      m15e.setData(d.m15.filter(b => b.ema20 != null).map(b => ({ time: b.time, value: b.ema20 })));
      lastM15Len = m.length; lastM15T = lastT;
      barTimes = new Set(m.map(b => b.time));
      lastH1Len = d.h1.length;
      lastM15Bars = d.m15; lastH1Bars = d.h1;
      lastForming = d.forming || null; lastFormingH1 = d.forming_h1 || null;
      renderSubBars();
      if (firstLoad) {
        m15.timeScale().setVisibleLogicalRange({ from: m.length - 150, to: m.length + 14 });
        h1.timeScale().setVisibleLogicalRange(subMode === "vol"
          ? { from: m.length - 150, to: m.length + 14 }
          : { from: d.h1.length - 120, to: d.h1.length + 8 });
        firstLoad = false;
      }
    }
    if (d.forming) {
      m15c.update(d.forming); barTimes.add(d.forming.time);
      lastForming = d.forming;
      if (subMode === "vol") {
        h1v.update(volBar(d.forming));   // 正在走的这根也显示成交量
        if (hasCvdData && d.forming.delta != null && isFinite(d.forming.delta)) {
          h1cvd.update({ time: d.forming.time, value: lastClosedCvd + Number(d.forming.delta) });
        }
      }
    }
    lastBarT = Math.max(lastM15T, d.forming ? d.forming.time : 0);
    if (d.forming_h1) {
      lastFormingH1 = d.forming_h1;
      if (subMode === "htf") h1c.update(d.forming_h1);
    }
  }

  function startMarket(key) {
    lastMarket = key;
    firstLoad = true;
    lastM15Len = lastM15T = lastH1Len = lastBarT = 0;
    lastM15Bars = []; lastH1Bars = []; lastForming = null; lastFormingH1 = null;
    lastClosedCvd = 0; hasCvdData = false;
    barTimes.clear();
    setPriceLines({});
    setEvents({});
    curPlan = null;
    HEAT = null;
    tlSig = "";
  }

  /* ---------- 价位线（挂单/持仓）与事件标记 ---------- */
  let priceLines = [], plSig = "";
  function setPriceLines(s) {
    const lines = [];
    const p = s.position, o = s.pending;
    if (p) {
      lines.push([p.entry, C.entry, "入场"], [p.sl, C.sl, "止损"], [p.tp1, C.tp, "TP1"]);
      if (p.tp2 && p.tp2 !== p.tp1) lines.push([p.tp2, C.tp, "TP2"]);
      if (o && o.side !== p.side && o.entry)
        lines.push([o.entry, C.sl, o.kind === "stop" ? "反向平仓(突破)" : "反向平仓(限价)"]);
    } else if (o) {
      lines.push([o.entry, C.entry, o.kind === "stop" ? "突破挂单" : "限价挂单"], [o.sl, C.sl, "止损"], [o.tp1, C.tp, "TP1"]);
      if (o.tp2 && o.tp2 !== o.tp1) lines.push([o.tp2, C.tp, "TP2"]);
    }
    const sig = JSON.stringify(lines);
    if (sig === plSig) return;
    plSig = sig;
    priceLines.forEach(l => m15c.removePriceLine(l));
    priceLines = lines.map(([price, color, title]) => m15c.createPriceLine({
      price, color, title, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true }));
  }

  let chartEvents = [], mkSig = "";
  function setEvents(s) {
    const steps = [...(s.history || []).slice(-3).flatMap(h => h.steps), ...(s.timeline || [])];
    const ev = [];
    for (const st of steps) {
      if (st.kind !== "decision" || !st.t) continue;
      if (st.action === "place_stop" || st.action === "place_limit")
        ev.push({ t: st.t, type: "order", side: st.side,
                  text: st.reverse_exit ? "平仓挂单" : (st.side === "buy" ? "挂多" : "挂空") });
      else if (st.action === "cancel" && st.applied !== false)
        ev.push({ t: st.t, type: "cancel", text: "撤单" });
      else if (st.action === "filled") ev.push({ t: st.t, type: "fill", text: "成交" });
      else if (st.action === "tp1_partial") ev.push({ t: st.t, type: "tp1", text: "TP1半仓" });
      else if (st.action === "auto_exit") ev.push({ t: st.t, type: "exit", text: st.outcome || "出场" });
    }
    chartEvents = ev;
    const markers = ev.filter(e => barTimes.has(e.t)).map(e => ({
      time: e.t,
      position: e.type === "order" ? (e.side === "buy" ? "belowBar" : "aboveBar") : "aboveBar",
      color: e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit,
      shape: e.type === "order" ? (e.side === "buy" ? "arrowUp" : "arrowDown") : (e.type === "fill" || e.type === "cancel") ? "circle" : "square",
      text: e.text,
    })).sort((a, b) => a.time - b.time);
    const sig = JSON.stringify(markers);
    if (sig !== mkSig) { mkSig = sig; m15c.setMarkers(markers); }
  }

  /* ---------- 覆盖层：区间带 + 事件竖线 ---------- */
  const ov = $("m15Overlay"), octx = ov.getContext("2d");
  let curPlan = null;
  function drawOverlay() {
    const box = ov.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    if (ov.width !== Math.round(box.width * dpr) || ov.height !== Math.round(box.height * dpr)) {
      ov.width = Math.round(box.width * dpr); ov.height = Math.round(box.height * dpr);
    }
    octx.setTransform(dpr, 0, 0, dpr, 0, 0);
    octx.clearRect(0, 0, box.width, box.height);
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - m15.timeScale().height();
    octx.save(); octx.beginPath(); octx.rect(0, 0, paneW, paneH); octx.clip();
    octx.font = "600 10.5px JetBrains Mono, monospace";

    if (curPlan) {
      const band = (b, color, label, price) => {
        if (!b) return;
        const y1 = m15c.priceToCoordinate(b[1]), y2 = m15c.priceToCoordinate(b[0]);
        if (y1 === null || y2 === null) return;
        const g = octx.createLinearGradient(0, 0, paneW, 0);
        g.addColorStop(0, color + "08"); g.addColorStop(.6, color + "1c"); g.addColorStop(1, color + "30");
        octx.fillStyle = g; octx.fillRect(0, Math.min(y1, y2), paneW, Math.abs(y2 - y1));
        const yc = m15c.priceToCoordinate(price);
        if (yc !== null) {
          octx.strokeStyle = color; octx.globalAlpha = .85; octx.setLineDash([6, 4]); octx.lineWidth = 1.2;
          octx.beginPath(); octx.moveTo(0, yc); octx.lineTo(paneW, yc); octx.stroke(); octx.setLineDash([]);
          octx.globalAlpha = 1;
          const txt = `${label} ${price.toFixed(2)}`;
          const tw = octx.measureText(txt).width;
          octx.fillStyle = "rgba(5,9,16,0.85)";
          octx.fillRect(6, yc - 17, tw + 12, 15);
          octx.strokeStyle = color; octx.globalAlpha = .6; octx.lineWidth = 1;
          octx.strokeRect(6.5, yc - 16.5, tw + 11, 14);
          octx.globalAlpha = 1; octx.fillStyle = color;
          octx.fillText(txt, 12, yc - 6);
        }
      };
      band(curPlan.upper_band, C.res, "阻力", curPlan.upper);
      band(curPlan.lower_band, C.sup, "支撑", curPlan.lower);
    }

    for (const e of chartEvents) {
      const x = m15.timeScale().timeToCoordinate(e.t);
      if (x === null) continue;
      const color = e.type === "order" ? C.order : e.type === "cancel" ? C.cancel : e.type === "fill" ? C.fill : e.type === "tp1" ? C.tp1 : C.exit;
      octx.strokeStyle = color; octx.globalAlpha = .55; octx.setLineDash([3, 4]); octx.lineWidth = 1;
      octx.beginPath(); octx.moveTo(x, 0); octx.lineTo(x, paneH); octx.stroke(); octx.setLineDash([]);
      octx.globalAlpha = 1;
    }
    octx.restore();
    requestAnimationFrame(drawOverlay);
  }
  requestAnimationFrame(drawOverlay);

  /* ---------- 挂单热力图 + 成交量分布（画在 K 线下面，K 线透明所以能透出来） ---------- */
  const hv = $("m15Heat"), hctx = hv.getContext("2d");
  let showHeat = localStorage.getItem("showHeat") !== "0";
  let showVP = localStorage.getItem("showVP") !== "0";
  let HEAT = null, heatSig = "";
  const lerp = (a, b, t) => Math.round(a + (b - a) * t);

  function applyHeatToggle(binance = true) {
    $("lgHeat").classList.toggle("off", !binance || !showHeat);
    $("lgVp").classList.toggle("off", !binance || !showVP);
    heatSig = "";
  }

  // 色阶上限：取所有格子挂单量的 95 分位，免得一堵大墙把别的都压暗
  function calcScale(cols) {
    const a = [];
    for (const cells of cols.values()) for (const c of cells) a.push(Math.abs(c[1]));
    if (!a.length) return 1;
    a.sort((x, y) => x - y);
    return a[Math.min(a.length - 1, Math.floor(a.length * 0.95))] || 1;
  }

  // 把所有列画成一张小图（一格一个像素），画到屏幕上时再拉伸，缩放拖动才不卡
  function buildHeatImg() {
    let t0 = Infinity, t1 = -Infinity, i0 = Infinity, i1 = -Infinity;
    for (const [t, cells] of HEAT.cols) {
      if (!cells.length) continue;
      if (t < t0) t0 = t; if (t > t1) t1 = t;
      for (const c of cells) { if (c[0] < i0) i0 = c[0]; if (c[0] > i1) i1 = c[0]; }
    }
    if (t0 === Infinity) return null;
    const nC = Math.round((t1 - t0) / HEAT.colSec) + 1, nR = i1 - i0 + 1;
    if (nC > 4000 || nR > 1500) return null;
    const cv = document.createElement("canvas"); cv.width = nC; cv.height = nR;
    const g = cv.getContext("2d"), img = g.createImageData(nC, nR), px = img.data;
    for (const [t, cells] of HEAT.cols) {
      const cx = Math.round((t - t0) / HEAT.colSec);
      for (const [i, v] of cells) {
        const o = ((i1 - i) * nC + cx) * 4;
        const k = Math.pow(Math.min(1, Math.abs(v) / HEAT.scale), 0.6);
        if (v > 0) { px[o] = lerp(14, 120, k); px[o + 1] = lerp(116, 255, k); px[o + 2] = lerp(144, 230, k); }
        else { px[o] = lerp(140, 255, k); px[o + 1] = lerp(30, 130, k); px[o + 2] = lerp(70, 150, k); }
        px[o + 3] = Math.round(255 * (0.08 + 0.62 * k));
      }
    }
    g.putImageData(img, 0, 0);
    return { cv, t0, nC, i0, i1 };
  }

  async function loadHeat() {
    if (!S || mutating || S.booting || !isBinanceSource(S.source)) return;
    try {
      const since = HEAT && HEAT.last ? HEAT.last - 2 * HEAT.colSec : 0;
      const current = view, d = await readView(`/api/heat?since=${since}`);
      if (!d || current !== view) return;
      if (d.booting || d.available === false || (S && !isBinanceSource(S.source))) { HEAT = null; return; }
      if (!HEAT || d.key !== HEAT.key) {         // 第一次、换品种、换周期、服务重启：从头来
        HEAT = { key: d.key, cols: new Map(), last: 0, ver: 0, img: null, ref: d.price || 0 };
        if (since !== 0) return loadHeat();   // 刚才只要了增量，现在要全量
      }
      HEAT.colSec = d.col_sec; HEAT.step = d.step; HEAT.bin = d.bin;
      for (const c of d.cols) { HEAT.cols.set(c.t, c.c); if (c.t > HEAT.last) HEAT.last = c.t; }
      HEAT.vp = d.vp; HEAT.depth = d.depth;
      if (!HEAT.ref && d.price) HEAT.ref = d.price;
      HEAT.scale = calcScale(HEAT.cols);
      HEAT.img = buildHeatImg();
      HEAT.ver++;
    } catch { /* 下次再试 */ }
  }

  function drawHeat() {
    requestAnimationFrame(drawHeat);
    const box = hv.getBoundingClientRect(), dpr = devicePixelRatio || 1;
    const W = Math.round(box.width * dpr), H = Math.round(box.height * dpr);
    const ts = m15.timeScale();
    const on = HEAT && lastBarT && (showHeat || showVP);
    let xc = null, spacing = 8, yA = null, yB = null;
    if (on) {
      xc = ts.timeToCoordinate(lastBarT);
      const x0 = ts.logicalToCoordinate(0), x1 = ts.logicalToCoordinate(1);
      if (x0 !== null && x1 !== null) spacing = x1 - x0;
      yA = m15c.priceToCoordinate(HEAT.ref); yB = m15c.priceToCoordinate(HEAT.ref + 50 * (HEAT.bin || 1));
    }
    const f = v => v === null ? "n" : v.toFixed(1);
    const sig = [W, H, on ? HEAT.ver : -1, f(xc), spacing.toFixed(2), f(yA), f(yB), showHeat, showVP].join("|");
    if (sig === heatSig) return;               // 什么都没变就不重画
    heatSig = sig;
    if (hv.width !== W || hv.height !== H) { hv.width = W; hv.height = H; }
    hctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    hctx.clearRect(0, 0, box.width, box.height);
    if (!on || xc === null) return;
    const paneW = box.width - m15.priceScale("right").width();
    const paneH = box.height - ts.height();
    hctx.save(); hctx.beginPath(); hctx.rect(0, 0, paneW, paneH); hctx.clip();
    const X = t => xc + (((t - lastBarT) / HEAT.step) - 0.5) * spacing;
    const bin = HEAT.bin;

    if (showHeat && HEAT.img) {
      const im = HEAT.img;
      const xL = X(im.t0), xR = X(im.t0 + im.nC * HEAT.colSec);
      const yT = m15c.priceToCoordinate((im.i1 + 1) * bin), yBt = m15c.priceToCoordinate(im.i0 * bin);
      if (yT !== null && yBt !== null && xR > xL && yBt > yT) {
        hctx.imageSmoothingEnabled = true;
        hctx.drawImage(im.cv, xL, yT, xR - xL, yBt - yT);
      }
    }

    if (showVP && HEAT.vp && HEAT.vp.rows.length) {
      const vp = HEAT.vp, vb = vp.bin;
      let vmax = 0; for (const r of vp.rows) if (r[1] > vmax) vmax = r[1];
      const maxW = Math.min(190, paneW * 0.17);
      for (const [i, v] of vp.rows) {
        const yT = m15c.priceToCoordinate((i + 1) * vb), yBt = m15c.priceToCoordinate(i * vb);
        if (yT === null || yBt === null) continue;
        const mid = (i + 0.5) * vb, w = maxW * v / vmax;
        hctx.fillStyle = (mid >= vp.val && mid <= vp.vah) ? "rgba(167,139,250,0.46)" : "rgba(167,139,250,0.20)";
        hctx.fillRect(paneW - w, yT + 0.5, w, Math.max(1, yBt - yT - 1));
      }
      const yp = m15c.priceToCoordinate(vp.poc);
      if (yp !== null) {
        hctx.strokeStyle = "rgba(251,191,36,0.75)"; hctx.lineWidth = 1; hctx.setLineDash([5, 4]);
        hctx.beginPath(); hctx.moveTo(0, yp); hctx.lineTo(paneW, yp); hctx.stroke(); hctx.setLineDash([]);
        hctx.font = "600 10.5px JetBrains Mono, monospace";
        const txt = `POC ${vp.poc.toFixed(2)}`, tw = hctx.measureText(txt).width;
        hctx.fillStyle = "rgba(5,9,16,0.85)"; hctx.fillRect(paneW - tw - 14, yp - 8, tw + 10, 15);
        hctx.fillStyle = "#fbbf24"; hctx.fillText(txt, paneW - tw - 9, yp + 3);
      }
    }
    hctx.restore();
  }
  requestAnimationFrame(drawHeat);
  applyHeatToggle();

  /* ---------------- 状态 ---------------- */
  let lastPrice = null, S = null;
  const isBinanceSource = source => source === "binance_spot" || source === "binance";
  const marketLabels = { binance_spot: "BINANCE · SPOT", binance: "BINANCE · PERP", mt5: "METATRADER 5", tradingview: "TRADINGVIEW" };
  let notifiedFeedFailure = "";
  const feedDialog = $("feedUnavailableDialog");
  const spotFallback = $("fallbackToSpot");
  const marketDialog = $('marketDialog');
  const sourceNames = { binance_spot: '币安现货', binance: '币安合约', tradingview: 'TradingView', mt5: 'MT5' };
  const marketKey = s => JSON.stringify([s.source, s.symbol, s.interval]);

  function resetView(id) {
    view.abort(); view = new AbortController();
    stream?.close(); stream = null;
    activeId = id; S = null; lastPrice = null; CFG = {}; cfgLoaded = false;
    startMarket('');
    [m15c, m15e, h1c, h1e, h1v].forEach(series => series.setData([]));
    baseTagTxt = highTagTxt = '';
    const preference = key => localStorage.getItem(displayKey(key)) ?? localStorage.getItem(key);
    subMode = preference('subMode') === 'htf' ? 'htf' : 'vol';
    showHeat = preference('showHeat') !== '0'; showVP = preference('showVP') !== '0';
    applySubMode();
    heatSig = ''; hctx.clearRect(0, 0, hv.width, hv.height); octx.clearRect(0, 0, ov.width, ov.height);
    liveSeg = null; segs.clear(); setLive(false); streamAtBottom = true;
    pane.innerHTML = '<div class="stream-empty" id="streamEmpty">等待当前市场的分析…</div>';
    $('summaryText').textContent = '等待第一次决策…';
    $('streamSub').textContent = '等待下一根';
    $('posDot').classList.remove('on');
    ['decCards', 'tab-position', 'tab-timeline', 'tab-settings', 'hiTf', 'tfChip', 'marketSource',
      'baseTag', 'highTag', 'cdLabel'].forEach(id => $(id).replaceChildren());
    ['symName', 'price', 'cdNum'].forEach(id => $(id).textContent = '—');
    $('cdProg').style.strokeDashoffset = '119.4';
    const cdBox = $('cdNum').closest('.countdown');
    if (cdBox) cdBox.title = '距本根收盘';
    $('price').classList.remove('up', 'down'); $('toast').classList.remove('show');
    setAi({main: '切换中', sub: '正在刷新行情'});
    notifiedFeedFailure = '';
    [feedDialog, $('binanceAssistDialog'), $('leaveBinanceDialog'), marketDialog].forEach(d => { if (d.open) d.close(); });
  }

  function renderMarkets(data) {
    marketData = data;
    const list = $('marketList');
    const old = new Map([...list.children].map(el => [el.dataset.id, el]));
    $('marketCount').textContent = `${data.markets.length} / ${data.max_markets}`;
    for (const m of data.markets) {
      let card = old.get(m.id);
      if (!card) {
        card = document.createElement('div'); card.className = 'watch-card'; card.dataset.id = m.id;
        card.innerHTML = `<button type="button" class="watch-pick"></button><button type="button" class="watch-remove">×</button>`;
        list.append(card);
      }
      old.delete(m.id);
      const [pick, remove] = card.children;
      const selected = activeId === m.id;
      const reveal = selected && !card.classList.contains('active');
      card.classList.toggle('active', selected);
      pick.setAttribute('aria-pressed', String(selected));
      const phase = m.error ? '行情异常' : m.booting ? '连接中' : m.paused ? '已暂停' : m.busy ? (m.task || '分析中') : PHASE_NAME[m.phase] || '等待中';
      const price = m.price == null ? '—' : Number(m.price).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 8 });
      const name = `${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}`;
      pick.title = `${name} · ${m.error || phase}${m.last_action ? ' · 最近：' + (ACT[m.last_action] || m.last_action) : ''}`;
      pick.innerHTML = `<span><b>${esc(m.symbol)}</b>${esc(m.interval)}</span>
        <span><strong>${esc(price)}</strong><small class="${m.position ? 'watch-pos' : m.pending ? 'watch-order' : ''}">${m.position ? '持仓' : m.pending ? '挂单' : '空仓'}</small></span>
        <span><i class="${m.error ? 'watch-fail' : ''}">${esc(phase)}</i><small>${esc(sourceNames[m.source] || m.source)}</small></span>`;
      remove.disabled = data.markets.length <= 1;
      remove.title = remove.disabled ? '至少保留一个市场' : `移除 ${name}`;
      remove.setAttribute('aria-label', remove.title);
      if (reveal) card.scrollIntoView({block:'nearest', inline:'nearest'});
    }
    old.forEach(el => el.remove());
    if (marketDialog.open) updateEstimate();
  }

  async function loadMarkets() {
    if (!activeId || mutating) return;
    const version = marketVersion, current = view;
    const data = await readView('/api/markets');
    if (!data || !Array.isArray(data.markets) || version !== marketVersion || current !== view || mutating) return;
    if (data.active !== activeId) { loadState(); return; }
    renderMarkets(data);
  }

  async function changeMarkets(path, method, body) {
    if (!activeId || mutating) return;
    mutating = true; marketVersion++;
    $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = true;
    $('marketError').textContent = '';
    try {
      const res = await fetch('/api/markets' + path, { method, headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined });
      const data = await res.json();
      if (!res.ok || !data.ok) throw new Error(data.error || '市场操作失败');
      if (marketDialog.open) marketDialog.close();
      if (data.active !== activeId) resetView(data.active);
      renderMarkets(data);
      if (body) toast(`已新增 ${data.added} 个市场，跳过重复 ${data.skipped} 个`);
    } catch (err) {
      const message = err.message || '市场操作失败，请重试';
      if (marketDialog.open) $('marketError').textContent = message;
      else toast(message);
    } finally {
      mutating = false;
      $('marketStrip').inert = $('main').inert = $('aiPill').disabled = $('marketForm').inert = false;
      loadState();
    }
  }

  $('marketList').onclick = e => {
    const card = e.target.closest('.watch-card');
    const m = card && marketData?.markets.find(item => item.id === card.dataset.id);
    if (!m || mutating) return;
    const path = '/' + encodeURIComponent(m.id);
    if (e.target.closest('.watch-remove')) {
      if (marketData.markets.length <= 1) return;
      const risk = m.position ? '当前有模拟持仓。' : m.pending ? '当前有模拟挂单。' : '';
      if (confirm(`确定移除 ${sourceNames[m.source] || m.source} · ${m.symbol} · ${m.interval}？\n${risk}移除后将停止监控该市场。`)) changeMarkets(path, 'DELETE');
    } else if (m.id !== activeId && e.target.closest('.watch-pick')) changeMarkets(path + '/select', 'POST');
  };
  $('marketList').addEventListener('wheel', e => {
    const list = e.currentTarget;
    if (e.ctrlKey || e.deltaX || list.scrollWidth <= list.clientWidth) return;
    list.scrollLeft += e.deltaY;
    e.preventDefault();
  }, { passive: false });

  function batchValues() {
    const source = $('marketSourceSelect').value;
    let text = $('marketSymbols').value;
    if (source !== 'mt5') text = text.toUpperCase();
    const symbols = [...new Set(text.split(/[\s,，]+/).filter(Boolean))];
    const intervals = [...$('marketIntervals').querySelectorAll('input:checked')].map(el => el.value);
    return {source, symbols, intervals};
  }
  function updateEstimate() {
    const {source, symbols, intervals} = batchValues();
    $('marketSymbols').placeholder = source === 'mt5' ? 'XAUUSD EURUSD' : source === 'tradingview' ? 'OANDA:XAUUSD, NASDAQ:AAPL' : 'BTCUSDT, ETHUSDT';
    const slots = marketData.max_markets - marketData.markets.length;
    $('marketEstimate').textContent = `${symbols.length} 个品种 × ${intervals.length} 个周期 · 剩余 ${slots} 个名额。重复组合会跳过，添加后显示首个新市场。`;
  }
  $('marketAdd').onclick = async () => {
    if (!activeId || !marketData || mutating) return;
    const current = view;
    const cfg = await readView('/api/config');
    if (view !== current || mutating || !activeId) return;
    if (!cfg || !cfg.multi_market) return toast('暂时无法读取市场配置，请重试');
    $('marketSourceSelect').replaceChildren(...cfg.sources.map(([key, name]) => new Option(name, key)));
    $('marketSourceSelect').value = cfg.source;
    $('marketIntervals').replaceChildren(...cfg.intervals.map(iv => {
      const label = document.createElement('label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = iv; input.checked = iv === cfg.interval;
      label.append(input, iv); return label;
    }));
    $('marketSymbols').value = ''; $('marketError').textContent = '';
    updateEstimate(); marketDialog.showModal();
  };
  $('marketCancel').onclick = () => marketDialog.close();
  marketDialog.oncancel = e => { if (mutating) e.preventDefault(); };
  $('marketForm').oninput = () => { $('marketError').textContent = ''; updateEstimate(); };
  $('marketForm').onsubmit = e => {
    e.preventDefault();
    const {source, symbols, intervals} = batchValues();
    if (!symbols.length || !intervals.length) { $('marketError').textContent = '请填写品种并至少选择一个周期。'; return; }
    changeMarkets('', 'POST', { source, symbols: symbols.join(', '), intervals });
  };
  let warnedStreamRun = null;
  function updateFeedDialog(s) {
    const name = s.source === "tradingview" ? "TradingView" : s.source === "binance" ? "币安合约" : "";
    const timeout = isBinanceSource(s.source) && !s.connectivity_failed &&
      (s.stream_timeouts || []).some(k => k === 'trade' || k === 'depth');
    if (!timeout && (!s.connectivity_failed || !name)) {
      notifiedFeedFailure = "";
      if (feedDialog.open) feedDialog.close();
      return;
    }
    const key = JSON.stringify([s.source, s.symbol, s.interval, timeout ? 'stream' : 'feed', s.run_id]);
    if (key === notifiedFeedFailure) return;
    if (feedDialog.open) feedDialog.close();
    if (timeout && (warnedStreamRun === s.run_id || (s.run_id && localStorage.getItem('orderflowWarningRun') === s.run_id))) return;
    if (document.querySelector('dialog[open]')) return;
    $("feedUnavailableTitle").textContent = timeout ? '币安订单流连接超时' : `无法连接${name}行情`;
    $("feedUnavailableDesc").textContent = timeout
      ? '当前网络无法正常获取实时成交或订单簿深度数据，部分订单流辅助信息暂不可用。\n可能会导致分析不精确，影响关键决策。\n需要科学上网或使用云服务器才能正常获取实时成交或订单簿深度数据'
      : `当前网络暂时无法获取${name}行情。你可以切回币安现货继续看盘，或查看云服务器部署说明。`;
    spotFallback.textContent = timeout ? '关闭订单流辅助Ai分析功能' : '切换回币安现货数据源';
    spotFallback.dataset.action = timeout ? 'disableOrderflow' : 'switchToSpot';
    feedDialog.querySelector('.assist-dialog-note').textContent = timeout
      ? (activeId ? '关闭后，所有监控市场都将停用订单流和期权辅助。' : '关闭后将停用订单流和期权辅助。')
      : '切换数据源会结束当前模拟局。云服务器的可用性取决于部署地区和网络。';
    feedDialog.showModal();
    if (timeout) {
      warnedStreamRun = s.run_id;
      if (s.run_id) localStorage.setItem('orderflowWarningRun', s.run_id);
    }
    notifiedFeedFailure = key;
  }
  spotFallback.onclick = async () => {
    const disable = spotFallback.dataset.action === 'disableOrderflow';
    spotFallback.disabled = true;
    try {
      const r = await postCfg(disable ? { orderflow: false } : { source: "binance_spot" });
      if (r) {
        feedDialog.close();
        CFG = r.config;
        if ($("tab-settings").classList.contains("active")) await loadSettings(r.config);
      }
    } finally { spotFallback.disabled = false; }
  };
  $("feedCloudGuide").onclick = () => feedDialog.close();

  async function loadState() {
    if (mutating) return;
    const current = view, s = await readView('/api/state');
    if (!s || view !== current || mutating) return;
    const id = s.multi_market ? s.market_id : null;
    if (id !== activeId || (S && marketKey(S) !== marketKey(s))) resetView(id);
    $('marketStrip').hidden = !id;
    if (id && !marketTimer) marketTimer = setInterval(loadMarkets, 2000);
    if (!id && marketTimer) {
      clearInterval(marketTimer); marketTimer = null; marketData = null;
      $('marketList').replaceChildren();
    }
    const first = !S, ready = first || (S.booting && !s.booting);
    if (!S || S.source !== s.source) {
      $("marketSource").textContent = marketLabels[s.source] || "行情";
      applyHeatToggle(isBinanceSource(s.source));
    }
    S = s;
    if (first) {
      if (id) loadMarkets();
      connectStream();
      reloadIfSettings();
    }
    if (ready) { loadBars(); loadHeat(); }
    updateFeedDialog(s);
    if (!isBinanceSource(s.source) || s.booting) HEAT = null;
    if (s.booting) {
      lastPrice = null;
      $("symName").textContent = s.symbol || "—";
      $("tfChip").textContent = s.interval || "";
      $("hiTf").textContent = "";
      $("price").textContent = "—";
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
      $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
      const cdBox = $("cdNum").closest(".countdown");
      if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
      $("aiPill").title = s.error || "正在连接行情…";
      setAi({ err: s.error || "正在连接行情…" });
      return;
    }
    $("aiPill").title = "";
    renderTop(s);
    curPlan = s.plan && s.ai.phase !== "skipping" ? s.plan : null;
    setPriceLines(s);
    setEvents(s);
    renderDecision(s); renderPosition(s); renderTimeline(s); renderSummary(s);
    if (s.error && !s.connectivity_failed) toast(s.error);
  }

  function setAi({ main, sub, cls = "", err }) {
    const pill = $("aiPill");
    pill.className = "ai-pill " + (err ? "err" : cls);
    $("aiMain").textContent = err ? "连接异常" : main;
    $("aiSub").textContent = err ? err.slice(0, 24) : sub;
  }

  // 设置页：把 ATR 倍数换算成当前点数，实时显示（ATR 每根变）
  function updateAtrPts(s) {
    const t1 = $("hintTp1Pts"), zn = $("hintZonePts");
    if (!t1 && !zn) return;          // 不在设置页
    const atr = s.atr;
    if (atr == null) {
      if (t1) t1.textContent = ""; if (zn) zn.textContent = "";
      return;
    }
    const mt = s.min_tp1_atr != null ? s.min_tp1_atr : (CFG.min_tp1_atr || 0);
    const am = s.atr_mult != null ? s.atr_mult : (CFG.atr_mult || 0);
    if (t1) t1.textContent = `当前 ATR≈${atr.toFixed(2)}，${mt}×ATR≈${(mt * atr).toFixed(1)} 点`;
    if (zn) zn.textContent = `当前区间带宽≈${(2 * am * atr).toFixed(1)} 点`;
  }

  function renderTop(s) {
    $("symName").textContent = s.symbol;
    $("tfChip").textContent = s.interval || "";
    $("hiTf").textContent = s.high_interval ? " · 大周期 " + s.high_interval : "";
    const pe = $("price");
    if (s.price != null) {
      pe.textContent = Number(s.price).toFixed(2);
      if (lastPrice !== null && s.price !== lastPrice) {
        pe.classList.remove("up", "down"); void pe.offsetWidth;
        pe.classList.add(s.price > lastPrice ? "up" : "down");
      }
      lastPrice = s.price;
    }
    const a = s.ai;
    if (a.paused) setAi({ main: "AI 已暂停", sub: "点击继续", cls: "paused" });
    else if (a.recovering) setAi({ main: "恢复模拟局", sub: `剩 ${a.recovering} 根 · 只执行原订单`, cls: "busy" });
    else if (a.busy) setAi({ main: "AI 思考中", sub: a.task, cls: "busy" });
    else {
      const sub = { waiting: "等价格碰区间", skipping: `铁丝网 · 跳过剩 ${a.skip_left} 根`,
                    engaged: "下一根收盘决策", planning: "准备开局" }[a.phase] || a.phase;
      setAi({ main: a.phase === "skipping" ? "AI 观望" : "AI 待命", sub });
    }
    const tfSec = s.tf_sec || 900;
    const hasCd = s.countdown != null && isFinite(s.countdown);
    if (hasCd) {
      const clamped = Math.max(0, Math.min(tfSec, s.countdown));
      $("cdNum").textContent = fmtCountdown(s.countdown);
      $("cdProg").style.strokeDashoffset = (119.4 * clamped / tfSec).toFixed(1);
    } else {
      $("cdNum").textContent = "--:--";
      $("cdProg").style.strokeDashoffset = "119.4";
    }
    baseTagTxt = (s.interval || "").toUpperCase();
    highTagTxt = (s.high_interval || "").toUpperCase();
    $("baseTag").textContent = baseTagTxt;
    $("highTag").textContent = subMode === "vol" ? baseTagTxt : highTagTxt;
    $("cdLabel").textContent = s.interval ? `${s.interval} 收盘` : "本根收盘";
    const cdBox = $("cdNum").closest(".countdown");
    if (cdBox) cdBox.title = s.interval ? `距本根 ${s.interval} 收盘` : "距本根收盘";
    const cd = hasCd ? `${fmtCountdown(s.countdown)} 后收盘` : "";
    $("streamSub").textContent = a.paused ? "已暂停" : a.busy ? `分析中 · ${a.task}` : (cd ? `等待下一根 · ${cd}` : "等待下一根");
    updateAtrPts(s);
  }

  const PHASE = {
    planning: ["◎", "开局判周期", "AI 正在结合主图和大周期，判断周期并给出支撑阻力"],
    skipping: ["⏸", "跳过铁丝网", "行情没有清晰结构，AI 选择先观望"],
    waiting: ["◇", "等待价格碰到区间", "价格进入支撑或阻力带后，开始逐根决策"],
    engaged: ["◆", "逐根决策中", "每根主图 K 线收盘后，AI 决定挂单、撤单或持有"],
    done: ["✓", "本局结束", "马上开始下一局"],
  };

  function cycleChip(c) {
    return c ? `<span class="cyc" style="background:${CYCLE_COLOR[c] || "#5eead4"}">${esc(c)}</span>` : "";
  }
  function actBadge(st) {
    const a = st.action;
    if (st.reverse_exit) {
      const kind = a === "place_stop" ? "突破" : "限价";
      return `<span class="badge b-order">${st.manual ? '手动 · ' : ''}反向平仓(${kind})</span>`;
    }
    let cls = "b-hold";
    if (a === "place_stop" || a === "place_limit") cls = st.side === "buy" ? "b-buy" : "b-sell";
    else if (a === "filled") cls = "b-fill"; else if (a === "tp1_partial") cls = "b-tp1"; else if (a === "auto_exit") cls = "b-exit";
    else if (a === "cancel") cls = "b-cancel";
    else if (a === "modify") cls = "b-order";
    const side = (a === "place_stop" || a === "place_limit") ? (st.side === "buy" ? " · 多" : " · 空") : "";
    const status = st.applied === false && a !== 'hold' ? ' · 未执行' : '';
    return `<span class="badge ${cls}">${st.manual ? '手动 · ' : ''}${ACT[a] || a}${side}${status}</span>`;
  }
  const rr = st => (st.entry && st.sl && st.tp1) ? (Math.abs(st.tp1 - st.entry) / Math.abs(st.entry - st.sl)).toFixed(2) : "—";

  function renderDecision(s) {
    const ph = PHASE[s.ai.phase] || PHASE.planning;
    let h = `<div class="card"><div class="card-h"><span class="card-t">STAGE · 阶段</span>
      <span class="muted small mono">${s.episode.restored ? '已恢复 · ' : ''}${esc(s.episode.id || "")}</span></div>
      <div class="phase"><div class="phase-ico">${ph[0]}</div><div>
      <div class="phase-main">${ph[1]}${s.ai.phase === "skipping" ? ` · 剩 ${s.ai.skip_left} 根` : ""}</div>
      <div class="phase-sub">${ph[2]}</div></div></div></div>`;
    const p = s.plan;
    if (p && s.ai.phase !== "skipping") {
      h += `<div class="card"><div class="card-h"><span class="card-t">ZONE · 区间</span>${cycleChip(p.cycle)}</div>
        <div class="kv"><div><span>阻力</span><b class="c-res">${fx(p.upper)}</b></div>
        <div><span>支撑</span><b class="c-sup">${fx(p.lower)}</b></div>
        <div><span>阻力带</span><b class="small">${p.upper_band ? fx(p.upper_band[0]) + " – " + fx(p.upper_band[1]) : "—"}</b></div>
        <div><span>支撑带</span><b class="small">${p.lower_band ? fx(p.lower_band[0]) + " – " + fx(p.lower_band[1]) : "—"}</b></div></div>
        ${p.reason ? `<div class="reason">${esc(p.reason)}</div>` : ""}</div>`;
    }
    const d = s.last_decision;
    if (d) {
      h += `<div class="card"><div class="card-h"><span class="card-t">DECISION · 最新决策</span>
        <span class="muted small mono">${d.settled_at ? mdhm(d.settled_at) : (d.t ? mdhm(d.t + s.tf_sec) : "")}</span></div>
        <div>${actBadge(d)} ${cycleChip(d.cycle)}</div>`;
      if (d.action === "tp1_partial" && d.exit) h += `<div class="kv"><div><span>平半仓价</span><b class="c-tp">${fx(d.exit)}</b></div>
        <div><span>已锁收益</span><b class="c-tp">${d.realized_R ? "+" + Number(d.realized_R).toFixed(2) + "R" : "—"}</b></div>
        <div><span>剩余止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>剩余 TP2</span><b class="c-tp">${fx(d.tp2)}</b></div></div>`;
      else if (d.reverse_exit && d.entry) h += `<div class="kv"><div><span>平仓触发价</span><b class="c-sl">${fx(d.entry)}</b></div>
        <div><span>方式</span><b>${d.action === "place_stop" ? "突破触发·仅平仓" : "限价触发·仅平仓"}</b></div></div>`;
      else if (d.entry) h += `<div class="kv"><div><span>入场</span><b class="c-entry">${fx(d.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(d.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(d.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(d.tp2)}</b></div>
        <div><span>TP1 盈亏比</span><b>${rr(d)}</b></div></div>`;
      if (d.reason) h += `<div class="reason">${esc(d.reason)}</div>`;
      h += `</div>`;
    }
    $("decCards").innerHTML = h;
  }

  /* ---------------- AI 实时分析（SSE 流式 + 打字机） ---------------- */
  const PHASE_NAME = { planning: "开局判周期", skipping: "重新判周期", waiting: "等待入场",
                       engaged: "逐根决策", plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" };
  const segs = new Map();            // id -> 段
  let streamAtBottom = true, liveSeg = null;
  const pane = $("streamPane");
  pane.addEventListener("scroll", () => { streamAtBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 40; }, { passive: true });

  // 从流到一半的 JSON 里取字段（不等它完整）
  function partialStr(raw, key) {
    const m = raw.match(new RegExp(`"${key}"\\s*:\\s*"`));
    if (!m) return null;
    let i = m.index + m[0].length, out = "";
    while (i < raw.length) {
      const ch = raw[i];
      if (ch === "\\") {
        const nx = raw[i + 1]; if (nx === undefined) break;
        out += nx === "n" ? "\n" : nx === "t" ? "  " : nx; i += 2; continue;
      }
      if (ch === '"') break;
      out += ch; i++;
    }
    return out;
  }
  const partialNum = (raw, key) => { const m = raw.match(new RegExp(`"${key}"\\s*:\\s*(-?\\d+(?:\\.\\d+)?)\\s*[,}]`)); return m ? Number(m[1]) : null; };

  function chipsHtml(raw, phase) {
    const out = [];
    // plan(开局判周期)阶段 AI 写的只是"设想的交易计划"，引擎还没到下单阶段，加标注避免误以为已挂单
    if (phase === "plan" && /"action"\s*:\s*"(place_stop|place_limit)"/.test(raw)) {
      out.push('<span class="badge" style="background:rgba(251,191,36,.18);color:#fbbf24">设想 · 未下单</span>');
    }
    const cyc = partialStr(raw, "cycle");
    const act = partialStr(raw, "action");
    if (act !== null && raw.includes('"action"') && /"action"\s*:\s*"[^"]*"/.test(raw)) {
      const side = /"side"\s*:\s*"[^"]*"/.test(raw) ? partialStr(raw, "side") : "";
      const cls = act === "place_stop" || act === "place_limit" ? (side === "buy" ? "b-buy" : "b-sell") : "b-hold";
      out.push(`<span class="badge ${cls}">${ACT[act] || act}${side ? (side === "buy" ? " · 多" : " · 空") : ""}</span>`);
    }
    if (cyc && /"cycle"\s*:\s*"[^"]*"/.test(raw)) out.push(cycleChip(cyc));
    const skipV = partialNum(raw, "skip");
    const skipping = skipV !== null && skipV > 0;
    const nums = skipping
      ? [["skip", "跳过", ""]]
      : [["upper", "阻力", "c-res"], ["lower", "支撑", "c-sup"], ["entry", "入场", "c-entry"],
         ["sl", "止损", "c-sl"], ["tp1", "TP1", "c-tp"], ["tp2", "TP2", "c-tp"], ["skip", "跳过", ""]];
    for (const [k, label, cls] of nums) {
      const v = partialNum(raw, k);
      if (v === null || (v === 0 && k !== "skip") || (k === "skip" && !v)) continue;
      out.push(`<span class="chip"><span>${label}</span><b class="${cls}">${k === "skip" ? v + " 根" : v.toFixed(2)}</b></span>`);
    }
    return out.join("");
  }

  function makeSeg(d, instant) {
    pane.querySelector("#streamEmpty")?.remove();
    const el = document.createElement("div");
    el.className = "seg";
    el.innerHTML = `<div class="seg-sep">${d.t ? hm(d.t) : ""} · <b>${PHASE_NAME[d.phase] || d.phase || "分析"}</b></div>
      <div class="think" style="display:none"><span class="think-tag">THINKING · 思考</span><div class="think-txt"></div></div>
      <div class="ana-chips"></div><div class="ana"></div>`;
    pane.appendChild(el);
    const g = { id: d.id, el, think: el.querySelector(".think"), thinkTxt: el.querySelector(".think-txt"),
                chips: el.querySelector(".ana-chips"), ana: el.querySelector(".ana"), phase: d.phase,
                rRaw: "", cRaw: "", rShown: 0, aShown: 0, chipSig: "", done: false };
    segs.set(d.id, g);
    while (segs.size > 8) { const [k, v] = segs.entries().next().value; v.el.remove(); segs.delete(k); }
    feedSeg(g, d.reasoning || "", d.content || "");
    if (instant) { g.rShown = g.rRaw.length; g.aShown = 1e9; }
    if (d.done) g.done = true;
    return g;
  }
  function feedSeg(g, r, c) { g.rRaw += r; g.cRaw += c; }

  // 打字机：每帧把显示长度往真实长度推进，积压越多推得越快
  function typeLoop() {
    for (const g of segs.values()) {
      const rTarget = g.rRaw.length;
      if (g.rShown < rTarget) {
        g.rShown = Math.min(rTarget, g.rShown + Math.max(2, Math.ceil((rTarget - g.rShown) / 10)));
      }
      if (g.rShown > 0) {
        g.think.style.display = "";
        g.thinkTxt.textContent = g.rRaw.slice(Math.max(0, g.rShown - 900), g.rShown);
        g.thinkTxt.classList.toggle("long", g.thinkTxt.scrollHeight > g.thinkTxt.clientHeight + 2);
        g.thinkTxt.scrollTop = g.thinkTxt.scrollHeight;
      }
      const reason = partialStr(g.cRaw, "reason") ?? "";
      if (g.aShown < reason.length) g.aShown = Math.min(reason.length, g.aShown + Math.max(1, Math.ceil((reason.length - g.aShown) / 14)));
      const shown = reason.slice(0, g.aShown);
      const live = !g.done || g.aShown < reason.length;
      const caret = live && g === liveSeg ? '<span class="caret"></span>' : "";
      const html = esc(shown) + caret;
      if (g.ana.__h !== html) { g.ana.innerHTML = html; g.ana.__h = html; }
      const sig = g.cRaw.length;
      if (sig !== g.chipSig) { g.chipSig = sig; const ch = chipsHtml(g.cRaw, g.phase); if (g.chips.__h !== ch) { g.chips.innerHTML = ch; g.chips.__h = ch; } }
    }
    if (streamAtBottom) pane.scrollTop = pane.scrollHeight;
    requestAnimationFrame(typeLoop);
  }
  requestAnimationFrame(typeLoop);

  function setLive(on) { $("streamBox").classList.toggle("live", on); }

  function connectStream() {
    stream?.close();
    const es = stream = new EventSource("/api/stream");
    const on = (type, handler) => es.addEventListener(type, e => {
      if (stream === es) handler(e);
    });
    on("snapshot", e => {
      const d = JSON.parse(e.data);
      pane.querySelectorAll(".seg").forEach(x => x.remove()); segs.clear();
      for (const x of d.log) if (!segs.has(x.id)) makeSeg(x, true);
      const cur = d.cur;
      if (cur && cur.id && !segs.has(cur.id) && (cur.reasoning || cur.content || !cur.done)) { liveSeg = makeSeg(cur, true); }
      setLive(!!(cur && !cur.done));
    });
    on("start", e => {
      const d = JSON.parse(e.data);
      if (d.done && !d.reasoning && !d.content) return;   // 切换时的空段，不显示
      liveSeg = segs.get(d.id) || makeSeg(d, false);
      setLive(!d.done);
    });
    on("delta", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (!g) return;
      feedSeg(g, d.reasoning || "", d.content || "");
      setLive(true);
    });
    on("end", e => {
      const d = JSON.parse(e.data);
      const g = segs.get(d.id); if (g) g.done = true;
      setLive(false);
    });
    es.onerror = () => {
      if (stream !== es) return;
      setLive(false);
      if (activeId) loadState();
    };
  }

  function renderPosition(s) {
    const p = s.position, o = s.pending;
    $("posDot").classList.toggle("on", !!(p || o));
    let h;
    if (p) {
      const R = p.float_R ?? 0;
      const lo = Math.min(p.sl, p.tp2, p.entry), hi = Math.max(p.sl, p.tp2, p.entry);
      const pos = v => ((v - lo) / ((hi - lo) || 1) * 100).toFixed(1);
      const buy = p.side === "buy";
      h = `<div class="card"><div class="card-h"><span class="card-t">POSITION · 模拟持仓</span>
        <span class="badge ${buy ? "b-buy" : "b-sell"}">${buy ? "多单" : "空单"}${s.tentative_fill ? " · 已成交(收盘确认)" : ""}</span></div>
        <div class="muted small">浮动盈亏</div>
        <div class="bigR" style="color:${R >= 0 ? C.up : C.down}">${R >= 0 ? "+" : ""}${R.toFixed(2)} R</div>
        <div class="bar-track" style="background:linear-gradient(90deg, ${buy ? "rgba(255,92,122,.5), rgba(255,255,255,.06) 40%, rgba(46,230,182,.5)" : "rgba(46,230,182,.5), rgba(255,255,255,.06) 60%, rgba(255,92,122,.5)"})">
          <span class="bar-mark" style="left:${pos(s.price)}%"></span>
          <span class="bar-lbl" style="left:${pos(p.sl)}%;color:${C.sl}">SL</span>
          <span class="bar-lbl" style="left:${pos(p.entry)}%;color:${C.entry}">入场</span>
          <span class="bar-lbl" style="left:${pos(p.tp1)}%;color:${C.tp}">TP1</span>
          <span class="bar-lbl" style="left:${pos(p.tp2)}%;color:${C.tp}">TP2</span></div>
        <div class="kv"><div><span>入场</span><b class="c-entry">${fx(p.entry)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(p.sl)}</b></div>
        <div><span>TP1</span><b class="c-tp">${fx(p.tp1)}</b></div>
        <div><span>TP2</span><b class="c-tp">${fx(p.tp2)}</b></div>
        <div><span>每 R 风险</span><b>${fx(p.risk)}</b></div>
        <div><span>半仓</span><b>${p.half_closed ? "TP1 已平一半" : "未平"}</b></div>
        ${(o && o.side !== p.side && o.entry) ? `<div><span>反向平仓</span><b class="c-sl">${fx(o.entry)} (${o.kind === "stop" ? "突破" : "限价"})</b></div>` : ""}</div>
        <div class="muted small">止盈止损及反向平仓触价即实时结算（不等收盘）；TP1 平一半，剩半仓用原止损扛到 TP2。</div></div>`;
    } else if (o) {
      const dist = s.price != null ? (o.entry - s.price) : null;
      h = `<div class="card"><div class="card-h"><span class="card-t">ORDER · 挂单中</span>
        <span class="badge ${o.side === "buy" ? "b-buy" : "b-sell"}">${o.kind === "stop" ? "突破单" : "限价单"} · ${o.side === "buy" ? "多" : "空"}</span></div>
        <div class="kv"><div><span>挂单价</span><b class="c-entry">${fx(o.entry)}</b></div>
        <div><span>距现价</span><b>${dist == null ? "—" : (dist >= 0 ? "+" : "") + dist.toFixed(2)}</b></div>
        <div><span>止损</span><b class="c-sl">${fx(o.sl)}</b></div>
        <div><span>TP1 / TP2</span><b class="c-tp small">${fx(o.tp1)} / ${fx(o.tp2)}</b></div></div>
        <div class="muted small">每根收盘 AI 可以撤单或改价。</div></div>`;
    } else {
      h = `<div class="card"><div class="empty">空仓 · 没有挂单</div></div>`;
    }
    let box = $("posSimHost");
    if (!box) {
      $("tab-position").innerHTML = `<div id="posSimHost"></div><div id="paperExecHost"></div><div id="mt5ExecHost"></div>`;
      box = $("posSimHost");
      renderPaperPanel();
      renderMt5Panel();
      loadPaperState();
      loadMt5Status();
    }
    box.innerHTML = h;
    renderPaperPanel();
    renderMt5Panel();
  }

  /* ---------------- 虚拟盘（模拟资金账户） ---------------- */
  let PAPERS = null, paperBusy = false, paperCfgOpen = false;
  async function loadPaperState(silent = true) {
    try {
      const r = await fetch("/api/paper/state", { cache: "no-store" });
      if (!r.ok) return;
      PAPERS = await r.json();
      renderPaperPanel();
    } catch {
      if (!silent) toast("读取虚拟盘状态失败");
    }
  }

  function paperSparkline(curve) {
    if (!Array.isArray(curve) || curve.length < 2) return "";
    const vals = curve.map(p => Number(p.equity));
    const min = Math.min(...vals), max = Math.max(...vals);
    const span = (max - min) || 1;
    const w = 300, h = 40, pad = 4;
    const pts = vals.map((v, i) => {
      const x = pad + (i / (vals.length - 1)) * (w - pad * 2);
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(" ");
    const up = vals[vals.length - 1] >= vals[0];
    const col = up ? "#2ee6b6" : "#ff5c7a";
    return `<svg class="paper-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
      <polyline fill="none" stroke="${col}" stroke-width="1.8" points="${pts}" />
    </svg>`;
  }

  function renderPaperPanel() {
    const host = $("paperExecHost");
    if (!host) return;
    if (!PAPERS) {
      host.innerHTML = `<div class="card mt5-card"><div class="card-h"><span class="card-t">PAPER · 虚拟盘账户</span></div>
        <div class="muted small">正在加载虚拟盘资金账户…</div></div>`;
      return;
    }
    const p = PAPERS, cfg = p.config || {};
    const ret = Number(p.total_return_pct || 0);
    const upnl = Number(p.unrealized_pnl || 0);
    const hasPending = !!(S && S.pending);
    const hasSignal = !!(S && (S.pending || S.position));

    const posHtml = (p.positions && p.positions.length)
      ? `<div class="mt5-list">${p.positions.map(x => {
          const buy = x.side === "buy";
          return `<div class="paper-pos-card">
            <div class="paper-pos-top">
              <span><b style="color:${buy ? C.up : C.down}">${buy ? "多" : "空"}</b> ${esc(x.symbol)} · ${Number(x.qty).toFixed(4)} @ ${fx(x.entry)}</span>
              <b style="color:${x.unrealized_pnl >= 0 ? C.up : C.down}">${x.unrealized_pnl >= 0 ? "+" : ""}$${x.unrealized_pnl.toFixed(2)} (${x.float_R >= 0 ? "+" : ""}${x.float_R}R)</b>
            </div>
            <div class="paper-pos-top muted small">
              <span>SL ${fx(x.sl)} · TP1 ${fx(x.tp1)} · TP2 ${fx(x.tp2)}${x.half_closed ? " · 已平半" : ""}</span>
              <span class="paper-pos-btns">
                ${!x.half_closed ? `<button type="button" class="icon-btn p-half" data-id="${esc(x.id)}">平半</button>` : ""}
                <button type="button" class="icon-btn mt5-btn-danger p-close" data-id="${esc(x.id)}">平仓</button>
              </span>
            </div>
          </div>`;
        }).join("")}</div>`
      : "";

    const ordHtml = (p.orders && p.orders.length)
      ? `<div class="mt5-list">${p.orders.map(o => `<div class="mt5-item">
          <span>${o.side === "buy" ? "多" : "空"}${o.kind === "stop" ? "突破" : "限价"} ${esc(o.symbol)} @ ${fx(o.entry)} <span class="muted">SL ${fx(o.sl)}</span></span>
          <button type="button" class="icon-btn mt5-btn-danger p-cancel" data-id="${esc(o.id)}" style="padding:2px 8px;min-height:22px;font-size:11px">撤单</button>
        </div>`).join("")}</div>`
      : "";

    const tradesHtml = (p.trades && p.trades.length)
      ? `<div class="mt5-logs">${p.trades.slice(0, 8).map(t => `<div class="mt5-log-row ${t.pnl >= 0 ? "ok" : "err"}">
          <span class="muted">${hm(t.closed_at)}</span>
          ${esc(t.symbol)} ${t.side === "buy" ? "多" : "空"} ${esc(t.reason)} ·
          <b>${t.pnl >= 0 ? "+" : ""}$${t.pnl.toFixed(2)}</b> (${t.r_multiple >= 0 ? "+" : ""}${t.r_multiple}R)
        </div>`).join("")}</div>`
      : "";

    host.innerHTML = `<div class="card mt5-card">
      <div class="card-h">
        <span class="card-t">PAPER · 虚拟盘账户</span>
        <span class="mt5-pill ${ret >= 0 ? "ok" : "off"}">${ret >= 0 ? "+" : ""}${ret.toFixed(2)}%</span>
      </div>
      <div class="paper-equity-row">
        <div><div class="muted small">虚拟净值 (Equity)</div>
          <div class="paper-equity" style="color:${ret >= 0 ? C.up : C.down}">$${Number(p.equity).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</div></div>
        <div style="text-align:right"><div class="muted small">浮动盈亏</div>
          <b class="mono" style="color:${upnl >= 0 ? C.up : C.down}">${upnl >= 0 ? "+" : ""}$${upnl.toFixed(2)}</b></div>
      </div>
      ${paperSparkline(p.equity_curve)}
      <div class="kv">
        <div><span>可用余额</span><b>$${p.balance.toFixed(2)}</b></div>
        <div><span>已用保证金</span><b>$${p.margin_used.toFixed(2)} (${cfg.leverage}x)</b></div>
        <div><span>胜率 / 笔数</span><b>${p.win_rate}% (${p.wins}胜/${p.losses}负)</b></div>
        <div><span>最大回撤</span><b style="color:${p.max_drawdown_pct > 5 ? C.down : "inherit"}">-${p.max_drawdown_pct}%</b></div>
      </div>
      <div class="set-row" style="margin-top:6px"><label for="paperAutoSync">AI 自动同步虚拟盘跟单</label>
        <label class="switch"><input type="checkbox" id="paperAutoSync" ${cfg.auto_sync ? "checked" : ""}><span class="slider"></span></label></div>
      ${posHtml}
      ${ordHtml}
      <div class="mt5-actions">
        ${hasPending ? `<button type="button" class="icon-btn mt5-btn-primary" id="paperFollowPending" ${paperBusy ? "disabled" : ""}>按 AI 挂单入虚拟盘</button>` : ""}
        ${hasSignal ? `<button type="button" class="icon-btn mt5-btn-primary" id="paperFollowMarket" ${paperBusy ? "disabled" : ""}>按现价虚拟跟单</button>` : ""}
        <button type="button" class="icon-btn" id="paperManualBuy" ${paperBusy ? "disabled" : ""}>模拟做多</button>
        <button type="button" class="icon-btn" id="paperManualSell" ${paperBusy ? "disabled" : ""}>模拟做空</button>
        <button type="button" class="icon-btn" id="paperToggleCfg">${paperCfgOpen ? "收起设置" : "资金设置"}</button>
      </div>
      <div id="paperCfgPane" ${paperCfgOpen ? "" : "hidden"}>
        <div class="paper-cfg-grid">
          <label>初始资金 (USD)<input class="txt" id="pInitBal" type="number" step="1000" min="100" value="${cfg.initial_balance}"></label>
          <label>杠杆倍数<input class="txt" id="pLev" type="number" step="1" min="1" max="500" value="${cfg.leverage}"></label>
          <label>仓位方式<select class="sel" id="pMode">
            <option value="risk_pct" ${cfg.sizing_mode === "risk_pct" ? "selected" : ""}>净值风险 %</option>
            <option value="risk_money" ${cfg.sizing_mode === "risk_money" ? "selected" : ""}>固定风险 $</option>
            <option value="fixed_notional" ${cfg.sizing_mode === "fixed_notional" ? "selected" : ""}>固定仓位 $</option>
          </select></label>
          <label>单笔风险 %<input class="txt" id="pRiskPct" type="number" step="0.1" min="0.1" max="20" value="${cfg.risk_pct}"></label>
          <label>手续费 (bp)<input class="txt" id="pFee" type="number" step="0.5" min="0" max="100" value="${cfg.fee_bps}"></label>
          <label>滑点 (bp)<input class="txt" id="pSlip" type="number" step="0.5" min="0" max="100" value="${cfg.slippage_bps}"></label>
        </div>
        <div class="mt5-actions">
          <button type="button" class="icon-btn mt5-btn-primary" id="paperSaveCfg">保存参数</button>
          <button type="button" class="icon-btn mt5-btn-danger" id="paperResetBtn">重置虚拟账户</button>
        </div>
      </div>
      ${tradesHtml}
    </div>`;

    $("paperAutoSync").onchange = async () => {
      const r = await (await fetch("/api/paper/config", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ auto_sync: $("paperAutoSync").checked }),
      })).json();
      if (r.state) { PAPERS = r.state; renderPaperPanel(); }
      toast($("paperAutoSync").checked ? "已开启 AI 自动同步虚拟盘" : "已关闭虚拟盘自动跟单");
    };
    $("paperToggleCfg").onclick = () => { paperCfgOpen = !paperCfgOpen; renderPaperPanel(); };
    if ($("paperFollowPending")) $("paperFollowPending").onclick = () => runPaperOrder({ action: "place_pending" });
    if ($("paperFollowMarket")) $("paperFollowMarket").onclick = () => runPaperOrder({ action: "place_market" });
    $("paperManualBuy").onclick = () => runPaperOrder({ action: "manual_buy" });
    $("paperManualSell").onclick = () => runPaperOrder({ action: "manual_sell" });
    host.querySelectorAll(".p-half").forEach(b => b.onclick = () => runPaperOrder({ action: "close_position", pos_id: b.dataset.id, half_only: true }));
    host.querySelectorAll(".p-close").forEach(b => b.onclick = () => runPaperOrder({ action: "close_position", pos_id: b.dataset.id, half_only: false }));
    host.querySelectorAll(".p-cancel").forEach(b => b.onclick = () => runPaperOrder({ action: "cancel_order", order_id: b.dataset.id }));
    $("paperSaveCfg").onclick = async () => {
      const body = {
        initial_balance: parseFloat($("pInitBal").value),
        leverage: parseFloat($("pLev").value),
        sizing_mode: $("pMode").value,
        risk_pct: parseFloat($("pRiskPct").value),
        fee_bps: parseFloat($("pFee").value),
        slippage_bps: parseFloat($("pSlip").value),
      };
      const r = await (await fetch("/api/paper/config", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
      })).json();
      if (r.state) { PAPERS = r.state; renderPaperPanel(); }
      toast("虚拟盘参数已保存");
    };
    $("paperResetBtn").onclick = async () => {
      const bal = parseFloat($("pInitBal").value) || 10000;
      if (!confirm(`确定清空所有虚拟持仓、挂单和记录，并将虚拟资金重置为 $${bal}？`)) return;
      const r = await (await fetch("/api/paper/reset", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ initial_balance: bal }),
      })).json();
      if (r.state) { PAPERS = r.state; renderPaperPanel(); }
      toast(r.message || "虚拟盘已重置");
    };
  }

  async function runPaperOrder(payload) {
    if (paperBusy) return;
    paperBusy = true; renderPaperPanel();
    try {
      const r = await (await fetch("/api/paper/order", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload),
      })).json();
      if (r.state) PAPERS = r.state;
      toast(r.message || (r.ok ? "虚拟盘执行成功" : (r.error || "虚拟盘操作失败")));
    } catch { toast("虚拟盘请求失败"); }
    finally { paperBusy = false; renderPaperPanel(); }
  }

  /* ---------------- MT5 下单执行 ---------------- */
  let MT5S = null, mt5Busy = false;
  async function loadMt5Status(silent = true) {
    try {
      const r = await fetch("/api/mt5/status", { cache: "no-store" });
      if (!r.ok) return;
      MT5S = await r.json();
      renderMt5Panel();
    } catch {
      if (!silent) toast("读取 MT5 状态失败");
    }
  }

  function renderMt5Panel() {
    const host = $("mt5ExecHost");
    if (!host) return;
    if (!MT5S) {
      host.innerHTML = `<div class="card mt5-card"><div class="card-h"><span class="card-t">MT5 · 实盘/模拟盘执行</span>
        <button type="button" class="icon-btn" id="mt5RefreshBtn">连接检测</button></div>
        <div class="muted small">正在读取本机 MetaTrader 5 状态…</div></div>`;
      $("mt5RefreshBtn").onclick = () => loadMt5Status(false);
      return;
    }
    const acc = MT5S.account, cfg = MT5S.config || {};
    const pillCls = !MT5S.connected ? "off" : (acc && acc.is_real ? "real" : "ok");
    const pillTxt = !MT5S.connected ? "未连接" : `${acc.trade_mode} #${acc.login}`;
    const hasPending = !!(S && S.pending);
    const hasPos = !!(S && S.position);
    const hasSignal = hasPending || hasPos;
    const enabled = !!cfg.enabled;
    const autoTxt = enabled && cfg.auto_sync ? "自动跟单：开" : (enabled ? "半自动：开" : "总开关：关");
    const symTxt = MT5S.resolved_symbol || MT5S.mapped_base || "—";

    const accHtml = acc ? `<div class="kv">
      <div><span>MT5 品种</span><b>${esc(symTxt)}</b></div>
      <div><span>模式</span><b>${esc(autoTxt)}</b></div>
      <div><span>净值 / 余额</span><b>${acc.equity} / ${acc.balance} ${esc(acc.currency)}</b></div>
      <div><span>MT5 报价</span><b>${MT5S.tick ? `${fx(MT5S.tick.bid)} / ${fx(MT5S.tick.ask)}` : "—"}</b></div>
    </div>` : `<div class="muted small" style="margin-bottom:6px">${esc(MT5S.error || "请先在 Windows 本机打开并登录 MetaTrader 5 终端。")}</div>`;

    const ordersHtml = (MT5S.orders && MT5S.orders.length) ? `<div class="mt5-list">${MT5S.orders.map(o =>
      `<div class="mt5-item"><span>${o.side === "buy" ? "多" : "空"}${o.kind === "stop" ? "突破" : "限价"} ${o.volume}手 @ ${fx(o.price)}</span>
       <span class="muted">SL ${fx(o.sl)} / TP ${fx(o.tp)}</span></div>`).join("")}</div>` : "";

    const posHtml = (MT5S.positions && MT5S.positions.length) ? `<div class="mt5-list">${MT5S.positions.map(p =>
      `<div class="mt5-item"><span>${p.side === "buy" ? "多" : "空"} ${p.volume}手 @ ${fx(p.open_price)}</span>
       <b style="color:${p.profit >= 0 ? C.up : C.down}">${p.profit >= 0 ? "+" : ""}${p.profit}</b></div>`).join("")}</div>` : "";

    const logsHtml = (MT5S.logs && MT5S.logs.length) ? `<div class="mt5-logs">${MT5S.logs.slice(0, 8).map(l =>
      `<div class="mt5-log-row ${l.ok ? "ok" : "err"}"><span class="muted">${hm(l.time)}</span> ${l.trigger === "auto" ? "[自动] " : ""}${esc(l.message)}</div>`).join("")}</div>` : "";

    const warnHtml = (!enabled)
      ? `<div class="muted small" style="margin-top:6px">提示：请先在「设置 → MT5 交易下单」中启用总开关并配置单笔风险。</div>`
      : (!MT5S.terminal_trade_allowed && MT5S.connected)
      ? `<div class="muted small" style="margin-top:6px;color:var(--warn)">请在 MT5 顶部工具栏点击开启「算法交易」按钮。</div>`
      : "";

    host.innerHTML = `<div class="card mt5-card">
      <div class="card-h"><span class="card-t">MT5 · 跟随看盘下单</span>
        <span class="mt5-pill ${pillCls}">${esc(pillTxt)}</span></div>
      ${accHtml}
      ${ordersHtml}
      ${posHtml}
      <div class="mt5-actions">
        ${hasPending ? `<button type="button" class="icon-btn mt5-btn-primary" id="mt5PlacePending" ${(!enabled || !MT5S.connected || mt5Busy) ? "disabled" : ""}>按 AI 挂单发到 MT5</button>` : ""}
        ${hasSignal ? `<button type="button" class="icon-btn mt5-btn-primary" id="mt5PlaceMarket" ${(!enabled || !MT5S.connected || mt5Busy) ? "disabled" : ""}>按现价市价跟单</button>` : ""}
        ${hasPos && MT5S.positions && MT5S.positions.length ? `<button type="button" class="icon-btn" id="mt5SyncSlTp" ${(!enabled || mt5Busy) ? "disabled" : ""}>同步 SL/TP</button>` : ""}
        ${MT5S.orders && MT5S.orders.length ? `<button type="button" class="icon-btn mt5-btn-danger" id="mt5CancelOrders" ${(!enabled || mt5Busy) ? "disabled" : ""}>撤回挂单</button>` : ""}
        ${MT5S.positions && MT5S.positions.length ? `<button type="button" class="icon-btn mt5-btn-danger" id="mt5ClosePos" ${(!enabled || mt5Busy) ? "disabled" : ""}>一键平仓</button>` : ""}
        <button type="button" class="icon-btn" id="mt5RefreshBtn" ${mt5Busy ? "disabled" : ""}>刷新</button>
      </div>
      ${warnHtml}
      ${logsHtml}
    </div>`;

    $("mt5RefreshBtn").onclick = () => loadMt5Status(false);
    if ($("mt5PlacePending")) $("mt5PlacePending").onclick = () => openMt5Preview("place_pending");
    if ($("mt5PlaceMarket")) $("mt5PlaceMarket").onclick = () => openMt5Preview("place_market");
    if ($("mt5SyncSlTp")) $("mt5SyncSlTp").onclick = () => runMt5Action("sync_sltp");
    if ($("mt5CancelOrders")) $("mt5CancelOrders").onclick = () => { if (confirm("确定撤销当前品种由本工具提交的 MT5 挂单？")) runMt5Action("cancel_orders"); };
    if ($("mt5ClosePos")) $("mt5ClosePos").onclick = () => { if (confirm("确定平掉当前品种由本工具开启的全部 MT5 持仓？")) runMt5Action("close_positions"); };
  }

  async function openMt5Preview(action) {
    if (mt5Busy) return;
    mt5Busy = true; renderMt5Panel();
    try {
      const resp = await fetch("/api/mt5/preview", { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
      const p = await resp.json();
      if (!p.ok) { toast(p.error || "无法预览下单参数"); return; }
      const isMarket = action === "place_market";
      const entryShow = isMarket ? (p.side === "buy" ? p.ask : p.bid) : p.entry;
      const legsText = (p.legs || []).map(l => `${l.tag}: ${l.lots} 手 (${l.tp_field === "tp2" ? p.tp2 : p.tp1})`).join(" + ");
      $("mt5PreviewTitle").textContent = isMarket ? "确认市价发单到 MT5" : "确认按 AI 挂单发到 MT5";
      $("mt5PreviewBody").innerHTML = `
        <div><span>账户类型</span><b>${esc(p.account_mode)}</b></div>
        <div><span>MT5 品种</span><b>${esc(p.symbol)}</b></div>
        <div><span>方向 / 方式</span><b>${p.side === "buy" ? "做多" : "做空"} · ${isMarket ? "市价" : (p.kind === "stop" ? "突破挂单" : "限价挂单")}</b></div>
        <div><span>入场参考价</span><b>${fx(entryShow)}</b></div>
        <div><span>止损 SL</span><b class="c-sl">${fx(p.sl)}</b></div>
        <div><span>止盈 TP1 / TP2</span><b class="c-tp">${fx(p.tp1)} / ${fx(p.tp2)}</b></div>
        <div><span>计算总手数</span><b>${p.lots} 手</b></div>
        <div><span>预估止损风险</span><b>${p.estimated_risk == null ? "—" : `${p.estimated_risk} ${esc(p.currency)}`}</b></div>
        ${(p.harness2 && p.harness2.active) ? `<div class="mt5-preview-full"><span>Harness² 风控系数</span><b style="color:var(--accent)">${p.harness2.risk_scale}x (${esc(p.harness2.version_id)})</b></div>` : ""}
        <div class="mt5-preview-full"><span>拆单明细</span><b>${esc(legsText)}</b></div>`;
      const notes = [];
      if (p.is_real) notes.push("⚠️ 当前连接的是【实盘真钱账户】，确认后将直接发送真实订单！");
      if (p.note) notes.push(p.note);
      $("mt5PreviewWarn").textContent = notes.join(" ");
      const dlg = $("mt5PreviewDialog");
      $("mt5PreviewCancel").onclick = () => dlg.close();
      $("mt5PreviewConfirm").onclick = async () => {
        dlg.close();
        await runMt5Action(action);
      };
      dlg.showModal();
    } catch {
      toast("预览请求失败");
    } finally {
      mt5Busy = false; renderMt5Panel();
    }
  }

  async function runMt5Action(action) {
    if (mt5Busy) return;
    mt5Busy = true; renderMt5Panel();
    try {
      const resp = await fetch("/api/mt5/execute", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ action }),
      });
      const data = await resp.json();
      if (data.status) MT5S = data.status;
      toast((data.result && data.result.message) || (data.ok ? "MT5 执行成功" : (data.error || "MT5 执行失败")));
    } catch {
      toast("MT5 下单请求失败");
    } finally {
      mt5Busy = false; renderMt5Panel();
    }
  }

  function tlItem(st) {
    let time = st.settled_at ? hm(st.settled_at) : (st.t ? hm(st.kind === "decision" ? st.t + S.tf_sec : st.t) : "--:--");
    let line, detail = "";
    if (st.kind === "event") {
      line = `<span class="badge b-ev">${EVT[st.event] || st.event}</span>` +
        (st.event === "skip" ? `跳过 ${st.n} 根` : `${cycleChip(st.cycle)} 阻力 ${fx(st.upper)} · 支撑 ${fx(st.lower)}`);
      detail = st.reason ? `<div class="reason">${esc(st.reason)}</div>` : "";
    } else {
      line = actBadge(st);
      if (st.action === "filled") line += `@ ${fx(st.filled_at)}`;
      else if (st.action === "tp1_partial") line += `@ ${fx(st.exit)}${st.realized_R ? ` <span class="mono small c-tp">+${Number(st.realized_R).toFixed(2)}R</span>` : ""}`;
      else if (st.action === "auto_exit") line += `${esc(st.outcome || "")} @ ${fx(st.exit)}`;
      else if (st.reverse_exit && st.entry) line += `<span class="mono small">@ ${fx(st.entry)} · 仅平仓</span>`;
      else if (st.entry) line += `<span class="mono small">${fx(st.entry)} / SL ${fx(st.sl)}</span>`;
      else line += `<span class="muted small">${esc((st.reason || "").slice(0, 26))}</span>`;
      if (st.reason) detail = `<div class="reason">${esc(st.reason)}</div>`;
    }
    return `<div class="tl-item"><div class="tl-time">${time}</div><div><div class="tl-line">${line}</div>
      <div class="tl-detail">${detail}</div></div></div>`;
  }

  let tlSig = "";
  function renderTimeline(s) {
    const sig = JSON.stringify([s.timeline.length, s.history.length, s.episode.id]);
    if (sig === tlSig) return;
    tlSig = sig;
    let h = `<div class="tl-ep"><span>当前 · ${esc(s.episode.id || "—")}</span></div>`;
    h += s.timeline.length ? [...s.timeline].reverse().map(tlItem).join("") : `<div class="empty">还没有动作</div>`;
    for (const ep of [...s.history].reverse()) {
      const R = ep.R == null ? "—" : (ep.R >= 0 ? "+" : "") + ep.R.toFixed(2) + "R";
      h += `<div class="tl-ep"><span>${esc(ep.episode_id)} · ${esc(ep.outcome || "")}</span>
        <span style="color:${ep.R > 0 ? C.up : ep.R < 0 ? C.down : "inherit"}">${R}</span></div>`;
      h += [...ep.steps].reverse().filter(x => !(x.kind === "decision" && x.action === "hold")).map(tlItem).join("");
    }
    const box = $("tab-timeline");
    box.innerHTML = h;
    box.querySelectorAll(".tl-item").forEach(el => el.addEventListener("click", () => el.classList.toggle("open")));
  }

  function renderSummary(s) {
    const d = s.last_decision;
    if (!d) return;
    let t = `${d.settled_at ? hm(d.settled_at) : (d.t ? hm(d.t + s.tf_sec) : "")} · ${ACT[d.action] || d.action}`;
    if (d.side) t += d.side === "buy" ? " 多" : " 空";
    if (d.entry) t += ` @${fx(d.entry)}`;
    else if (d.action === "tp1_partial" && d.exit) t += ` @${fx(d.exit)}`;
    if (d.reason) t += ` · ${d.reason}`;
    $("summaryText").textContent = t;
  }

  /* ---------------- 设置页 ---------------- */
  let cfgLoaded = false, CFG = {};
  function bindCardSummary() {
    const summary = $("cardsSummary");
    let requestId = 0;
    const load = async () => {
      const id = ++requestId;
      summary.textContent = "正在读取经验卡…";
      try {
        const response = await fetch(`/api/experience-cards`, { cache: "no-store" });
        if (!response.ok) throw new Error("经验卡请求失败");
        const data = await response.json();
        if (id !== requestId || !summary.isConnected) return;
        summary.innerHTML = `<table><caption>各市场周期经验卡库存</caption><thead><tr>
          <th scope="col">市场周期</th><th scope="col">总数</th><th scope="col">正向</th><th scope="col">负向</th><th scope="col">其他</th>
          </tr></thead><tbody>${data.cycles.map(row => `<tr>
          <th scope="row">${esc(row.cycle)}</th><td>${esc(row.total)}</td><td>${esc(row.wins)}</td><td>${esc(row.losses)}</td><td>${esc(row.other)}</td></tr>`).join("")}</tbody></table>`;
      } catch {
        if (id === requestId && summary.isConnected) summary.textContent = "读取经验卡失败，请点击刷新重试。";
      }
    };
    $("refreshCards").onclick = load;
    const supportBtn = $("supportAuthor");
    if (supportBtn) supportBtn.onclick = showSupportDialog;
    load();
  }

  function showSupportDialog() {
    document.getElementById("supportMask")?.remove();
    const mask = document.createElement("div");
    mask.id = "supportMask";
    mask.className = "support-mask";
    mask.innerHTML = `
      <div class="support-dialog">
        <button type="button" class="support-close" aria-label="关闭">×</button>
        <div class="support-title">支持作者 · 获取完整经验库</div>
        <div class="support-body">
          <p>可以联系作者本人 QQ：<b>564020069</b>，也就是群管理员<b>"远程部署-咨询请付费"</b>。</p>
          <p>赞助 <b class="support-price">66 元</b> 后即可获得作者本人完整经验库：里面有作者从 2000 条经验卡中严选出来的 <b>300 张经验卡</b>（每个市场周期盈利和亏损各 30 张，覆盖了行情的各种情况）。</p>
          <p>经过多次对照实验后发现，在相同行情下，使用了完整经验库的比没使用经验库的<b>胜率高 11%</b>，且<b>盈亏比更高</b>。</p>
          <p>实测：自己想跑收集到这么多经验卡的话，Token费用远远不止66元。。。</p>
        </div>
      </div>`;
    document.body.appendChild(mask);
    const close = () => mask.remove();
    mask.addEventListener("click", e => { if (e.target === mask) close(); });
    mask.querySelector(".support-close").onclick = close;
  }

  async function loadSettings(config) {
    const current = view;
    const cfg = config || await readView('/api/config');
    if (view !== current || !cfg || !matchesView(cfg)) return;
    CFG = cfg;
    const isBinance = isBinanceSource(CFG.source);
    const isFutures = CFG.source === "binance";
    const isMT5 = CFG.source === "mt5";
    const sourceHint = isFutures ? "币安合约（U 本位永续）公开行情，无需 API Key。"
      : isBinance ? "默认使用币安官方现货公共行情端点直连，无需 API Key 或代理。"
      : isMT5 ? "MT5 读取本机已登录的终端；取不到行情时不会回退到币安。"
      : "TradingView 使用匿名行情，需安装 tvDatafeed。部分品种可能延迟或不可用。";
    const symbolHint = isBinance ? `输入币安${isFutures ? "合约" : "现货"}代码（如 ${isFutures ? "XRPUSDT" : "XAUTUSDT"}）。`
      : isMT5 ? "可填 XAUUSD 自动匹配经纪商后缀；多个匹配时请填完整名称，如 XAUUSD.E。"
      : "按 交易所:品种 输入，如 OANDA:XAUUSD 或 NASDAQ:AAPL。";
    const auxDisabled = isBinance ? "" : "disabled";
    const assistSwitch = (id, name, checked, available, restriction) => available
      ? `<label class="switch"><input type="checkbox" id="${id}" aria-label="${name}" ${checked ? "checked" : ""}><span class="slider"></span></label>`
      : `<button type="button" class="switch assist-gate" id="${id}" aria-label="${name}（${restriction}）" aria-haspopup="dialog"><span class="slider" aria-hidden="true"></span></button>`;
    const sa = CFG.sources.map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
    const iv = CFG.intervals.map(x => `<option value="${x}">${x}</option>`).join("");
    const symbolOptions = CFG.presets.map(x => `<option value="${esc(x)}"></option>`).join("");
    $("tab-settings").innerHTML = `
      ${activeId ? `<div class="set-hint">当前市场：${esc(sourceNames[CFG.source] || CFG.source)} · ${esc(CFG.symbol)} · ${esc(CFG.interval)}。品种和周期设置只修改此市场。</div>` : ''}
      <div class="card"><div class="card-h"><span class="card-t">ASSIST · AI 辅助数据</span>
        <span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label>用订单流/期权数据辅助Ai判断</label>
            ${assistSwitch("setOF", "用订单流和期权数据辅助 AI 判断", CFG.orderflow, isBinance, "仅币安可用")}</div>
          <div class="set-hint">现货和合约模式都可开启。数据来自同品种的币安合约及期权接口，包括持仓量、主动买卖比、多空比和期权墙/IV。现货模式下仅作辅助参考，不改变主图行情；取不到的部分自动跳过。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>用挂单热力图/成交量分布图辅助Ai判断</label>
            ${assistSwitch("setHeatAI", "用挂单热力图和成交量分布辅助 AI 判断", CFG.heat_ai, isBinance, "仅币安可用")}</div>
          <div class="set-hint">勾选后，把挂单热力图和成交量分布变成数字发给 AI：挂单墙（含已持续多久、较前 5 分钟的变化）、现价上下 1 个 ATR 内的买卖挂单量比，以及成交量分布（POC、价值区、现价位置、高/低成交量价位）。和上面的开关各管各的；图上显不显示由下面"图上显示"管。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">SOURCE · 数据源</span></div>
        <div class="set-row"><label for="setSource">数据源</label><select class="sel source-control" id="setSource">${sa}</select></div>
        <div class="set-hint">${sourceHint}</div>
        ${isBinance ? `<div class="set-row settings-actions">
          <span class="set-label">还没有注册币安账号？</span>
          <a class="icon-btn source-control source-register" href="/static/binance-guide/index.html" target="_blank" rel="noopener noreferrer">注册币安账户</a>
        </div>` : ""}</div>

      <div class="card"><div class="card-h"><span class="card-t">MARKET · 品种与周期</span></div>
        <form class="set-row" id="symbolForm">
          <label for="setSym">品种</label>
          <input class="txt" id="setSym" list="symbolOptions" maxlength="${isBinance ? 20 : 64}" autocomplete="off" spellcheck="false" required style="flex:1;min-width:0">
          <datalist id="symbolOptions">${symbolOptions}</datalist>
          <button type="submit" class="icon-btn" id="applySymbol">应用并决策</button>
        </form>
        <div class="set-row"><label>当前周期</label><select class="sel w" id="setTf">${iv}</select></div>
        <div class="set-row"><label>大周期</label><span class="set-val" id="setHigh">${CFG.high_interval}（自动）</span></div>
        <div class="set-hint settings-footer">可选常用品种，也可手动${symbolHint}切换市场会结束当前模拟局。「应用并决策」可在等待区间时提前决策，通过校验后创建模拟挂单，后续触价才成交。暂停、跳过或本根已处理时不重复执行。</div></div>

      <div class="card experience-cards"><div class="card-h"><span class="card-t">CARDS · 经验卡库</span>
        <button type="button" class="icon-btn" id="refreshCards">刷新</button></div>
        <div id="cardsSummary" class="cards-summary" role="status">正在读取经验卡…</div>
        <button type="button" class="support-btn" id="supportAuthor">支持作者 · 获取完整经验库</button>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">MODEL · 模型</span>
        <span class="muted small">${CFG.model && CFG.model.is_custom ? "自定义" : "默认网关"}</span></div>
        <div class="set-row"><label for="setBase">API URL</label>
          <input class="txt w" id="setBase" placeholder="https://.../v1 或 http://127.0.0.1/v1" value="${esc(CFG.model ? CFG.model.base : "")}"></div>
        <div class="set-row"><label for="setPort">端口（可选）</label>
          <input class="txt w" id="setPort" type="number" min="1" max="65535" placeholder="留空或填端口，如 11434 / 8000"></div>
        <div class="set-row"><label for="setKey">API Key</label>
          <input class="txt w" id="setKey" type="password" autocomplete="off"
                 placeholder="${CFG.model && CFG.model.has_key ? esc(CFG.model.key_mask) + "（留空=不改）" : "填入你的 Key"}"></div>
        <div class="set-row" style="gap:8px">
          <label>可用模型</label>
          <button type="button" class="icon-btn mt5-btn-primary" id="fetchModelsBtn" style="flex:1;justify-content:center">获取模型列表</button>
        </div>
        <div class="set-row" id="modelSelectRow" hidden>
          <label for="setModelSelect">选择模型</label>
          <select class="sel w" id="setModelSelect"></select>
        </div>
        <div class="set-row"><label for="setModel">模型名</label>
          <input class="txt w" id="setModel" list="fetchedModelList" autocomplete="off" placeholder="点上方获取模型或手动填写" value="${esc(CFG.model ? CFG.model.model : "")}">
          <datalist id="fetchedModelList"></datalist></div>
        <div class="set-hint" id="modelFetchHint" role="status" hidden></div>
        <div class="set-row settings-actions" style="flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="openTokenGuide" aria-haspopup="dialog">获取无限分析白嫖Token功能</button>
          <span class="muted small" id="modelMsg" role="status" style="margin-left:auto"></span>
          <button class="icon-btn" id="saveModel">
            <svg viewBox="0 0 24 24"><path d="M5 13l4 4L19 7"/></svg>保存模型</button></div>
        <div class="set-hint settings-footer">填写 API 地址（及可选端口）与 Key 后，点击「获取模型列表」即可自动拉取并下拉选择可用模型。Key 仅保存在本地，保存后下次调用生效。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">RULES · 规则参数</span></div>
        <div class="settings-item">
          <div class="set-row"><label>TP1 最小盈利</label>
            <div class="stepper"><button data-f="min_tp1_atr" data-d="-0.5">−</button>
            <b id="vMinTp1">${CFG.min_tp1_atr}</b><span>ATR</span>
            <button data-f="min_tp1_atr" data-d="0.5">+</button></div></div>
          <div class="set-hint">AI 给的 TP1 不到这么多 ATR，程序打回让它重挑，最多 ${CFG.min_tp1_retry} 次。<span id="hintTp1Pts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>区间宽度</label>
            <div class="stepper"><button data-f="atr_mult" data-d="-0.25">−</button>
            <b id="vAtr">${CFG.atr_mult}</b><span>ATR</span>
            <button data-f="atr_mult" data-d="0.25">+</button></div></div>
          <div class="set-hint">支撑/阻力各上下加减这么多 ATR 形成区间带。<span id="hintZonePts" class="pts"></span></div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label>每侧发经验卡</label>
            <div class="stepper"><button data-f="cards_per_side" data-d="-5">−</button>
            <b id="vCards">${CFG.cards_per_side}</b><span>张</span>
            <button data-f="cards_per_side" data-d="5">+</button></div></div>
          <div class="set-hint">每次决策的正向、负向案例各自上限。新卡按动作相对不动的模拟净差分类，旧版 V2 仅按整局盈亏补充。</div>
        </div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上显示</span></div>
        <div class="set-row"><label>副图显示</label>
          <select class="sel w" id="setSub">
            <option value="vol">成交量</option><option value="htf">大周期 K 线</option></select></div>
        <div class="set-hint">主图下面那一格。默认成交量；也可以换成大周期（${CFG.high_interval}）K 线看大方向。只改显示，不影响 AI。</div></div>

      <div class="card"><div class="card-h"><span class="card-t">CHART · 图上叠加</span><span class="muted small">仅币安可用</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="setHeat">挂单热力图</label>
            <label class="switch"><input type="checkbox" id="setHeat" aria-describedby="setHeatHint" ${isBinance && showHeat ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setHeatHint">画在 K 线下面。青色是买单，红色是卖单，越亮挂单越多。币安不给历史挂单，从服务启动那刻起攒；只覆盖现价附近。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="setVP">成交量分布</label>
            <label class="switch"><input type="checkbox" id="setVP" aria-describedby="setVPHint" ${isBinance && showVP ? "checked" : ""} ${auxDisabled}><span class="slider"></span></label></div>
          <div class="set-hint" id="setVPHint">靠右的紫色横条，近 72 小时，按 1 分钟 K 线估算。金色虚线是 POC（成交最多的价位），亮条是 70% 价值区。</div>
        </div>
      </div>

      <details class="blk"><summary>查看最近一次发给 AI 的内容</summary>
        <div style="padding:8px"><button class="icon-btn" id="traceBtn2">
          <svg viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7"/><path d="M20 4v5h-5"/></svg>加载</button>
          <div id="traceBody" class="muted small" style="margin-top:8px">点"加载"查看</div></div>
      </details>

      <div class="card"><div class="card-h"><span class="card-t">MT5 · 交易下单（Windows）</span>
        <span class="muted small" id="mt5CfgBadge">读取中…</span></div>
        <div class="settings-item">
          <div class="set-row"><label for="mt5Enabled">启用 MT5 下单总开关</label>
            <label class="switch"><input type="checkbox" id="mt5Enabled"><span class="slider"></span></label></div>
          <div class="set-hint">开启后可在「持仓」页一键按 AI 信号发送到本机已登录的 MetaTrader 5（支持币安看盘自动映射到 MT5 品种）。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="mt5AutoSync">开启 AI 自动同步跟单</label>
            <label class="switch"><input type="checkbox" id="mt5AutoSync"><span class="slider"></span></label></div>
          <div class="set-hint">关闭=仅半自动手动点按钮下单；开启=AI 挂单、改单、撤单、改 SL/TP、半仓止盈及平仓自动同步到 MT5。</div>
        </div>
        <div class="settings-item">
          <div class="set-row"><label for="mt5AllowReal">允许实盘真钱账户下单</label>
            <label class="switch"><input type="checkbox" id="mt5AllowReal"><span class="slider"></span></label></div>
          <div class="set-hint">安全锁：模拟账户（Demo）不受此限制；若 MT5 登录的是真钱实盘账户，未勾选此项时会自动拦截。</div>
        </div>
        <div class="set-row"><label for="mt5SizingMode">仓位计算方式</label>
          <select class="sel w" id="mt5SizingMode">
            <option value="risk_pct">按账户净值风险比例 (%)</option>
            <option value="risk_money">按固定风险金额</option>
            <option value="fixed_lots">固定手数</option>
          </select></div>
        <div class="set-row" id="mt5RiskPctRow"><label for="mt5RiskPct">单笔风险比例 (%)</label>
          <input class="txt w" id="mt5RiskPct" type="number" step="0.1" min="0.05" max="20"></div>
        <div class="set-row" id="mt5RiskMoneyRow" hidden><label for="mt5RiskMoney">单笔风险金额</label>
          <input class="txt w" id="mt5RiskMoney" type="number" step="10" min="1" max="1000000"></div>
        <div class="set-row" id="mt5FixedLotsRow" hidden><label for="mt5FixedLots">固定手数 (Lots)</label>
          <input class="txt w" id="mt5FixedLots" type="number" step="0.01" min="0.01" max="100"></div>
        <div class="set-row"><label for="mt5MaxLots">单笔最大手数上限</label>
          <input class="txt w" id="mt5MaxLots" type="number" step="0.1" min="0.01" max="500"></div>
        <div class="set-row"><label for="mt5TpMode">止盈拆单模式</label>
          <select class="sel w" id="mt5TpMode">
            <option value="split">拆两笔 TP1+TP2（推荐，到 TP1 自动平半）</option>
            <option value="tp2">单笔设 TP2（自动模式到 TP1 平半）</option>
            <option value="tp1">单笔仅设 TP1</option>
          </select></div>
        <div class="set-row"><label for="mt5SymbolOv">MT5 品种覆盖</label>
          <input class="txt w" id="mt5SymbolOv" autocomplete="off" spellcheck="false" placeholder="留空自动映射（如 XAUUSDm）"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button type="button" class="icon-btn" id="mt5TestConn">检测 MT5 连接</button>
          <button type="button" class="icon-btn mt5-btn-primary" id="mt5SaveCfg">保存 MT5 设置</button>
        </div>
        <div class="set-hint" id="mt5CfgStatus" role="status" hidden></div>
      </div>

      <div class="card"><div class="card-h"><span class="card-t">飞书通知</span>
        <span class="muted small" id="feishuStatus">${CFG.feishu_configured ? "已配置" : "未配置"}</span></div>
        <div class="set-row"><label for="setFeishu">Webhook URL</label>
          <input class="txt w" id="setFeishu" type="password" autocomplete="off" spellcheck="false"
                 placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/…"></div>
        <div class="set-row settings-actions" style="justify-content:flex-end;flex-wrap:wrap;gap:8px">
          <button class="icon-btn" id="clearFeishu" ${CFG.feishu_configured ? "" : "disabled"}>关闭通知</button>
          <button class="icon-btn" id="saveFeishu">保存</button>
          <button type="button" class="icon-btn" id="testFeishu" ${CFG.feishu_configured ? "" : "disabled"}>发送测试</button></div>
        <div class="set-hint" id="feishuTestResult" role="status" hidden></div>
        <div class="set-hint settings-footer">测试使用已保存的 Webhook URL。实时模拟挂单/更新、挂单成交、修改止盈止损、半仓止盈及平仓时发送纯文本通知，不发图片。只需要飞书自定义机器人的 Webhook URL；不支持签名校验。</div></div>`;

    $("setSource").value = CFG.source; $("setSym").value = CFG.symbol; $("setTf").value = CFG.interval;
    const applyMarket = async (body) => {
      const controls = [$("setSource"), $("setSym"), $("applySymbol"), $("setTf")];
      controls.forEach(el => { el.disabled = true; });
      const r = await postCfg(body);
      if (current !== view || !controls[0].isConnected) return;
      await loadSettings(r ? r.config : CFG);
    };
    $("setSource").onchange = ({ target: select }) => {
      const source = select.value;
      if (!isBinanceSource(CFG.source) || isBinanceSource(source)) return applyMarket({ source });
      const dialog = $("leaveBinanceDialog");
      $("leaveBinanceTarget").textContent = select.selectedOptions[0].textContent;
      select.value = CFG.source; // 保留原选择，取消或 Esc 均不提交设置。
      $("keepBinance").onclick = () => dialog.close();
      $("confirmLeaveBinance").onclick = () => {
        dialog.close();
        select.value = source;
        return applyMarket({ source });
      };
      dialog.showModal();
    };
    $("symbolForm").onsubmit = (e) => {
      e.preventDefault();
      if ($("applySymbol").disabled) return;
      const input = $("setSym");
      let symbol = input.value.trim();
      if (!symbol) { toast("请输入品种代码"); input.focus(); return; }
      if (!isMT5) symbol = symbol.toUpperCase();
      input.value = symbol;
      return applyMarket({ symbol, analyze_now: true });
    };
    $("setTf").onchange = () => applyMarket({ interval: $("setTf").value });
    $("tab-settings").querySelectorAll(".stepper button").forEach(b => b.onclick = async () => {
      const f = b.dataset.f, d = parseFloat(b.dataset.d);
      const cur = Number(CFG[f]) + d;
      const r = await postCfg({ [f]: cur });
      if (r) { CFG = r.config; const el = { min_tp1_atr: "vMinTp1", atr_mult: "vAtr", cards_per_side: "vCards" }[f]; if (el) $(el).textContent = CFG[f]; }
    });
    for (const [id, key, available, target, label, message] of [
      ["setOF", "orderflow", isBinance, "binance_spot", "币安现货", "此辅助使用币安合约和期权接口，在币安现货与合约模式下均可开启。"],
      ["setHeatAI", "heat_ai", isBinance, "binance_spot", "币安现货", "挂单热力图和成交量分布需要币安订单簿与成交量数据。"],
    ]) {
      const control = $(id);
      if (available) {
        control.onchange = async () => {
          const r = await postCfg({ [key]: control.checked });
          if (r) CFG = r.config;
        };
      } else {
        control.onclick = () => {
          const dialog = $("binanceAssistDialog");
          $("binanceAssistTitle").textContent = "这项 AI 辅助功能仅支持币安";
          $("binanceAssistDesc").textContent = `${message} 请先切换数据源，再打开对应开关。`;
          const btn = $("switchToBinance");
          btn.textContent = `切换数据源到${label}`;
          btn.onclick = () => {
            dialog.close();
            return applyMarket({ source: target });
          };
          if (!dialog.open) dialog.showModal();
        };
      }
    }
    $("setSub").value = subMode;
    $("setSub").onchange = () => {
      subMode = $("setSub").value === "htf" ? "htf" : "vol";
      localStorage.setItem(displayKey("subMode"), subMode); applySubMode();
    };
    $("setHeat").onchange = () => {
      showHeat = $("setHeat").checked; localStorage.setItem(displayKey("showHeat"), showHeat ? "1" : "0"); applyHeatToggle();
    };
    $("setVP").onchange = () => {
      showVP = $("setVP").checked; localStorage.setItem(displayKey("showVP"), showVP ? "1" : "0"); applyHeatToggle();
    };
    $("openTokenGuide").onclick = () => $("tokenGuideDialog").showModal();
    const combineBasePort = () => {
      let base = $("setBase").value.trim();
      const port = $("setPort").value.trim();
      if (!base || !port) return base;
      try {
        const raw = base.includes("://") ? base : ((/^(localhost|127\.|0\.0\.0\.0|192\.168\.|10\.)/i.test(base) ? "http://" : "https://") + base);
        const u = new URL(raw);
        u.port = port;
        return u.toString().replace(/\/+$/, "");
      } catch {
        return base;
      }
    };
    $("fetchModelsBtn").onclick = async () => {
      const btn = $("fetchModelsBtn"), hint = $("modelFetchHint");
      const sel = $("setModelSelect"), selRow = $("modelSelectRow"), dl = $("fetchedModelList");
      btn.disabled = true; btn.textContent = "获取中…";
      hint.hidden = false; hint.style.color = ""; hint.textContent = "正在请求接口获取可用模型列表…";
      try {
        const resp = await fetch("/api/model/list", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            base: $("setBase").value.trim(),
            port: $("setPort").value.trim(),
            key: $("setKey").value.trim(),
          }),
        });
        const r = await resp.json();
        if (!r.ok || !Array.isArray(r.models) || !r.models.length) {
          hint.style.color = "var(--down)";
          hint.textContent = r.error || "未能获取到模型列表";
          toast(r.error || "获取模型失败");
          return;
        }
        if (r.normalized_base) {
          $("setBase").value = r.normalized_base;
          $("setPort").value = "";
        }
        const cur = $("setModel").value.trim();
        sel.innerHTML = `<option value="">-- 请选择模型（共 ${r.models.length} 个） --</option>`
          + r.models.map(m => `<option value="${esc(m)}"${m === cur ? " selected" : ""}>${esc(m)}</option>`).join("");
        dl.innerHTML = r.models.map(m => `<option value="${esc(m)}"></option>`).join("");
        selRow.hidden = false;
        if (cur && !r.models.includes(cur)) {
          $("setModel").value = r.models[0];
          sel.value = r.models[0];
        } else if (!cur) {
          $("setModel").value = r.models[0];
          sel.value = r.models[0];
        }
        hint.style.color = "var(--up)";
        hint.textContent = `已获取 ${r.models.length} 个模型，选择后请点击「保存模型」。`;
        toast(`成功获取 ${r.models.length} 个模型`);
      } catch {
        hint.style.color = "var(--down)";
        hint.textContent = "获取模型列表失败，请检查本地服务与网络。";
      } finally {
        btn.disabled = false; btn.textContent = "获取模型列表";
      }
    };
    $("setModelSelect").onchange = () => {
      if ($("setModelSelect").value) $("setModel").value = $("setModelSelect").value;
    };
    $("saveModel").onclick = async () => {
      const msg = $("modelMsg"); msg.textContent = "保存中…";
      const mergedBase = combineBasePort();
      if (mergedBase && mergedBase !== $("setBase").value.trim()) {
        $("setBase").value = mergedBase;
        $("setPort").value = "";
      }
      const r = await postCfg({ model: {
        base: mergedBase,
        model: $("setModel").value.trim(),
        key: $("setKey").value,          // 留空=后端不改
      }});
      if (r) {
        CFG = r.config; $("setKey").value = "";
        const m = CFG.model || {};
        $("setKey").placeholder = m.has_key ? (m.key_mask + "（留空=不改）") : "填入你的 Key";
        msg.textContent = "已保存";
        setTimeout(() => { msg.textContent = ""; }, 2500);
      } else { msg.textContent = ""; }
    };
    const updateFeishu = async (url) => {
      const save = $("saveFeishu"), clear = $("clearFeishu"), test = $("testFeishu");
      save.disabled = clear.disabled = test.disabled = true;
      $("feishuTestResult").hidden = true;
      const r = await postCfg({ feishu_webhook_url: url });
      if (r) {
        CFG = r.config;
        $("setFeishu").value = "";
        $("feishuStatus").textContent = CFG.feishu_configured ? "已配置" : "未配置";
      }
      save.disabled = false;
      clear.disabled = test.disabled = !CFG.feishu_configured;
    };
    $("saveFeishu").onclick = () => {
      const url = $("setFeishu").value.trim();
      if (!url) { toast("请填写飞书 Webhook URL"); return; }
      updateFeishu(url);
    };
    $("clearFeishu").onclick = () => updateFeishu("");
    $("testFeishu").onclick = async () => {
      const test = $("testFeishu"), save = $("saveFeishu"), clear = $("clearFeishu");
      const status = $("feishuTestResult");
      status.hidden = false;
      if ($("setFeishu").value.trim()) {
        status.textContent = "请先保存新填入的 Webhook URL，再发送测试。";
        return;
      }
      test.disabled = save.disabled = clear.disabled = true;
      status.textContent = "正在发送测试消息…";
      try {
        const response = await fetch("/api/feishu/test", {
          method: "POST", headers: { "content-type": "application/json" }, body: "{}",
        });
        const result = await response.json();
        status.textContent = result.ok ? "测试消息已发送，请查看飞书群。" : (result.error || "发送测试失败");
      } catch {
        status.textContent = "发送测试失败，请检查服务连接。";
      } finally {
        save.disabled = false;
        clear.disabled = test.disabled = !CFG.feishu_configured;
      }
    };
    $("traceBtn2").onclick = loadTrace;
    bindCardSummary();
    bindMt5Settings();
    cfgLoaded = true;
  }

  function bindMt5Settings() {
    const syncSizingRows = () => {
      const m = $("mt5SizingMode").value;
      $("mt5RiskPctRow").hidden = m !== "risk_pct";
      $("mt5RiskMoneyRow").hidden = m !== "risk_money";
      $("mt5FixedLotsRow").hidden = m !== "fixed_lots";
    };
    const fill = (st) => {
      if (!st || !$("mt5Enabled")) return;
      MT5S = st;
      const c = st.config || {};
      $("mt5Enabled").checked = !!c.enabled;
      $("mt5AutoSync").checked = !!c.auto_sync;
      $("mt5AllowReal").checked = !!c.allow_real_account;
      $("mt5SizingMode").value = c.sizing_mode || "risk_pct";
      $("mt5RiskPct").value = c.risk_pct ?? 1.0;
      $("mt5RiskMoney").value = c.risk_money ?? 100.0;
      $("mt5FixedLots").value = c.fixed_lots ?? 0.01;
      $("mt5MaxLots").value = c.max_lots ?? 5.0;
      $("mt5TpMode").value = c.tp_mode || "split";
      $("mt5SymbolOv").value = c.symbol_override || "";
      syncSizingRows();
      const acc = st.account;
      $("mt5CfgBadge").textContent = st.connected && acc
        ? `${acc.trade_mode} #${acc.login} (${acc.equity} ${acc.currency})`
        : "未连接 MT5";
    };
    $("mt5SizingMode").onchange = syncSizingRows;
    const refresh = async (showMsg = false) => {
      const statusEl = $("mt5CfgStatus");
      if (showMsg) { statusEl.hidden = false; statusEl.textContent = "正在连接本机 MetaTrader 5…"; }
      try {
        const st = await (await fetch("/api/mt5/status", { cache: "no-store" })).json();
        fill(st);
        if (showMsg) {
          statusEl.textContent = st.connected
            ? `连接成功：${st.account.trade_mode} #${st.account.login} · 服务器 ${st.account.server} · 品种 ${st.resolved_symbol || st.mapped_base}`
            : (st.error || "未能连接到 MT5 终端");
        }
      } catch {
        if (showMsg) statusEl.textContent = "检测失败，请确认本地服务运行正常。";
      }
    };
    $("mt5TestConn").onclick = () => refresh(true);
    $("mt5SaveCfg").onclick = async () => {
      const statusEl = $("mt5CfgStatus");
      statusEl.hidden = false; statusEl.textContent = "保存中…";
      try {
        const body = {
          enabled: $("mt5Enabled").checked,
          auto_sync: $("mt5AutoSync").checked,
          allow_real_account: $("mt5AllowReal").checked,
          sizing_mode: $("mt5SizingMode").value,
          risk_pct: parseFloat($("mt5RiskPct").value),
          risk_money: parseFloat($("mt5RiskMoney").value),
          fixed_lots: parseFloat($("mt5FixedLots").value),
          max_lots: parseFloat($("mt5MaxLots").value),
          tp_mode: $("mt5TpMode").value,
          symbol_override: $("mt5SymbolOv").value.trim(),
        };
        const r = await (await fetch("/api/mt5/config", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
        })).json();
        if (!r.ok) { statusEl.textContent = r.error || "保存失败"; return; }
        fill(r.status);
        renderMt5Panel();
        statusEl.textContent = "MT5 下单设置已保存。";
        toast("已保存 MT5 下单设置");
      } catch {
        statusEl.textContent = "保存失败，请重试。";
      }
    };
    refresh(false);
  }
  async function postCfg(body) {
    if (mutating) return null;
    const current = view;
    try {
      const r = await (await fetch("/api/config", { method: "POST", headers: { "content-type": "application/json", ...marketHeaders() }, body: JSON.stringify(body) })).json();
      if (current !== view || !matchesView(r.config || {})) return null;
      if (!r.ok) { toast(r.error || "设置失败"); return null; }
      toast("已更新：" + (r.changed || []).join("、"));
      if (activeId) { loadState(); loadMarkets(); }
      return r;
    } catch { if (view === current) toast("设置失败"); return null; }
  }

  async function loadTrace() {
    $("traceBody").innerHTML = `<div class="muted small">加载中…</div>`;
    const current = view, t = await readView('/api/trace');
    if (current !== view || !$('traceBody')) return;
    if (!t || !t.user) { $("traceBody").innerHTML = `<div class="empty">还没有发给 AI 的内容</div>`; return; }
    const blk = (title, body, open) => `<details class="blk"${open ? " open" : ""}><summary>${title}（${(body || "").length} 字）</summary><pre>${esc(body || "（空）")}</pre></details>`;
    const nCards = (t.cards_text || "").split("[例").length - 1;
    const phase = { plan: "开局判周期", decide: "逐根决策", manual: "手动模拟决策" }[t.phase];
    const endLabels = { done: "收到 [DONE]", eof: "流结束，未收到 [DONE]", response: "收到非流式响应", error: "请求异常" };
    const diagnostics = Array.isArray(t.attempts) && t.attempts.length ? t.attempts.map(a => {
      const end = endLabels[a.termination] || "未知";
      const parsed = a.json_parsed ? "JSON 解析成功" : "未取得有效 JSON";
      return `第 ${a.attempt} 次：结束原因 ${a.finish_reason ?? "接口未提供"}（${end}）\n`
        + `思考 ${a.reasoning_chars} 字符 · 正文 ${a.content_chars} 字符 · ${parsed}`
        + (a.error_type ? ` · ${a.error_type}` : "");
    }).join("\n\n") : "本次调用没有诊断记录。";
    $("traceBody").innerHTML =
      `<div class="muted small" style="margin-bottom:8px">阶段：${esc(phase || "未知")}</div>` +
      blk("模型调用诊断", diagnostics, true) +
      blk("AI 原始输出", t.raw_output, true) +
      blk(`经验卡（${nCards} 张）`, t.cards_text) +
      blk("当前行情 + 持仓（user）", t.user) +
      blk("人设 + 全部参考资料（system）", t.system);
  }

  let toastTimer;
  function toast(msg) {
    const el = $("toast");
    el.textContent = msg; el.classList.add("show");
    clearTimeout(toastTimer); toastTimer = setTimeout(() => el.classList.remove("show"), 4000);
  }

  /* ---------------- 交互 ---------------- */
  $("tabs").addEventListener("click", e => {
    const b = e.target.closest(".tab"); if (!b) return;
    const tabs = [...document.querySelectorAll(".tab")];
    tabs.forEach(x => x.classList.toggle("active", x === b));
    $("tabThumb").style.transform = `translateX(${tabs.indexOf(b) * 100}%)`;
    document.querySelectorAll(".tab-page").forEach(x => x.classList.toggle("active", x.id === "tab-" + b.dataset.tab));
    if (b.dataset.tab === "settings") loadSettings();
    if (b.dataset.tab === "position") { loadPaperState(); loadMt5Status(); }
    if (b.dataset.tab === "evolve") loadHarness2();
  });

  /* ---------------- Harness² 自主学习面板 ---------------- */
  let H2S = null, h2Busy = false;
  async function loadHarness2(silent = true) {
    try {
      const r = await fetch("/api/harness2/state", { cache: "no-store" });
      if (!r.ok) return;
      H2S = await r.json();
      renderHarness2();
    } catch {
      if (!silent) toast("读取 Harness² 状态失败");
    }
  }

  function renderHarness2() {
    const box = $("tab-evolve");
    if (!box) return;
    if (!H2S) {
      box.innerHTML = `<div class="card"><div class="empty">正在读取 Harness² 自主学习库…</div></div>`;
      return;
    }
    const cfg = H2S.config || {};
    const h = H2S.active_harness || {};
    const pol = h.execution_policy || {};
    const mev = H2S.market_evidence || {};
    const tev = H2S.mt5_evidence || {};
    const prefLabel = { auto: "自适应", stop_first: "突破单优先", limit_in_range: "震荡限价" }[pol.order_preference] || "自适应";

    const guardHtml = (h.guardrails && h.guardrails.length)
      ? `<div class="h2-list">${h.guardrails.map(g => `<div class="h2-rule guard">${esc(g)}</div>`).join("")}</div>`
      : `<div class="muted small" style="margin-top:6px">暂无动态护栏（积累市场或下单结果后自动提炼）。</div>`;

    const overHtml = (h.system_overlay && h.system_overlay.length)
      ? `<div class="h2-list">${h.system_overlay.map(s => `<div class="h2-rule">${esc(s)}</div>`).join("")}</div>`
      : `<div class="muted small" style="margin-top:6px">暂无盘面补充规则。</div>`;

    const memHtml = (h.memory && h.memory.length)
      ? `<div class="h2-list">${h.memory.map(m => `<div class="h2-mem">
          <div class="h2-cue">情境：${esc(m.cue)}</div>
          <div>教训：${esc(m.lesson)}</div>
          <div class="h2-ev">证据：${esc(m.evidence)}</div>
        </div>`).join("")}</div>`
      : `<div class="muted small" style="margin-top:6px">暂无结构化反思记忆（Cue → Lesson｜Evidence）。</div>`;

    const verHtml = (H2S.versions && H2S.versions.length)
      ? `<div class="h2-list">${H2S.versions.slice(0, 8).map(v => {
          const isCur = v.version_id === h.version_id;
          return `<div class="h2-ver ${isCur ? "active" : ""}">
            <div><b class="mono">${esc(v.version_id)}</b>
              <span class="muted small"> · 风险 ${v.risk_scale}x · ${v.memory_count}条记忆</span></div>
            ${isCur ? `<span class="mt5-pill ok">生效中</span>` : `<button type="button" class="icon-btn h2-rb" data-vid="${esc(v.version_id)}">回滚</button>`}
          </div>`;
        }).join("")}</div>`
      : `<div class="muted small" style="margin-top:6px">尚未产生演进版本（当前为初始基线 v000）。</div>`;

    const refHtml = (H2S.reflections && H2S.reflections.length)
      ? `<div class="mt5-logs">${H2S.reflections.slice(0, 6).map(rf => {
          const probes = (rf.probes || []).map(p => `${p.kind}:${p.score}分`).join(" / ");
          return `<div class="mt5-log-row ${rf.adopted ? "ok" : ""}">
            <span class="muted">${rf.time ? hm(rf.time) : "--:--"}</span>
            ${rf.adopted ? `升级至 <b>${esc(rf.to_version)}</b>` : "保持基线"}
            ${probes ? `（${esc(probes)}）` : ""}
            ${rf.experience && rf.experience.lesson ? `<div class="muted small">${esc(rf.experience.lesson)}</div>` : ""}
          </div>`;
        }).join("")}</div>`
      : "";

    box.innerHTML = `
      <div class="card">
        <div class="card-h">
          <span class="card-t">HARNESS² · 递归自主学习</span>
          <span class="mt5-pill ${h.version > 0 ? "ok" : "off"}">${esc(h.version_id || "v000_baseline")}</span>
        </div>
        <div class="kv">
          <div><span>学习领域</span><b>${esc(H2S.domain || "—")}</b></div>
          <div><span>风险缩放</span><b>${pol.risk_scale ?? 1.0}x</b></div>
          <div><span>市场样本</span><b>${mev.episode_count || 0} 局 (${(mev.total_R || 0) >= 0 ? "+" : ""}${mev.total_R || 0}R)</b></div>
          <div><span>实盘/虚拟盘成交</span><b>${tev.deal_count || 0} 笔 (${(tev.net_profit || 0) >= 0 ? "+" : ""}${tev.net_profit || 0})</b></div>
          <div><span>下单偏好</span><b>${esc(prefLabel)}</b></div>
          <div><span>滑点缓冲</span><b>+${pol.extra_deviation || 0} 点</b></div>
        </div>
        <div class="mt5-actions">
          <button type="button" class="icon-btn mt5-btn-primary" id="h2EvolveBtn" ${(h2Busy || H2S.busy) ? "disabled" : ""}>${(h2Busy || H2S.busy) ? "Propose→Probe→Compose 中…" : "立即自主学习一轮"}</button>
          <button type="button" class="icon-btn" id="h2RefreshBtn" ${h2Busy ? "disabled" : ""}>刷新</button>
          ${h.version > 0 ? `<button type="button" class="icon-btn mt5-btn-danger" id="h2ResetBtn" ${h2Busy ? "disabled" : ""}>重置基线</button>` : ""}
        </div>
        <div class="set-hint" style="margin-top:6px">基于 Google Research Harness² 框架：按「提出通用/专项候选(Propose) → 真实市场与MT5成交对比验证(Probe) → 合成新版本(Compose)」双层递归演进外壳，不改模型权重。</div>
      </div>

      <div class="card">
        <div class="card-h"><span class="card-t">开关控制</span></div>
        <div class="set-row"><label for="h2Enabled">启用 Harness² 自主学习</label>
          <label class="switch"><input type="checkbox" id="h2Enabled" ${cfg.enabled ? "checked" : ""}><span class="slider"></span></label></div>
        <div class="set-row"><label for="h2AutoLearn">每局结束自动演进</label>
          <label class="switch"><input type="checkbox" id="h2AutoLearn" ${cfg.auto_learn ? "checked" : ""}><span class="slider"></span></label></div>
        <div class="set-row"><label for="h2ApplyPrompt">自动注入看盘 AI 提示词</label>
          <label class="switch"><input type="checkbox" id="h2ApplyPrompt" ${cfg.apply_to_prompt ? "checked" : ""}><span class="slider"></span></label></div>
        <div class="set-row"><label for="h2ApplyMt5">自动应用风险系数到 MT5 下单</label>
          <label class="switch"><input type="checkbox" id="h2ApplyMt5" ${cfg.apply_to_mt5 ? "checked" : ""}><span class="slider"></span></label></div>
      </div>

      <div class="card">
        <div class="card-h"><span class="card-t">当前生效护栏与策略</span></div>
        <div class="muted small">风控护栏（Guardrails）</div>
        ${guardHtml}
        <div class="muted small" style="margin-top:8px">盘面策略补充（System Overlay）</div>
        ${overHtml}
      </div>

      <div class="card">
        <div class="card-h"><span class="card-t">领域反思经验库（EXPERIENCE）</span></div>
        ${memHtml}
      </div>

      <div class="card">
        <div class="card-h"><span class="card-t">版本历史与 Propose-Probe-Compose 记录</span></div>
        ${verHtml}
        ${refHtml}
      </div>`;

    const saveH2Cfg = async () => {
      const body = {
        enabled: $("h2Enabled").checked,
        auto_learn: $("h2AutoLearn").checked,
        apply_to_prompt: $("h2ApplyPrompt").checked,
        apply_to_mt5: $("h2ApplyMt5").checked,
      };
      try {
        const r = await (await fetch("/api/harness2/config", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
        })).json();
        if (r.state) { H2S = r.state; renderHarness2(); }
        toast("已更新 Harness² 设置");
      } catch { toast("保存 Harness² 设置失败"); }
    };
    ["h2Enabled", "h2AutoLearn", "h2ApplyPrompt", "h2ApplyMt5"].forEach(id => { $(id).onchange = saveH2Cfg; });
    $("h2RefreshBtn").onclick = () => loadHarness2(false);
    $("h2EvolveBtn").onclick = async () => {
      h2Busy = true; renderHarness2();
      try {
        const r = await (await fetch("/api/harness2/evolve", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ use_llm: true }),
        })).json();
        if (r.state) H2S = r.state;
        toast(r.message || (r.ok ? "自主学习完成" : (r.error || "自主学习未完成")));
      } catch { toast("触发 Harness² 自主学习失败"); }
      finally { h2Busy = false; renderHarness2(); }
    };
    if ($("h2ResetBtn")) $("h2ResetBtn").onclick = async () => {
      if (!confirm("确定将当前品种的 Harness² 重置为初始基线 v000？历史版本文件仍会保留。")) return;
      const r = await (await fetch("/api/harness2/rollback", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ version_id: "baseline" }),
      })).json();
      if (r.state) { H2S = r.state; renderHarness2(); }
      toast(r.message || "已重置为基线");
    };
    box.querySelectorAll(".h2-rb").forEach(btn => btn.onclick = async () => {
      const vid = btn.dataset.vid;
      const r = await (await fetch("/api/harness2/rollback", {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ version_id: vid }),
      })).json();
      if (r.state) { H2S = r.state; renderHarness2(); }
      toast(r.message || `已回滚到 ${vid}`);
    });
  }
  // 顶栏下拉与设置页同步
  async function reloadIfSettings() { if ($("tab-settings").classList.contains("active")) loadSettings(); }
  $("sideBtn").onclick = () => $("main").classList.toggle("no-side");
  $("h1Btn").onclick = () => $("h1Panel").classList.toggle("folded");
  $("fitBtn").onclick = () => m15.timeScale().scrollToRealTime();
  $("aiPill").onclick = async () => {
    if (!S || mutating) return;
    const current = view;
    try {
      const res = await fetch('/api/toggle', { method: 'POST', headers: marketHeaders() });
      if (!res.ok && view === current) toast('暂停或继续失败，请确认当前市场');
      if (view === current) { loadState(); if (activeId) loadMarkets(); }
    } catch { if (view === current) toast('服务未连接'); }
  };

  loadState();
  setInterval(loadState, 1000);
  setInterval(loadBars, 2500);
  setInterval(() => {
    if ($("tab-position").classList.contains("active")) { loadPaperState(); loadMt5Status(); }
  }, 3000);
  setInterval(loadHeat, 3000);
})();
