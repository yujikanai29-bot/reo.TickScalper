#!/usr/bin/env python3
"""
Multi-broker quote & latency monitor (display / logging only).

This tool only READS quotes from MT5 terminals, shows them, and writes CSV logs.
It contains no order functions and no trade signals.

Usage:
    python monitor.py run   --config config.json
    python monitor.py run   --demo                 # synthetic feeds, no MT5 needed
    python monitor.py analyze logs/metrics_*.csv
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import os
import sys
import time
from collections import deque
from datetime import datetime
from multiprocessing import Process, Queue
from queue import Empty

import numpy as np


def perf_ms() -> float:
    # QueryPerformanceCounter on Windows / CLOCK_MONOTONIC on Linux:
    # high resolution and shared by all processes on the machine, so the
    # receive times of different terminals are directly comparable.
    # (time.time() can be ~15 ms coarse on Windows, too coarse for this.)
    return time.perf_counter_ns() / 1e6


# --------------------------------------------------------------------------
# Collectors: one process per broker (the MT5 Python API binds one terminal
# per process). They push ("tick" | "status" | "error", ...) into a queue.
# --------------------------------------------------------------------------
def mt5_collector(b: dict, q: Queue, poll_s: float) -> None:
    import MetaTrader5 as mt5  # Windows only

    name, sym = b["name"], b["symbol"]
    kw = {"path": b["terminal_path"]} if b.get("terminal_path") else {}
    if not mt5.initialize(**kw):
        q.put(("error", name, f"initialize failed: {mt5.last_error()}"))
        return
    if not mt5.symbol_select(sym, True):
        q.put(("error", name, f"symbol_select({sym}) failed: {mt5.last_error()}"))
        mt5.shutdown()
        return

    last_key = None
    next_status = 0.0
    try:
        while True:
            t = mt5.symbol_info_tick(sym)
            recv = perf_ms()
            if t is not None:
                key = (t.time_msc, t.bid, t.ask)
                if key != last_key:
                    last_key = key
                    q.put(("tick", name, recv, t.time_msc, t.bid, t.ask))
            if recv >= next_status:
                ti = mt5.terminal_info()
                if ti is not None:
                    # ping_last is reported in microseconds
                    q.put(("status", name, ti.ping_last / 1000.0, bool(ti.connected)))
                next_status = recv + 1000.0
            time.sleep(poll_s)
    finally:
        mt5.shutdown()


DEMO_STEP_MS = 5.0


def demo_collector(b: dict, q: Queue, poll_s: float, t0: float) -> None:
    """Synthetic feed: every broker sees the same price path, shifted by its
    own delay + random jitter. Used to check the estimators without MT5."""
    rng_path = np.random.default_rng(12345)  # same path in every process
    n = int(2 * 3600 * 1000 / DEMO_STEP_MS)
    moves = rng_path.random(n) < 0.04
    incr = np.where(moves, rng_path.choice([-0.05, -0.03, 0.03, 0.05], n), 0.0)
    path = 2650.0 + np.cumsum(incr)

    rng = np.random.default_rng(abs(hash(b["name"])) % (2**32))
    name = b["name"]
    delay, jitter = b["demo_delay_ms"], b["demo_jitter_ms"]
    spread, off = b["demo_spread"], b["demo_offset"]
    last_px = None
    last_idx = -1
    next_status = 0.0
    while True:
        recv = perf_ms()
        el = recv - t0
        frozen = b.get("demo_freeze") and 10_000 <= (el % 30_000) < 11_500
        # jitter delays arrival but never rewinds the feed
        idx = max(last_idx, int((el - delay - rng.random() * jitter) / DEMO_STEP_MS))
        if idx >= 0 and not frozen:
            last_idx = idx
            px = round(path[min(idx, n - 1)] + off, 2)
            if px != last_px:
                last_px = px
                server_msc = int(1_700_000_000_000 + t0 + idx * DEMO_STEP_MS)
                q.put(("tick", name, recv, server_msc, px, round(px + spread, 2)))
        if recv >= next_status:
            q.put(("status", name, delay * 0.6 + rng.random() * 5, True))
            next_status = recv + 1000.0
        time.sleep(poll_s)


DEMO_BROKERS = [
    {"name": "BrokerA", "symbol": "XAUUSD", "demo_delay_ms": 0, "demo_jitter_ms": 10,
     "demo_spread": 0.12, "demo_offset": 0.0},
    {"name": "BrokerB", "symbol": "GOLD", "demo_delay_ms": 120, "demo_jitter_ms": 30,
     "demo_spread": 0.20, "demo_offset": 0.05},
    {"name": "BrokerC", "symbol": "XAUUSDm", "demo_delay_ms": 40, "demo_jitter_ms": 15,
     "demo_spread": 0.16, "demo_offset": -0.03, "demo_freeze": True},
]


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------
class BrokerState:
    def __init__(self, name: str, keep_ms: float):
        self.name = name
        self.keep_ms = keep_ms
        self.bid = self.ask = None
        self.last_recv = None
        self.ping_ms = None
        self.connected = None
        self.error = None
        self.hist: deque = deque()     # (recv_ms, mid)
        self.offsets: deque = deque()  # (recv_ms, recv_ms - server_msc)

    def on_tick(self, recv, server_msc, bid, ask):
        self.bid, self.ask, self.last_recv = bid, ask, recv
        self.hist.append((recv, (bid + ask) / 2.0))
        self.offsets.append((recv, recv - server_msc))

    def trim(self, now):
        lim = now - self.keep_ms
        while self.hist and self.hist[0][0] < lim:
            self.hist.popleft()
        while self.offsets and self.offsets[0][0] < lim:
            self.offsets.popleft()

    def mid(self):
        return None if self.bid is None else (self.bid + self.ask) / 2.0

    def tick_rate(self, now, window_ms):
        lim = now - window_ms
        return sum(1 for t, _ in self.hist if t >= lim) / (window_ms / 1000.0)

    def delay_excess(self, now, window_ms):
        """Arrival delay of each tick relative to the fastest tick in the window
        (server timestamp -> local receive). Broker clock offset and timezone
        cancel out; what remains is how much later than 'best case' ticks arrive."""
        lim = now - window_ms
        offs = np.array([o for t, o in self.offsets if t >= lim])
        if len(offs) < 5:
            return None
        ex = offs - offs.min()
        return float(np.percentile(ex, 50)), float(np.percentile(ex, 95))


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
    Returns (lag_ms, corr). lag_ms > 0: A's feed moves first, B follows lag_ms later."""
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


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------
RESET, DIM, YEL, RED, GRN = "\x1b[0m", "\x1b[2m", "\x1b[33m", "\x1b[31m", "\x1b[32m"


def _c(text, color, on):
    return f"{color}{text}{RESET}" if on else text


def _fmt(v, fmt, na="-"):
    return na if v is None else format(v, fmt)


def render(states, pairs, cfg, now, color=True) -> str:
    pip = cfg["pip_size"]
    win = cfg["window_sec"]
    out = [f"Broker Quote & Latency Monitor   {datetime.now():%Y-%m-%d %H:%M:%S}"
           f"   window {win}s   pip={pip}",
           "",
           f"{'BROKER':<12}{'BID':>11}{'ASK':>11}{'SPRD(p)':>9}{'AGE(ms)':>9}"
           f"{'PING(ms)':>10}{'TICK/s':>8}{'DELAY p50/p95(ms)':>20}"]
    for s in states.values():
        if s.error:
            out.append(f"{s.name:<12}" + _c(f"  ERROR: {s.error}", RED, color))
            continue
        spread = None if s.bid is None else (s.ask - s.bid) / pip
        age = None if s.last_recv is None else now - s.last_recv
        age_txt = f"{_fmt(age, '.0f'):>9}"
        if age is not None and age > 3000:
            age_txt = _c(age_txt, RED, color)
        elif age is not None and age > 1000:
            age_txt = _c(age_txt, YEL, color)
        dx = s.delay_excess(now, win * 1000)
        dtxt = "-" if dx is None else f"{dx[0]:.0f} / {dx[1]:.0f}"
        ping = _fmt(s.ping_ms, ".1f")
        if s.connected is False:
            ping = "DISC"
        out.append(f"{s.name:<12}{_fmt(s.bid, '.3f'):>11}{_fmt(s.ask, '.3f'):>11}"
                   f"{_fmt(spread, '.1f'):>9}{age_txt}{ping:>10}"
                   f"{s.tick_rate(now, 10_000):>8.1f}{dtxt:>20}")

    out += ["", f"{'PAIR':<22}{'MID DIFF(p)':>12}{'MAX|DIFF| (p)':>15}   {'FEED LEAD-LAG':<26}{'CORR':>6}"]
    for (a, b), p in pairs.items():
        lab = f"{a} - {b}"
        ll = p["leadlag"]
        if ll is None or ll[1] < 0.3:
            lltxt, corr = _c("insufficient data", DIM, color), "-"
            pad = 26 + (len(lltxt) - len("insufficient data"))
        else:
            lag, c = ll
            if abs(lag) < cfg["lag_step_ms"]:
                lltxt = "in sync"
            elif lag > 0:
                lltxt = f"{b} lags {a} {lag:.0f}ms"
            else:
                lltxt = f"{a} lags {b} {-lag:.0f}ms"
            pad, corr = 26, f"{c:.2f}"
        out.append(f"{lab:<22}{_fmt(p['diff'], '+.1f'):>12}{_fmt(p['maxdiff'], '.1f'):>15}"
                   f"   {lltxt:<{pad}}{corr:>6}")
    out += ["",
            _c("AGE: time since last tick at this PC   DELAY: tick arrival vs fastest arrival "
               "in window   LEAD-LAG: local receive time, includes your network path", DIM, color),
            _c("Ctrl+C to stop", DIM, color)]
    return "\n".join(out)


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------
class MetricsLog:
    def __init__(self, log_dir, log_ticks):
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.mf = open(os.path.join(log_dir, f"metrics_{stamp}.csv"), "w", newline="")
        self.mw = csv.writer(self.mf)
        self.mw.writerow(["time", "subject", "metric", "value"])
        self.tf = self.tw = None
        if log_ticks:
            self.tf = open(os.path.join(log_dir, f"ticks_{stamp}.csv"), "w", newline="")
            self.tw = csv.writer(self.tf)
            self.tw.writerow(["time", "broker", "recv_perf_ms", "server_msc", "bid", "ask"])

    def tick(self, name, recv, server_msc, bid, ask):
        if self.tw:
            self.tw.writerow([datetime.now().isoformat(timespec="milliseconds"),
                              name, f"{recv:.3f}", server_msc, bid, ask])

    def metric(self, ts, subject, metric, value):
        if value is not None:
            self.mw.writerow([ts, subject, metric, f"{value:.4f}"])

    def flush(self):
        self.mf.flush()
        if self.tf:
            self.tf.flush()

    def close(self):
        self.mf.close()
        if self.tf:
            self.tf.close()


def run(cfg: dict, demo: bool, duration: float | None, color: bool) -> None:
    brokers = cfg["brokers"]
    win_ms = cfg["window_sec"] * 1000
    keep_ms = win_ms + cfg["max_lag_ms"] + 1000
    poll_s = cfg["poll_interval_ms"] / 1000.0

    q: Queue = Queue()
    t0 = perf_ms()
    procs = []
    for b in brokers:
        args = (b, q, poll_s, t0) if demo else (b, q, poll_s)
        p = Process(target=demo_collector if demo else mt5_collector, args=args, daemon=True)
        p.start()
        procs.append(p)

    states = {b["name"]: BrokerState(b["name"], keep_ms) for b in brokers}
    names = list(states)
    pairs = {(names[i], names[j]): {"diff": None, "maxdiff": None, "leadlag": None,
                                     "diffs": deque()}
             for i in range(len(names)) for j in range(i + 1, len(names))}
    log = MetricsLog(cfg["log_dir"], cfg.get("log_ticks", False))
    pip = cfg["pip_size"]

    if os.name == "nt":
        os.system("")  # enable ANSI escape handling in the Windows console
    next_refresh = next_metrics = 0.0
    end = None if duration is None else t0 + duration * 1000
    try:
        while True:
            try:
                msg = q.get(timeout=0.05)
                while True:
                    kind, name = msg[0], msg[1]
                    if kind == "tick":
                        states[name].on_tick(*msg[2:])
                        log.tick(name, *msg[2:])
                    elif kind == "status":
                        states[name].ping_ms, states[name].connected = msg[2], msg[3]
                    elif kind == "error":
                        states[name].error = msg[2]
                    msg = q.get_nowait()
            except Empty:
                pass

            now = perf_ms()
            if now >= next_refresh:
                for s in states.values():
                    s.trim(now)
                for (a, b), p in pairs.items():
                    ma, mb = states[a].mid(), states[b].mid()
                    if ma is not None and mb is not None:
                        p["diff"] = (ma - mb) / pip
                        p["diffs"].append((now, abs(p["diff"])))
                    while p["diffs"] and p["diffs"][0][0] < now - win_ms:
                        p["diffs"].popleft()
                    p["maxdiff"] = max((d for _, d in p["diffs"]), default=None)

                if now >= next_metrics:
                    for (a, b), p in pairs.items():
                        p["leadlag"] = lead_lag(states[a].hist, states[b].hist, now, win_ms,
                                                cfg["lag_step_ms"], cfg["max_lag_ms"])
                    ts = datetime.now().isoformat(timespec="seconds")
                    for s in states.values():
                        log.metric(ts, s.name, "spread_pips",
                                   None if s.bid is None else (s.ask - s.bid) / pip)
                        log.metric(ts, s.name, "age_ms",
                                   None if s.last_recv is None else now - s.last_recv)
                        log.metric(ts, s.name, "ping_ms", s.ping_ms)
                        log.metric(ts, s.name, "ticks_per_s", s.tick_rate(now, 10_000))
                        dx = s.delay_excess(now, win_ms)
                        if dx:
                            log.metric(ts, s.name, "delay_p50_ms", dx[0])
                            log.metric(ts, s.name, "delay_p95_ms", dx[1])
                    for (a, b), p in pairs.items():
                        subj = f"{a}-{b}"
                        log.metric(ts, subj, "mid_diff_pips", p["diff"])
                        if p["leadlag"] and p["leadlag"][1] >= 0.3:
                            log.metric(ts, subj, "leadlag_ms", p["leadlag"][0])
                            log.metric(ts, subj, "leadlag_corr", p["leadlag"][1])
                    log.flush()
                    next_metrics = now + 1000

                sys.stdout.write("\x1b[H\x1b[2J" + render(states, pairs, cfg, now, color) + "\n")
                sys.stdout.flush()
                next_refresh = now + cfg["refresh_ms"]

            if end is not None and now >= end:
                break
    except KeyboardInterrupt:
        pass
    finally:
        log.close()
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
        with open(f, newline="") as fh:
            for row in csv.DictReader(fh):
                hour = row["time"][11:13]
                v = float(row["value"])
                if row["metric"] == "mid_diff_pips":
                    v = abs(v)
                groups.setdefault((row["subject"], row["metric"], hour), []).append(v)

    print(f"{len(files)} file(s)")
    print(f"{'SUBJECT':<22}{'METRIC':<16}{'HOUR':>5}{'N':>7}{'MEAN':>10}{'P50':>10}{'P95':>10}{'MAX':>10}")
    for (subj, metric, hour), vs in sorted(groups.items()):
        a = np.array(vs)
        label = "|mid_diff_pips|" if metric == "mid_diff_pips" else metric
        print(f"{subj:<22}{label:<16}{hour:>5}{len(a):>7}{a.mean():>10.2f}"
              f"{np.percentile(a, 50):>10.2f}{np.percentile(a, 95):>10.2f}{a.max():>10.2f}")


DEFAULTS = {"pip_size": 0.1, "poll_interval_ms": 1, "refresh_ms": 500, "window_sec": 60,
            "lag_step_ms": 10, "max_lag_ms": 1000, "log_dir": "logs", "log_ticks": False}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="live monitor")
    r.add_argument("--config", default="config.json")
    r.add_argument("--demo", action="store_true", help="synthetic feeds, no MT5 required")
    r.add_argument("--duration", type=float, help="stop after N seconds")
    r.add_argument("--no-color", action="store_true")
    a = sub.add_parser("analyze", help="per-hour summary of metrics CSV")
    a.add_argument("files", nargs="+")
    args = ap.parse_args()

    if args.cmd == "analyze":
        analyze(args.files)
        return
    cfg = dict(DEFAULTS)
    if args.demo:
        cfg["brokers"] = DEMO_BROKERS
    else:
        with open(args.config, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    run(cfg, args.demo, args.duration, not args.no_color)


if __name__ == "__main__":
    main()
