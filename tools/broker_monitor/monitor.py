#!/usr/bin/env python3
"""
ブローカー遅延モニター (Gold / USDJPY, multi-broker)

Reads quotes from several MT5 terminals, measures how late each broker's feed
is compared with the fastest one, and raises alerts (browser sound, colour,
desktop notification) when a broker lags, freezes, widens its spread or
drifts away from the others. Display / notification / CSV logging only:
there are no order functions in this tool.

Usage:
    python monitor.py run --config config.json      # live (Windows + MT5)
    python monitor.py run --demo                    # synthetic feeds, any OS
    python monitor.py analyze "logs/metrics_*.csv"  # per-hour summary
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing import Process, Queue
from queue import Empty

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))

INSTRUMENT_DEFAULTS = {
    "GOLD": {
        "label": "ゴールド", "pip": 0.1, "digits": 2,
        "lag_warn_ms": 100, "lag_alert_ms": 200,
        "gap_warn_pips": 1.5, "gap_alert_pips": 3.0,
        "stale_warn_s": 2, "stale_alert_s": 5,
        "spread_warn_mult": 2.0, "spread_alert_mult": 3.0,
    },
    "USDJPY": {
        "label": "ドル円", "pip": 0.01, "digits": 3,
        "lag_warn_ms": 100, "lag_alert_ms": 200,
        "gap_warn_pips": 0.5, "gap_alert_pips": 1.0,
        "stale_warn_s": 3, "stale_alert_s": 8,
        "spread_warn_mult": 2.0, "spread_alert_mult": 3.0,
    },
}

DEFAULTS = {
    "poll_interval_ms": 1,
    "lag_window_sec": 10,
    "lag_step_ms": 10,
    "max_lag_ms": 1000,
    "min_corr": 0.3,
    "baseline_sec": 300,
    "ping_warn_ms": 150,
    "ping_alert_ms": 300,
    "clear_after_s": 3,
    "hold_s": 2,
    "port": 8765,
    "log_dir": "logs",
    "main_broker": None,
    "pc_beep": True,
}

OK, WARN, ALERT = 0, 1, 2


def perf_ms() -> float:
    # QueryPerformanceCounter on Windows / CLOCK_MONOTONIC on Linux: high
    # resolution and shared by every process on the machine, so receive times
    # from different terminals are comparable. time.time() can be ~15 ms
    # coarse on Windows, which is too coarse for latency.
    return time.perf_counter_ns() / 1e6


# --------------------------------------------------------------------------
# Collectors: one process per broker (the MT5 Python API binds one terminal
# per process). Messages:
#   ("tick",   broker, inst, recv_ms, bid, ask)
#   ("status", broker, ping_ms, connected)
#   ("error",  broker, inst_or_None, text)
# --------------------------------------------------------------------------
def mt5_collector(b: dict, q: Queue, poll_s: float) -> None:
    import MetaTrader5 as mt5  # Windows only

    name = b["name"]
    kw = {"path": b["terminal_path"]} if b.get("terminal_path") else {}
    if not mt5.initialize(**kw):
        q.put(("error", name, None, f"MT5を起動できません: {mt5.last_error()}"))
        return
    syms = {}
    for inst, sym in b["symbols"].items():
        if mt5.symbol_select(sym, True):
            syms[inst] = sym
        else:
            q.put(("error", name, inst, f"銘柄 {sym} が見つかりません"))
    last = {inst: None for inst in syms}
    next_status = 0.0
    try:
        while True:
            for inst, sym in syms.items():
                t = mt5.symbol_info_tick(sym)
                recv = perf_ms()
                if t is not None:
                    key = (t.time_msc, t.bid, t.ask)
                    if key != last[inst]:
                        last[inst] = key
                        q.put(("tick", name, inst, recv, t.bid, t.ask))
            now = perf_ms()
            if now >= next_status:
                ti = mt5.terminal_info()
                if ti is not None:
                    q.put(("status", name, ti.ping_last / 1000.0, bool(ti.connected)))
                next_status = now + 1000.0
            time.sleep(poll_s)
    finally:
        mt5.shutdown()


DEMO_STEP_MS = 5.0
DEMO_PATHS = {  # start, move probability per step, move sizes, digits
    "GOLD": (4200.0, 0.04, [-0.05, -0.03, -0.02, 0.02, 0.03, 0.05], 2),
    "USDJPY": (155.0, 0.02, [-0.003, -0.002, -0.001, 0.001, 0.002, 0.003], 3),
}

# A 60-second scenario so every kind of alert shows up while testing:
#   5-12s  BrokerA gold spread x3      20-35s BrokerB feed 220ms late
#   38-42s BrokerC ping spike          45-52s BrokerC gold feed frozen
DEMO_BROKERS = [
    {"name": "BrokerA", "symbols": {"GOLD": "XAUUSD", "USDJPY": "USDJPY"},
     "demo_delay_ms": 0, "demo_jitter_ms": 10, "demo_ping": 8,
     "demo_spread": {"GOLD": 0.12, "USDJPY": 0.002}, "demo_offset": {"GOLD": 0.0, "USDJPY": 0.0},
     "demo_spread_spike": "GOLD"},
    {"name": "BrokerB", "symbols": {"GOLD": "GOLD", "USDJPY": "USDJPY"},
     "demo_delay_ms": 30, "demo_jitter_ms": 20, "demo_ping": 35, "demo_lag_spike": 220,
     "demo_spread": {"GOLD": 0.20, "USDJPY": 0.003}, "demo_offset": {"GOLD": 0.05, "USDJPY": 0.001}},
    {"name": "BrokerC", "symbols": {"GOLD": "XAUUSDm", "USDJPY": "USDJPYm"},
     "demo_delay_ms": 50, "demo_jitter_ms": 15, "demo_ping": 60, "demo_ping_spike": True,
     "demo_spread": {"GOLD": 0.16, "USDJPY": 0.004}, "demo_offset": {"GOLD": -0.03, "USDJPY": 0.0},
     "demo_freeze": "GOLD"},
]


def demo_collector(b: dict, q: Queue, poll_s: float, t0: float) -> None:
    paths = {}
    for i, (inst, (start, p, steps, dg)) in enumerate(DEMO_PATHS.items()):
        rng = np.random.default_rng(1000 + i)  # same path in every process
        n = int(3 * 3600 * 1000 / DEMO_STEP_MS)
        mv = rng.random(n) < p
        paths[inst] = (start + np.cumsum(np.where(mv, rng.choice(steps, n), 0.0)), dg)
    rng = np.random.default_rng(sum(map(ord, b["name"])))
    name = b["name"]
    last_idx = {k: -1 for k in paths}
    last_px = {k: None for k in paths}
    next_status = 0.0
    while True:
        recv = perf_ms()
        el = recv - t0
        cyc = (el / 1000.0) % 60
        delay = b["demo_delay_ms"]
        if b.get("demo_lag_spike") and 20 <= cyc < 35:
            delay = b["demo_lag_spike"]
        for inst, (path, dg) in paths.items():
            if b.get("demo_freeze") == inst and 45 <= cyc < 52:
                continue
            # jitter delays arrival but never rewinds the feed
            idx = max(last_idx[inst],
                      int((el - delay - rng.random() * b["demo_jitter_ms"]) / DEMO_STEP_MS))
            if idx < 0:
                continue
            last_idx[inst] = idx
            px = round(float(path[min(idx, len(path) - 1)]) + b["demo_offset"][inst], dg)
            if px != last_px[inst]:
                last_px[inst] = px
                sp = b["demo_spread"][inst]
                if b.get("demo_spread_spike") == inst and 5 <= cyc < 12:
                    sp *= 3
                q.put(("tick", name, inst, recv, px, round(px + sp, dg)))
        if recv >= next_status:
            ping = b["demo_ping"] + rng.random() * 5
            if b.get("demo_ping_spike") and 38 <= cyc < 42:
                ping += 300
            q.put(("status", name, ping, True))
            next_status = recv + 1000.0
        time.sleep(poll_s)


# --------------------------------------------------------------------------
# Latency estimation
# --------------------------------------------------------------------------
def _grid(hist, t0, t1, step):
    if len(hist) < 2:
        return None
    ts = np.fromiter((h[0] for h in hist), float, len(hist))
    vs = np.fromiter((h[1] for h in hist), float, len(hist))
    g = np.arange(t0, t1, step)
    idx = np.clip(np.searchsorted(ts, g, side="right") - 1, 0, len(ts) - 1)
    return vs[idx]


def lead_lag(ha, hb, now, window_ms, step_ms, max_lag_ms, min_moves=15):
    """Cross-correlation of mid-price changes on a common local-time grid.
    Returns (lag_ms, corr); lag_ms > 0 means B's feed follows A's lag_ms later."""
    ga = _grid(ha, now - window_ms, now, step_ms)
    gb = _grid(hb, now - window_ms, now, step_ms)
    if ga is None or gb is None:
        return None
    ra, rb = np.diff(ga), np.diff(gb)
    if np.count_nonzero(ra) < min_moves or np.count_nonzero(rb) < min_moves:
        return None
    K = int(max_lag_ms / step_ms)
    best_k, best_c = 0, -1.0
    for k in range(-K, K + 1):
        if k >= 0:
            x, y = ra[: len(ra) - k], rb[k:]
        else:
            x, y = ra[-k:], rb[: len(rb) + k]
        den = math.sqrt(float(np.dot(x, x)) * float(np.dot(y, y)))
        if den == 0:
            continue
        c = float(np.dot(x, y)) / den
        if c > best_c:
            best_k, best_c = k, c
    return best_k * step_ms, best_c


def relative_delays(names, pair_lags):
    """pair_lags {(a, b): lag} with d_b - d_a = lag. Least-squares delay per
    broker, shifted so the fastest broker in each connected group is 0."""
    parent = {n: n for n in names}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pair_lags:
        parent[find(a)] = find(b)
    groups = {}
    for n in names:
        if any(n in p for p in pair_lags):
            groups.setdefault(find(n), []).append(n)
    out = {}
    for members in groups.values():
        ix = {n: i for i, n in enumerate(members)}
        rows, rhs = [], []
        for (a, b), lag in pair_lags.items():
            if a in ix:
                r = np.zeros(len(members))
                r[ix[b]], r[ix[a]] = 1.0, -1.0
                rows.append(r)
                rhs.append(lag)
        d = np.linalg.lstsq(np.array(rows), np.array(rhs), rcond=None)[0]
        d -= d.min()
        out.update({n: float(d[ix[n]]) for n in members})
    return out


# --------------------------------------------------------------------------
# Engine: state, metrics, alerts
# --------------------------------------------------------------------------
class Feed:
    def __init__(self, broker, inst, symbol, keep_ms, baseline_n):
        self.broker, self.inst, self.symbol = broker, inst, symbol
        self.keep_ms = keep_ms
        self.bid = self.ask = None
        self.last_recv = None
        self.hist: deque = deque()                      # (recv_ms, mid)
        self.spread_samples: deque = deque(maxlen=baseline_n)
        self.dev_samples: deque = deque(maxlen=baseline_n)
        self.lag_samples: deque = deque()               # (t, lag) for 5 min
        self.lag_ms = None
        self.spread = self.spread_base = None
        self.gap = None
        self.error = None

    def on_tick(self, recv, bid, ask):
        self.bid, self.ask, self.last_recv = bid, ask, recv
        self.hist.append((recv, (bid + ask) / 2.0))

    def trim(self, now):
        lim = now - self.keep_ms
        while self.hist and self.hist[0][0] < lim:
            self.hist.popleft()
        while self.lag_samples and self.lag_samples[0][0] < now - 300_000:
            self.lag_samples.popleft()

    def mid(self):
        return None if self.bid is None else (self.bid + self.ask) / 2.0

    def age(self, now):
        return None if self.last_recv is None else now - self.last_recv


def _median(seq):
    return float(np.median(np.fromiter(seq, float))) if len(seq) else None


class Engine:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.main = cfg.get("main_broker")
        used = []
        for b in cfg["brokers"]:
            for inst in b["symbols"]:
                if inst not in used:
                    used.append(inst)
        self.insts = {}
        for inst in used:
            fallback = {**INSTRUMENT_DEFAULTS["USDJPY"], "label": inst, "pip": 0.0001, "digits": 5}
            base = dict(INSTRUMENT_DEFAULTS.get(inst, fallback))
            base.update(cfg.get("instruments", {}).get(inst, {}))
            self.insts[inst] = base

        keep = cfg["lag_window_sec"] * 1000 + cfg["max_lag_ms"] + 1000
        self.feeds = {}
        for b in cfg["brokers"]:
            for inst, sym in b["symbols"].items():
                self.feeds[(b["name"], inst)] = Feed(b["name"], inst, sym, keep, cfg["baseline_sec"])
        self.brokers = [b["name"] for b in cfg["brokers"]]
        self.status = {n: {"ping": None, "connected": None, "error": None} for n in self.brokers}
        self.pairs = {}
        for inst in self.insts:
            names = self.names(inst)
            self.pairs[inst] = {(names[i], names[j]): {"lag": None, "corr": None}
                                for i in range(len(names)) for j in range(i + 1, len(names))}

        self.alerts: dict = {}
        self.pending: dict = {}  # noisy conditions must persist hold_s before alerting
        self.alert_seq = 0
        self.events: deque = deque(maxlen=200)
        self.snapshot = b"{}"

        os.makedirs(cfg["log_dir"], exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # utf-8-sig so Excel shows the Japanese text correctly
        self.mf = open(os.path.join(cfg["log_dir"], f"metrics_{stamp}.csv"), "w",
                       newline="", encoding="utf-8-sig")
        self.mw = csv.writer(self.mf)
        self.mw.writerow(["time", "subject", "metric", "value"])
        self.ef = open(os.path.join(cfg["log_dir"], f"events_{stamp}.csv"), "w",
                       newline="", encoding="utf-8-sig")
        self.ew = csv.writer(self.ef)
        self.ew.writerow(["time", "type", "level", "instrument", "broker", "message", "duration_s"])

    def names(self, inst):
        return [n for n in self.brokers if (n, inst) in self.feeds]

    # ---- input ----
    def handle(self, msg):
        kind = msg[0]
        if kind == "tick":
            _, name, inst, recv, bid, ask = msg
            self.feeds[(name, inst)].on_tick(recv, bid, ask)
        elif kind == "status":
            _, name, ping, connected = msg
            self.status[name]["ping"], self.status[name]["connected"] = ping, connected
        elif kind == "error":
            _, name, inst, text = msg
            if inst is None:
                self.status[name]["error"] = text
            else:
                self.feeds[(name, inst)].error = text

    # ---- once per second ----
    def compute(self, now):
        c = self.cfg
        win = c["lag_window_sec"] * 1000
        for inst, ic in self.insts.items():
            names = self.names(inst)
            feeds = {n: self.feeds[(n, inst)] for n in names}
            for f in feeds.values():
                f.trim(now)

            lags = {}
            for (a, b), p in self.pairs[inst].items():
                ll = lead_lag(feeds[a].hist, feeds[b].hist, now, win, c["lag_step_ms"], c["max_lag_ms"])
                p["lag"], p["corr"] = ll if ll else (None, None)
                if ll and ll[1] >= c["min_corr"]:
                    lags[(a, b)] = ll[0]
            rel = relative_delays(names, lags)
            for n, f in feeds.items():
                f.lag_ms = rel.get(n)
                if f.lag_ms is not None:
                    f.lag_samples.append((now, f.lag_ms))

            fresh = {n: f for n, f in feeds.items()
                     if f.mid() is not None and f.age(now) is not None and f.age(now) < 5000}
            for n, f in feeds.items():
                if n in fresh:
                    f.spread = (f.ask - f.bid) / ic["pip"]
                    f.spread_samples.append(f.spread)
                    base = _median(f.spread_samples)
                    f.spread_base = base if len(f.spread_samples) >= 30 else None
                others = [o.mid() for m, o in fresh.items() if m != n]
                if n in fresh and others:
                    dev = (f.mid() - float(np.median(others))) / ic["pip"]
                    f.dev_samples.append(dev)
                    f.gap = dev - _median(f.dev_samples) if len(f.dev_samples) >= 30 else None
                else:
                    f.gap = None
        self._alerts(now)
        self._log_metrics(now)

    def _alerts(self, now):
        c = self.cfg
        conds = []  # (key, level, inst, brokers, title, detail)

        def lvl(v, warn, alert):
            return ALERT if v >= alert else WARN if v >= warn else OK

        for inst, ic in self.insts.items():
            lab = ic["label"]
            names = self.names(inst)
            feeds = {n: self.feeds[(n, inst)] for n in names}
            for n, f in feeds.items():
                if f.error:
                    conds.append(((inst, n, "error"), ALERT, inst, [n], f"{lab}: {n} {f.error}",
                                  "設定の銘柄名（symbols）を確認してください。"))
                    continue
                if f.lag_ms is not None:
                    L = lvl(f.lag_ms, ic["lag_warn_ms"], ic["lag_alert_ms"])
                    if L:
                        conds.append(((inst, n, "lag"), L, inst, [n],
                                      f"{lab}: {n} のレートが約{f.lag_ms:.0f}ms 遅れて届いています",
                                      "一番速い会社より遅れて価格が更新されています。"
                                      "画面の価格と実際の約定価格がズレやすい状態です。"))
                age = f.age(now)
                others_live = any((o.age(now) or 1e9) < 1500 for m, o in feeds.items() if m != n)
                if age is not None and (others_live or len(feeds) == 1):
                    L = lvl(age / 1000, ic["stale_warn_s"], ic["stale_alert_s"])
                    if L:
                        conds.append(((inst, n, "stale"), L, inst, [n],
                                      f"{lab}: {n} のレートが{age / 1000:.0f}秒 止まっています",
                                      "他社は動いているのに、この会社だけ更新が止まっています。"
                                      "この間の注文は避けるのが無難です。"))
                if f.spread is not None and f.spread_base:
                    ratio = f.spread / f.spread_base
                    L = lvl(ratio, ic["spread_warn_mult"], ic["spread_alert_mult"])
                    if L:
                        conds.append(((inst, n, "spread"), L, inst, [n],
                                      f"{lab}: {n} のスプレッドが {f.spread:.1f}pips"
                                      f"（いつもの{ratio:.1f}倍）",
                                      "取引コストが高い状態です。"))
            gaps = [(abs(f.gap), n) for n, f in feeds.items() if f.gap is not None]
            if gaps:
                g, who = max(gaps)
                L = lvl(g, ic["gap_warn_pips"], ic["gap_alert_pips"])
                if L:
                    if len(feeds) == 2:
                        a, b = names
                        la, lb = feeds[a].lag_ms or 0, feeds[b].lag_ms or 0
                        brokers = [b if lb > la else a] if la != lb else [a, b]
                        who_txt = "と".join(brokers) if len(brokers) == 2 else brokers[0]
                    else:
                        brokers, who_txt = [who], who
                    conds.append(((inst, None, "gap"), L, inst, brokers,
                                  f"{lab}: {who_txt} の価格が他社とズレています（いつもより{g:.1f}pips）",
                                  "配信の遅れや不具合で、他社と違う価格が表示されています。"))

        for n, st in self.status.items():
            if st["error"]:
                conds.append(((None, n, "error"), ALERT, None, [n], f"{n}: {st['error']}",
                              "MT5のパス（terminal_path）とログイン状態を確認してください。"))
            elif st["connected"] is False:
                conds.append(((None, n, "disc"), ALERT, None, [n], f"{n}: サーバーに接続されていません",
                              "MT5の右下の接続状態を確認してください。"))
            elif st["ping"] is not None:
                L = lvl(st["ping"], c["ping_warn_ms"], c["ping_alert_ms"])
                if L:
                    conds.append(((None, n, "ping"), L, None, [n],
                                  f"{n}: サーバーの応答が遅い（ping {st['ping']:.0f}ms）",
                                  "注文がサーバーに届くまで時間がかかります。"))

        seen = set()
        active_keys = {cd[0] for cd in conds}
        for key in list(self.pending):
            if key not in active_keys:
                del self.pending[key]
        for key, level, inst, brokers, title, detail in conds:
            a = self.alerts.get(key)
            if a is None and key[2] in ("lag", "gap"):
                first_true = self.pending.setdefault(key, now)
                if now - first_true < c["hold_s"] * 1000 - 1:
                    continue
            seen.add(key)
            if a is None:
                self.alert_seq += 1
                start = self.pending.pop(key, now)
                a = {"id": self.alert_seq, "level": level, "peak": level, "inst": inst, "brokers": brokers,
                     "title": title, "detail": detail, "start": start,
                     "since": datetime.now().strftime("%H:%M:%S"), "last_true": now}
                self.alerts[key] = a
                self._event("発生", a)
                if level == ALERT:
                    self._pc_beep()
            else:
                if level > a["peak"]:  # only a new high re-alarms, not flicker
                    a["peak"] = level
                    a["level"] = level
                    a["title"] = title
                    self._event("悪化", a)
                    if level == ALERT:
                        self._pc_beep()
                a.update(level=level, title=title, detail=detail, brokers=brokers, last_true=now)
        for key, a in list(self.alerts.items()):
            if key not in seen and now - a["last_true"] >= c["clear_after_s"] * 1000:
                self._event("解消", a, duration=(a["last_true"] - a["start"]) / 1000)
                del self.alerts[key]

    def _event(self, kind, a, duration=None):
        inst_label = self.insts[a["inst"]]["label"] if a["inst"] else ""
        ev = {"time": datetime.now().strftime("%H:%M:%S"), "type": kind, "level": a["level"],
              "inst": inst_label, "brokers": a["brokers"], "title": a["title"],
              "duration": None if duration is None else round(duration, 1),
              "main": self.main in a["brokers"]}
        self.events.appendleft(ev)
        self.ew.writerow([datetime.now().isoformat(timespec="seconds"), kind,
                          ["正常", "注意", "警告"][a["level"]], inst_label, "/".join(a["brokers"]),
                          a["title"], "" if duration is None else f"{duration:.1f}"])
        self.ef.flush()
        mark = {"発生": "!!", "悪化": "!!", "解消": "ok"}[kind]
        print(f"[{ev['time']}] {mark} {kind} {a['title']}", flush=True)

    def _pc_beep(self):
        if self.cfg.get("pc_beep") and os.name == "nt":
            import winsound
            threading.Thread(target=lambda: [winsound.Beep(1000, 150) for _ in range(3)],
                             daemon=True).start()

    def _log_metrics(self, now):
        ts = datetime.now().isoformat(timespec="seconds")
        rows = []
        for (n, inst), f in self.feeds.items():
            subj = f"{inst}/{n}"
            rows += [(subj, "spread_pips", f.spread), (subj, "age_ms", f.age(now)),
                     (subj, "lag_ms", f.lag_ms), (subj, "gap_pips", f.gap)]
        for n, st in self.status.items():
            rows.append((n, "ping_ms", st["ping"]))
        for inst, pairs in self.pairs.items():
            for (a, b), p in pairs.items():
                if p["corr"] is not None and p["corr"] >= self.cfg["min_corr"]:
                    rows.append((f"{inst}/{a}-{b}", "leadlag_ms", p["lag"]))
        for subj, metric, v in rows:
            if v is not None:
                self.mw.writerow([ts, subj, metric, f"{v:.4f}"])
        self.mf.flush()

    # ---- UI snapshot (4x per second) ----
    def build_snapshot(self, now):
        def card_level(inst, n):
            ls = [a["level"] for a in self.alerts.values()
                  if n in a["brokers"] and (a["inst"] == inst or a["inst"] is None)]
            return max(ls, default=OK)

        insts = []
        for inst, ic in self.insts.items():
            cards = []
            for n in self.names(inst):
                f = self.feeds[(n, inst)]
                st = self.status[n]
                lag_max = max((v for _, v in f.lag_samples), default=None)
                cards.append({
                    "name": n, "symbol": f.symbol, "main": n == self.main,
                    "bid": f.bid, "ask": f.ask, "spread": f.spread, "spread_base": f.spread_base,
                    "lag": f.lag_ms, "lag_max5m": lag_max, "age": f.age(now), "gap": f.gap,
                    "ping": st["ping"], "connected": st["connected"],
                    "error": st["error"] or f.error, "level": card_level(inst, n)})
            insts.append({"key": inst, **{k: ic[k] for k in (
                "label", "digits", "lag_warn_ms", "lag_alert_ms")}, "brokers": cards})
        alerts = sorted(self.alerts.values(), key=lambda a: (-a["level"], a["start"]))
        snap = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "lag_step_ms": self.cfg["lag_step_ms"],
            "instruments": insts,
            "alerts": [{"id": a["id"], "level": a["level"], "title": a["title"], "detail": a["detail"],
                        "since": a["since"], "main": self.main in a["brokers"]} for a in alerts],
            "events": list(self.events)[:60],
        }
        self.snapshot = json.dumps(snap, ensure_ascii=False).encode("utf-8")

    def close(self):
        self.mf.close()
        self.ef.close()


# --------------------------------------------------------------------------
# Local web server for the dashboard
# --------------------------------------------------------------------------
def serve(engine: Engine, port: int) -> ThreadingHTTPServer:
    with open(os.path.join(HERE, "dashboard.html"), "rb") as fh:
        page = fh.read()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                body, ctype = page, "text/html; charset=utf-8"
            elif self.path.startswith("/api/state"):
                body, ctype = engine.snapshot, "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)  # this PC only
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def run(cfg: dict, demo: bool, duration: float | None, open_browser: bool) -> None:
    q: Queue = Queue()
    t0 = perf_ms()
    poll_s = cfg["poll_interval_ms"] / 1000.0
    procs = []
    for b in cfg["brokers"]:
        args = (b, q, poll_s, t0) if demo else (b, q, poll_s)
        p = Process(target=demo_collector if demo else mt5_collector, args=args, daemon=True)
        p.start()
        procs.append(p)

    engine = Engine(cfg)
    httpd = serve(engine, cfg["port"])
    url = f"http://127.0.0.1:{cfg['port']}/"
    print(f"ダッシュボード: {url}  (Ctrl+C で終了)", flush=True)
    if open_browser:
        webbrowser.open(url)

    next_snap = next_compute = 0.0
    end = None if duration is None else t0 + duration * 1000
    try:
        while True:
            try:
                msg = q.get(timeout=0.05)
                while True:
                    engine.handle(msg)
                    msg = q.get_nowait()
            except Empty:
                pass
            now = perf_ms()
            if now >= next_compute:
                engine.compute(now)
                next_compute = now + 1000
            if now >= next_snap:
                engine.build_snapshot(now)
                next_snap = now + 250
            if end is not None and now >= end:
                break
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        engine.close()
        for p in procs:
            p.terminate()


# --------------------------------------------------------------------------
# Offline analysis of metrics CSV: per-hour summary
# --------------------------------------------------------------------------
def analyze(paths: list[str]) -> None:
    files = sorted({f for p in paths for f in glob.glob(p)})
    if not files:
        print("no files matched")
        return
    groups: dict[tuple, list[float]] = {}
    for f in files:
        with open(f, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                v = float(row["value"])
                if row["metric"] == "gap_pips":
                    v = abs(v)
                groups.setdefault((row["subject"], row["metric"], row["time"][11:13]), []).append(v)
    print(f"{len(files)} file(s)")
    print(f"{'SUBJECT':<28}{'METRIC':<14}{'HOUR':>5}{'N':>7}{'MEAN':>10}{'P50':>10}{'P95':>10}{'MAX':>10}")
    for (subj, metric, hour), vs in sorted(groups.items()):
        a = np.array(vs)
        label = "|gap_pips|" if metric == "gap_pips" else metric
        print(f"{subj:<28}{label:<14}{hour:>5}{len(a):>7}{a.mean():>10.2f}"
              f"{np.percentile(a, 50):>10.2f}{np.percentile(a, 95):>10.2f}{a.max():>10.2f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="live monitor + dashboard")
    r.add_argument("--config", default="config.json")
    r.add_argument("--demo", action="store_true", help="synthetic feeds, no MT5 required")
    r.add_argument("--duration", type=float, help="stop after N seconds")
    r.add_argument("--no-browser", action="store_true")
    a = sub.add_parser("analyze", help="per-hour summary of metrics CSV")
    a.add_argument("files", nargs="+")
    args = ap.parse_args()

    if args.cmd == "analyze":
        analyze(args.files)
        return
    cfg = dict(DEFAULTS)
    if args.demo:
        cfg.update(brokers=DEMO_BROKERS, main_broker="BrokerB")
    else:
        with open(args.config, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    run(cfg, args.demo, args.duration, not args.no_browser)


if __name__ == "__main__":
    main()
