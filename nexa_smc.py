#!/usr/bin/env python3
"""
NEXA SMC cloud runner (Python port of the MT5 NEXA_SMC_Panel).

Runs on GitHub Actions every 15 minutes:
  1. pulls H1 / M15 / M5 candles from Twelve Data
  2. scores the last CLOSED M15 bar (trend stack, BOS, ADX, RSI, volume, session)
  3. opens a locked plan (Entry, SL, TP1-TP3) when the score qualifies
  4. tracks open plans against M5 candles
  5. sends Telegram alerts and appends to log.csv

It places no orders. Forward-test tool only.
"""
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "state.json")
LOG_FILE = os.path.join(BASE, "log.csv")
CONFIG_FILE = os.path.join(BASE, "config.json")
TD_URL = "https://api.twelvedata.com/time_series"

DEFAULTS = {
    "ema_fast": 5, "ema_mid": 9, "ema_slow": 34,
    "swing_len": 5, "swing_scan": 200,
    "adx_period": 14, "adx_min": 20.0,
    "rsi_period": 14, "rsi_ob": 75.0, "rsi_os": 25.0,
    "atr_period": 14, "vol_mult": 1.2,
    "lon_start": 7, "lon_end": 16, "ny_start": 12, "ny_end": 21,
    "session_always": False,          # true = session points always on (24/7 markets)
    "min_score": 65, "min_gap": 20,
    "adx_gate": 0,            # >0: block new plans while ADX is below this
    "rsi_buy_max": 100,       # block BUY plans when RSI is at/above this (100 = off)
    "rsi_sell_min": 0,        # block SELL plans when RSI is at/below this (0 = off)
    "fib_low": 0.5, "fib_high": 0.786,   # Fibonacci retracement band used as the buy/sell area
    "fib_min_leg_atr": 4.0,   # ignore legs smaller than this many ATRs (filters noise)
    "zones": [],              # manual watch zones, see config.json
    "dead_atr_ratio": 0.4,    # pause alerts when M15 ATR is below this fraction of its recent typical value (0 = off)
    "pivot_min_day_ratio": 0.4,  # ignore holiday/dead days when their range is below this fraction of normal
    "require_h1_align": False,   # only open plans in the direction of the H1 trend
    "min_conf_rating": "WEAK",   # WEAK / MEDIUM / STRONG: lowest confluence rating allowed to open a plan
    "shadow_plans": True,        # silently track signals blocked by the two rules above, to compare results
    "conf_tol_atr": 0.25,     # levels within this many ATRs of price count as overlapping
    "pivots_on": True,        # pivot point levels (P, R1-R3, S1-S3)
    "pivot_daily": True,      # pivots from the previous trading day's High/Low/Close
    "pivot_h1": True,         # pivots from the High/Low/Close of the last N H1 candles
    "pivot_h1_n": 200,
    "pivot_levels": ["S3", "S2", "S1", "P", "R1", "R2", "R3"],
    "pivot_touch_atr": 0.15,  # a level counts as touched when within this many ATRs
    "pivot_rearm_atr": 0.75,  # price must move this many ATRs away before it can alert again
    "pivot_day_start_utc": 0, # hour a trading day starts (gold: 22, crypto: 0)
    "fib_alerts": True,       # Telegram alert when price first enters the Fib area of a leg
    "fib_gate": False,        # True = only open plans inside the matching Fib area
    "sl_atr": 1.5, "rr": [1.0, 2.0, 3.0], "be": True,
    "cooldown_bars": 4, "stale_minutes": 30, "decimals": 2,
}


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")


def fmt(x, p):
    return f"{x:,.{p['decimals']}f}"


def dir_str(d):
    return "BULL" if d > 0 else ("BEAR" if d < 0 else "FLAT")


# ----------------------------------------------------------------------------
# data
# ----------------------------------------------------------------------------
def fetch_candles(symbol, interval, n, apikey):
    params = {
        "symbol": symbol, "interval": interval, "outputsize": n,
        "timezone": "UTC", "order": "ASC", "apikey": apikey,
    }
    r = requests.get(TD_URL, params=params, timeout=30)
    data = r.json()
    if data.get("status") == "error" or "values" not in data:
        raise RuntimeError(f"Twelve Data {symbol} {interval}: {data.get('message', data)}")
    df = pd.DataFrame(data["values"])
    df["time"] = pd.to_datetime(df["datetime"], utc=True)
    for c in ("open", "high", "low", "close"):
        df[c] = df[c].astype(float)
    if "volume" in df.columns:
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    else:
        df["volume"] = 0.0
    df = df[["time", "open", "high", "low", "close", "volume"]]
    return df.sort_values("time").reset_index(drop=True)


def closed_only(df, minutes, now):
    end = df["time"] + pd.Timedelta(minutes=minutes)
    return df[end <= pd.Timestamp(now)].reset_index(drop=True)


# ----------------------------------------------------------------------------
# indicators
# ----------------------------------------------------------------------------
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rma(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def rsi(close, n):
    d = close.diff()
    up = rma(d.clip(lower=0), n)
    dn = rma((-d).clip(lower=0), n)
    rs = up / dn.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100.0)


def atr(df, n):
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - pc).abs(),
                    (df["low"] - pc).abs()], axis=1).max(axis=1)
    return rma(tr, n)


def adx(df, n):
    up = df["high"].diff()
    dn = -df["low"].diff()
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    a = atr(df, n)
    pdi = 100 * rma(pdm, n) / a
    mdi = 100 * rma(mdm, n) / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return rma(dx.fillna(0.0), n), pdi, mdi


def trend_dir(df, p):
    if len(df) < 60:
        raise RuntimeError("not enough candles for EMA stack")
    c = df["close"]
    f = ema(c, p["ema_fast"]).iloc[-1]
    m = ema(c, p["ema_mid"]).iloc[-1]
    s = ema(c, p["ema_slow"]).iloc[-1]
    if f > m > s:
        return 1
    if f < m < s:
        return -1
    return 0


def find_swings(df, L, scan):
    """Most recent confirmed swing high / low (L bars each side)."""
    h = df["high"].values
    l = df["low"].values
    n = len(df)
    sh = sw_l = None
    lo = max(L, n - 1 - scan)
    for q in range(n - 1 - L, lo - 1, -1):
        if sh is None and all(h[q] > h[q + j] for j in range(1, L + 1)) \
                and all(h[q] >= h[q - j] for j in range(1, L + 1)):
            sh = float(h[q])
        if sw_l is None and all(l[q] < l[q + j] for j in range(1, L + 1)) \
                and all(l[q] <= l[q - j] for j in range(1, L + 1)):
            sw_l = float(l[q])
        if sh is not None and sw_l is not None:
            break
    return sh, sw_l


def find_swing_points(df, L, scan):
    """Like find_swings but also returns the bar index of each swing."""
    h = df["high"].values
    l = df["low"].values
    n = len(df)
    ih = il = None
    sh = sw_l = None
    lo = max(L, n - 1 - scan)
    for q in range(n - 1 - L, lo - 1, -1):
        if ih is None and all(h[q] > h[q + j] for j in range(1, L + 1)) \
                and all(h[q] >= h[q - j] for j in range(1, L + 1)):
            ih, sh = q, float(h[q])
        if il is None and all(l[q] < l[q + j] for j in range(1, L + 1)) \
                and all(l[q] <= l[q - j] for j in range(1, L + 1)):
            il, sw_l = q, float(l[q])
        if ih is not None and il is not None:
            break
    return ih, sh, il, sw_l


def fib_zone(c15, p, atr_v=None):
    """Fibonacci buy/sell area from the latest swing leg on M15.

    Low came first, then high  -> bullish leg -> BUY area = pullback of fib_low..fib_high
    High came first, then low  -> bearish leg -> SELL area = bounce of fib_low..fib_high
    The area is dropped when price has closed beyond the start of the leg.
    """
    ih, sh, il, sw_l = find_swing_points(c15, p["swing_len"], p["swing_scan"])
    if ih is None or il is None or sh <= sw_l:
        return None
    rng = sh - sw_l
    if atr_v and rng < p["fib_min_leg_atr"] * atr_v:
        return None
    close1 = float(c15["close"].iloc[-1])
    if il < ih:  # bullish leg: low -> high
        if close1 < sw_l:
            return None
        top = sh - p["fib_low"] * rng
        bot = sh - p["fib_high"] * rng
        side = 1
    else:        # bearish leg: high -> low
        if close1 > sh:
            return None
        bot = sw_l + p["fib_low"] * rng
        top = sw_l + p["fib_high"] * rng
        side = -1
    return {"side": side, "bot": float(bot), "top": float(top), "hi": sh, "lo": sw_l}


def fib_line(fz, p, price=None):
    if not fz:
        return "Fib: no active leg"
    name = "BUY" if fz["side"] > 0 else "SELL"
    inside = ""
    if price is not None:
        inside = " (PRICE INSIDE)" if fz["bot"] <= price <= fz["top"] else ""
    if fz["side"] > 0:   # bullish leg runs low -> high
        leg = f"{fmt(fz['lo'], p)} -> {fmt(fz['hi'], p)}"
    else:                # bearish leg runs high -> low
        leg = f"{fmt(fz['hi'], p)} -> {fmt(fz['lo'], p)}"
    return (f"Fib {name} area {fmt(fz['bot'], p)} - {fmt(fz['top'], p)}{inside}\n"
            f"Leg {leg} ({p['fib_low']}-{p['fib_high']} retrace)")


# ----------------------------------------------------------------------------
# scoring (same weights as the MT5 panel)
# ----------------------------------------------------------------------------
def evaluate(c15, c60, c5, p, now):
    bull = bear = 0
    trends = {}
    for name, df in (("H1", c60), ("M15", c15), ("M5", c5)):
        d = trend_dir(df, p)
        trends[name] = d
        if d > 0:
            bull += 10
        elif d < 0:
            bear += 10

    # structure: BOS 25, or premium/discount 10 when no BOS
    sh, sw_l = find_swings(c15, p["swing_len"], p["swing_scan"])
    close1 = float(c15["close"].iloc[-1])
    bos = 0
    zone = 0
    if sh is not None and close1 > sh:
        bos = 1
        bull += 25
    elif sw_l is not None and close1 < sw_l:
        bos = -1
        bear += 25
    elif sh is not None and sw_l is not None and sh > sw_l:
        mid = (sh + sw_l) / 2.0
        if close1 < mid:
            zone = 1
            bull += 10
        else:
            zone = -1
            bear += 10

    # ADX 15
    a, pdi, mdi = adx(c15, p["adx_period"])
    adx_v, pdi_v, mdi_v = float(a.iloc[-1]), float(pdi.iloc[-1]), float(mdi.iloc[-1])
    if adx_v >= p["adx_min"]:
        if pdi_v > mdi_v:
            bull += 15
        else:
            bear += 15

    # RSI 10
    rsi_v = float(rsi(c15["close"], p["rsi_period"]).iloc[-1])
    if 55.0 <= rsi_v <= p["rsi_ob"]:
        bull += 10
    elif p["rsi_os"] <= rsi_v <= 45.0:
        bear += 10

    atr_v = float(atr(c15, p["atr_period"]).iloc[-1])

    # volume 10 (skipped automatically when the feed has no volume)
    volx = None
    vol = c15["volume"]
    prior = vol.iloc[-21:-1]
    if len(prior) == 20 and prior.mean() > 0:
        volx = float(vol.iloc[-1] / prior.mean())
        if volx >= p["vol_mult"]:
            if c15["close"].iloc[-1] > c15["open"].iloc[-1]:
                bull += 10
            elif c15["close"].iloc[-1] < c15["open"].iloc[-1]:
                bear += 10

    # session 10 (both sides)
    h = now.hour
    lon = p["lon_start"] <= h < p["lon_end"]
    ny = p["ny_start"] <= h < p["ny_end"]
    active = p["session_always"] or lon or ny
    if lon and ny:
        sess = "LONDON/NY OVERLAP"
    elif lon:
        sess = "LONDON"
    elif ny:
        sess = "NEW YORK"
    else:
        sess = "ASIA / OFF-HOURS"
    if p["session_always"]:
        sess = "24/7 (always on)"
    if active:
        bull += 10
        bear += 10

    return {
        "bull": bull, "bear": bear, "trends": trends, "bos": bos, "zone": zone,
        "adx": adx_v, "di_plus": pdi_v > mdi_v, "rsi": rsi_v, "atr": atr_v,
        "volx": volx, "sess": sess, "close": close1,
        "fib": fib_zone(c15, p, atr_v),
    }


def decide(ev, p):
    if ev["bull"] >= p["min_score"] and ev["bull"] - ev["bear"] >= p["min_gap"]:
        return 1
    if ev["bear"] >= p["min_score"] and ev["bear"] - ev["bull"] >= p["min_gap"]:
        return -1
    return 0


def apply_filters(sig, ev, p, price):
    """Extra safety gates. Returns (signal, reason). reason is '' when nothing blocked."""
    if sig == 0:
        return 0, ""
    if p["adx_gate"] > 0 and ev["adx"] < p["adx_gate"]:
        return 0, f"ADX {ev['adx']:.1f} below {p['adx_gate']}"
    if sig > 0 and ev["rsi"] >= p["rsi_buy_max"]:
        return 0, f"RSI {ev['rsi']:.1f} too high for BUY (limit {p['rsi_buy_max']})"
    if sig < 0 and ev["rsi"] <= p["rsi_sell_min"]:
        return 0, f"RSI {ev['rsi']:.1f} too low for SELL (limit {p['rsi_sell_min']})"
    if p["fib_gate"]:
        fz = ev.get("fib")
        if not fz:
            return 0, "no Fibonacci leg"
        if fz["side"] != sig:
            return 0, "Fib area is for the opposite side"
        if not (fz["bot"] <= price <= fz["top"]):
            return 0, "price outside the Fib area"
    if p["require_h1_align"]:
        h1 = ev["trends"]["H1"]
        if h1 != sig:
            return 0, f"H1 is {dir_str(h1)} (a {'BUY' if sig > 0 else 'SELL'} needs {dir_str(sig)})"
    rank = {"WEAK": 0, "MEDIUM": 1, "STRONG": 2}
    need = rank.get(str(p["min_conf_rating"]).upper(), 0)
    if need > 0:
        conf = confluence(sig, price, ev, p, sig, sig, "")
        if rank[conf["rating"]] < need:
            return 0, f"confluence {conf['rating']} ({conf['score']}) is below {str(p['min_conf_rating']).upper()}"
    return sig, ""


NEW_RULE_PREFIXES = ("H1 ", "confluence ")   # block reasons that come from the two optional rules


def summary(ev, p):
    t = ev["trends"]
    vol = "n/a" if ev["volx"] is None else f"x{ev['volx']:.1f}"
    return (f"Bias H1:{dir_str(t['H1'])} M15:{dir_str(t['M15'])} M5:{dir_str(t['M5'])}\n"
            f"ADX {ev['adx']:.1f} RSI {ev['rsi']:.1f} ATR {fmt(ev['atr'], p)} Vol {vol}\n"
            f"{ev['sess']}\n"
            f"{fib_line(ev.get('fib'), p, ev['close'])}")


# ----------------------------------------------------------------------------
# alerts + log
# ----------------------------------------------------------------------------
def make_telegram_sender(token, chat_id):
    def send(text):
        if not token or not chat_id:
            print("[telegram skipped: missing token/chat id]\n" + text)
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            r = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=20)
            if r.status_code != 200:
                print(f"Telegram failed: {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            print(f"Telegram error: {e}")
    return send


LOG_HEADER = ["time_utc", "symbol", "event", "dir", "entry", "sl", "tp1", "tp2", "tp3",
              "bull", "bear", "detail",
              "adx", "rsi", "atr", "bias", "session",
              "fib_side", "fib_bot", "fib_top", "in_fib",
              "conf_score", "conf_rating"]


def ev_cols(ev, price=None):
    """Context columns for the log: indicators, bias, session and Fib state."""
    if not ev:
        return [""] * 9
    t = ev["trends"]
    px = ev["close"] if price is None else price
    fz = ev.get("fib")
    if fz:
        fib = ["BUY" if fz["side"] > 0 else "SELL", round(fz["bot"], 2), round(fz["top"], 2),
               "yes" if fz["bot"] <= px <= fz["top"] else "no"]
    else:
        fib = ["", "", "", ""]
    bias = f"H1:{dir_str(t['H1'])} M15:{dir_str(t['M15'])} M5:{dir_str(t['M5'])}"
    return [round(ev["adx"], 1), round(ev["rsi"], 1), round(ev["atr"], 2), bias, ev["sess"]] + fib


def ensure_log_header():
    """Create the log, or upgrade an older log to the current columns (history is kept)."""
    if not os.path.exists(LOG_FILE) or os.path.getsize(LOG_FILE) == 0:
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(LOG_HEADER)
        return
    with open(LOG_FILE, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if rows and rows[0] != LOG_HEADER:
        width = len(LOG_HEADER)
        fixed = [LOG_HEADER] + [r + [""] * (width - len(r)) for r in rows[1:] if r]
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(fixed)


def log_row(sym, event, plan, ev, detail, now, price=None, conf=None):
    ensure_log_header()
    d = "" if plan is None else ("BUY" if plan["dir"] > 0 else "SELL")
    tp = ["", "", ""] if plan is None else plan["tp"]
    if plan is not None and plan.get("ctx"):
        ctx = list(plan["ctx"])    # context captured when the plan opened
    else:
        ctx = ev_cols(ev, price) + ([conf["score"], conf["rating"]] if conf else ["", ""])
    ctx += [""] * (11 - len(ctx))  # older plans saved before the confluence columns existed
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(
            [now.strftime("%Y-%m-%d %H:%M:%S"), sym, event, d,
             "" if plan is None else plan["entry"],
             "" if plan is None else plan["sl"],
             tp[0], tp[1], tp[2],
             "" if ev is None else ev["bull"],
             "" if ev is None else ev["bear"],
             detail.replace("\n", " | ")] + ctx)


# ----------------------------------------------------------------------------
# plan handling
# ----------------------------------------------------------------------------
def floor5(ts):
    return ts.floor("5min")


def build_plan(ev, sig, price, p, now):
    risk = ev["atr"] * p["sl_atr"]
    if risk <= 0:
        return None, None
    entry = float(price)
    plan = {
        "dir": sig,
        "entry": entry,
        "sl": entry - sig * risk,
        "tp": [entry + sig * risk * r for r in p["rr"]],
        "hit": [False, False, False],
        "opened": now.isoformat(),
        "track_from": (floor5(pd.Timestamp(now)) + pd.Timedelta(minutes=5)).isoformat(),
        "score": ev["bull"] if sig > 0 else ev["bear"],
        "ctx": ev_cols(ev, entry),
    }
    conf = confluence(sig, entry, ev, p, sig, sig, "")
    plan["ctx"] = plan["ctx"] + [conf["score"], conf["rating"]]
    return plan, conf


def open_plan(sym, st, ev, sig, price, p, bar_iso, now, notify):
    plan, conf = build_plan(ev, sig, price, p, now)
    if plan is None:
        return
    entry = plan["entry"]
    st["plan"] = plan
    side = "BUY" if sig > 0 else "SELL"
    other = ev["bear"] if sig > 0 else ev["bull"]
    msg = (f"NEXA-SMC {sym} {side}\n"
           f"PLAN OPENED (score {plan['score']} vs {other})\n"
           f"Entry {fmt(entry, p)}\n"
           f"SL {fmt(plan['sl'], p)}\n"
           f"TP1 {fmt(plan['tp'][0], p)} | TP2 {fmt(plan['tp'][1], p)} | TP3 {fmt(plan['tp'][2], p)}\n"
           f"{conf['text']}\n"
           f"{summary(ev, p)}")
    notify(msg)
    log_row(sym, "PLAN OPENED", plan, ev, f"score {plan['score']}/{other}", now)


def open_shadow(sym, st, ev, sig, price, p, now, reason):
    """A plan that the optional rules blocked: tracked silently (no Telegram) so results can be compared."""
    plan, conf = build_plan(ev, sig, price, p, now)
    if plan is None:
        return
    st["shadow"] = plan
    log_row(sym, "SHADOW OPENED", plan, ev, f"blocked by: {reason}", now)


def update_plan(sym, st, d5, p, bar_iso, now, notify, key="plan", prefix=""):
    plan = st.get(key)
    if not plan:
        return
    quiet = bool(prefix)           # shadow plans never send Telegram messages
    d = plan["dir"]
    side = "BUY" if d > 0 else "SELL"
    tf = pd.Timestamp(plan["track_from"])
    rows = d5[d5["time"] >= tf]
    closed = None
    events = []
    for row in rows.itertuples():
        be = p["be"] and plan["hit"][0]
        stop = plan["entry"] if be else plan["sl"]
        # conservative: if the stop and a target share a candle, stop first
        if (d > 0 and row.low <= stop) or (d < 0 and row.high >= stop):
            closed = "BE" if be else "SL"
            break
        for k in range(3):
            if not plan["hit"][k]:
                if (d > 0 and row.high >= plan["tp"][k]) or (d < 0 and row.low <= plan["tp"][k]):
                    plan["hit"][k] = True
                    events.append(f"TP{k + 1} HIT")
        if plan["hit"][2]:
            closed = "TP3"
            break

    for e in events:
        if not quiet:
            notify(f"NEXA-SMC {sym} {side}\n{e} at {fmt(plan['tp'][int(e[2]) - 1], p)}")
        log_row(sym, prefix + e, plan, None, "", now)

    if closed:
        top = sum(1 for h in plan["hit"] if h)
        stats = st.setdefault("stats" if not quiet else "shadow_stats", {"plans": 0, "tp3": 0, "be": 0, "sl": 0})
        stats["plans"] += 1
        stats[{"TP3": "tp3", "BE": "be", "SL": "sl"}[closed]] += 1
        label = {"TP3": "ALL TP DONE (TP3)", "BE": "CLOSED at breakeven after TP1",
                 "SL": "STOPPED OUT (SL)"}[closed]
        if not quiet:
            notify(f"NEXA-SMC {sym} {side}\n{label}\nTPs hit: {top}\n"
                   f"Plans {stats['plans']} | TP3 {stats['tp3']} | BE {stats['be']} | SL {stats['sl']}")
        log_row(sym, prefix + "PLAN CLOSED", plan, None, f"{closed} (TPs hit: {top})", now)
        st[key] = None
        st["closed_bar" if not quiet else "shadow_closed_bar"] = bar_iso
        return

    # advance tracker: re-read the still-forming candle next run
    last = d5["time"].iloc[-1]
    forming = last + pd.Timedelta(minutes=5) > pd.Timestamp(now)
    plan["track_from"] = (last if forming else last + pd.Timedelta(minutes=5)).isoformat()


def confluence_text(side, ev, sig, raw_sig, blocked):
    """One line telling how a level/zone lines up with the NEXA signal (side: 1 BUY, -1 SELL, 0 none)."""
    if side == 0:
        return (f"NEXA: BUY {ev['bull']} / SELL {ev['bear']}"
                + (f" (signal {'BUY' if sig > 0 else 'SELL'})" if sig else " (no signal)"))
    sname = "BUY" if side > 0 else "SELL"
    if sig == side:
        return f"NEXA agrees: {sname} signal, score {ev['bull'] if side > 0 else ev['bear']}"
    if raw_sig == side and blocked:
        return f"NEXA agrees ({sname}) but a filter blocked it: {blocked}"
    if sig != 0:
        return "WARNING: NEXA signal points the OPPOSITE way"
    return f"NEXA: no signal yet (BUY {ev['bull']} / SELL {ev['bear']})"


def active_zones(p, now):
    out = []
    for z in p.get("zones") or []:
        until = z.get("until")
        if until and now.date() > datetime.strptime(until, "%Y-%m-%d").date():
            continue
        out.append(z)
    return out


def get_pivot_sets(c60, p, now):
    if not p["pivots_on"]:
        return []
    sets = []
    if p["pivot_daily"]:
        lv, _ = daily_pivots(c60, now, p["pivot_day_start_utc"], p["pivot_min_day_ratio"])
        if lv:
            sets.append(("Daily", lv))
    if p["pivot_h1"]:
        lv = h1_pivots(c60, p["pivot_h1_n"])
        if lv:
            sets.append((f"H1-{p['pivot_h1_n']}", lv))
    return sets


def confluence(side, px, ev, p, sig, raw_sig, blocked):
    """Count what lines up at this price: manual zones, pivots, the Fib area, NEXA and the H1 trend.

    side: 1 = BUY idea, -1 = SELL idea, 0 = no direction (neutral level).
    """
    tol = p["conf_tol_atr"] * ev["atr"]
    items, warns = [], []
    for z in ev.get("zones", []):
        zs = 1 if str(z["side"]).upper() == "BUY" else -1
        if float(z["low"]) - tol <= px <= float(z["high"]) + tol and (side == 0 or zs == side):
            items.append(f"zone {z['name']}")
    for label, lv in ev.get("pivots", []):
        for name in p["pivot_levels"]:
            if abs(px - lv[name]) <= tol:
                if side == 0 or name == "P" or (name[0] == "R" and side < 0) or (name[0] == "S" and side > 0):
                    items.append(f"{label} {name}")
    fz = ev.get("fib")
    if fz and fz["bot"] - tol <= px <= fz["top"] + tol and (side == 0 or fz["side"] == side):
        items.append(f"Fib {'BUY' if fz['side'] > 0 else 'SELL'} area")
    if side != 0:
        if sig == side:
            items.append("NEXA agrees")
        elif sig != 0:
            warns.append("NEXA points the other way")
        h1 = ev["trends"]["H1"]
        if h1 == side:
            items.append(f"H1 {dir_str(h1)}")
        elif h1 == -side:
            warns.append(f"H1 is {dir_str(h1)}")
    score = len(items)
    levels = ["WEAK", "MEDIUM", "STRONG"]
    idx = 2 if score >= 4 else (1 if score >= 3 else 0)
    if warns:
        idx = max(0, idx - 1)
    rating = levels[idx]
    text = f"CONFLUENCE: {rating} ({score}) " + (" + ".join(items) if items else "no overlap")
    if warns:
        text += "\nAgainst: " + ", ".join(warns)
    return {"score": score, "rating": rating, "text": text}


def check_zones(sym, p, st, d5, ev, sig, raw_sig, blocked, price, now, notify):
    """Telegram alert when price touches a manual watch zone (once, until price moves away)."""
    zones = p.get("zones") or []
    if not zones:
        return
    recent = d5.tail(4)                       # about the last 15-20 minutes of M5 candles
    lo_r, hi_r = float(recent["low"].min()), float(recent["high"].max())
    zs = st.setdefault("zones", {})
    for z in zones:
        until = z.get("until")
        if until and now.date() > datetime.strptime(until, "%Y-%m-%d").date():
            continue                          # expired zone
        name = z["name"]
        bot, top = float(z["low"]), float(z["high"])
        side = 1 if str(z["side"]).upper() == "BUY" else -1
        zst = zs.setdefault(name, {"armed": True})
        touched = lo_r <= top and hi_r >= bot
        buf = max(top - bot, 0.5 * ev["atr"])
        away = price < bot - buf or price > top + buf
        if zst["armed"] and touched:
            zst["armed"] = False
            sname = "BUY" if side > 0 else "SELL"
            nexa = confluence_text(side, ev, sig, raw_sig, blocked)
            conf = confluence(side, price, ev, p, sig, raw_sig, blocked)
            note = f"\nNote: {z['note']}" if z.get("note") else ""
            notify(f"NEXA-SMC {sym} ZONE: {name}\n"
                   f"{sname} zone {fmt(bot, p)} - {fmt(top, p)}\n"
                   f"Price {fmt(price, p)} touched the zone{note}\n{conf['text']}\n{nexa}\n{summary(ev, p)}")
            log_row(sym, "ZONE TOUCHED", None, ev,
                    f"{name}: {sname} {fmt(bot, p)}-{fmt(top, p)} | {nexa}", now, price, conf)
        elif not zst["armed"] and away and not touched:
            zst["armed"] = True               # price left; alert again on the next touch


def pivot_levels(H, L, C):
    P = (H + L + C) / 3.0
    return {"S3": L - 2 * (H - P), "S2": P - (H - L), "S1": 2 * P - H, "P": P,
            "R1": 2 * P - L, "R2": P + (H - L), "R3": H + 2 * (P - L)}


def day_key(ts, start_hour):
    return (pd.Timestamp(ts) - pd.Timedelta(hours=start_hour)).floor("D")


def daily_pivots(c60, now, start_hour, min_ratio=0.0):
    """Pivots from the most recent COMPLETED trading day (built from H1 candles).

    With min_ratio > 0, a day whose range is far below normal (holiday, dead market) is skipped
    in favour of the latest normal day.
    """
    df = c60.copy()
    df["day"] = (df["time"] - pd.Timedelta(hours=start_hour)).dt.floor("D")
    prev = df[df["day"] < day_key(now, start_hour)]
    if prev.empty:
        return None, None
    days = prev.groupby("day").agg(high=("high", "max"), low=("low", "min"),
                                   close=("close", "last"), n=("close", "size"))
    full = days[days["n"] >= 6]
    if not full.empty:
        days = full
    days["rng"] = days["high"] - days["low"]
    keys = list(days.index)
    pick = keys[-1]
    if min_ratio > 0 and len(keys) >= 3:
        for k in reversed(keys):
            others = days["rng"].drop(k).tail(5)
            if others.empty or days.loc[k, "rng"] >= min_ratio * float(others.median()):
                pick = k
                break
    row = days.loc[pick]
    return pivot_levels(float(row["high"]), float(row["low"]), float(row["close"])), pick


def h1_pivots(c60, n):
    g = c60.tail(n)
    if len(g) < max(24, n // 2):
        return None
    return pivot_levels(float(g["high"].max()), float(g["low"].min()), float(g["close"].iloc[-1]))


def pivot_text(label, lv, p):
    return (f"{label}\n"
            f"R3 {fmt(lv['R3'], p)} | R2 {fmt(lv['R2'], p)} | R1 {fmt(lv['R1'], p)}\n"
            f"P {fmt(lv['P'], p)}\n"
            f"S1 {fmt(lv['S1'], p)} | S2 {fmt(lv['S2'], p)} | S3 {fmt(lv['S3'], p)}")


def check_pivots(sym, p, st, c60, d5, ev, sig, raw_sig, blocked, price, now, notify):
    """Daily + H1-N pivot levels: a daily level list, plus one alert when price touches a level."""
    if not p["pivots_on"]:
        return
    sets = ev.get("pivots") or []
    if not sets:
        return

    # level list once per trading day
    dk = day_key(now, p["pivot_day_start_utc"]).isoformat()
    if st.get("pivot_day") != dk:
        st["pivot_day"] = dk
        body = "\n\n".join(pivot_text(label, lv, p) for label, lv in sets)
        notify(f"NEXA-SMC {sym} PIVOT LEVELS (new trading day)\nPrice {fmt(price, p)}\n\n{body}")
        log_row(sym, "PIVOT LEVELS", None, ev, " ; ".join(
            f"{label} P {fmt(lv['P'], p)} R1 {fmt(lv['R1'], p)} S1 {fmt(lv['S1'], p)}" for label, lv in sets),
            now, price)

    recent = d5.tail(4)
    lo_r, hi_r = float(recent["low"].min()), float(recent["high"].max())
    tol = p["pivot_touch_atr"] * ev["atr"]
    rearm = p["pivot_rearm_atr"] * ev["atr"]
    ps = st.setdefault("pivots", {})
    hits = []
    for label, lv in sets:
        for name in p["pivot_levels"]:
            lvl = lv[name]
            s = ps.setdefault(f"{label}:{name}", {"armed": True})
            touched = lo_r - tol <= lvl <= hi_r + tol
            if s["armed"] and touched:
                s["armed"] = False
                hits.append((label, name, lvl))
            elif not s["armed"] and abs(price - lvl) > rearm and not touched:
                s["armed"] = True
    if not hits:
        return

    kinds = {("R" if n.startswith("R") else "S" if n.startswith("S") else "P") for _, n, _ in hits}
    side = -1 if kinds == {"R"} else (1 if kinds == {"S"} else 0)
    meaning = {"R": "resistance", "S": "support", "P": "pivot"}
    lines = [f"{label} {name} {fmt(lvl, p)} ({meaning[name[0]]})" for label, name, lvl in hits]
    conf = confluence(side, price, ev, p, sig, raw_sig, blocked)
    notify(f"NEXA-SMC {sym} PIVOT TOUCH\nPrice {fmt(price, p)}\n" + "\n".join(lines) +
           f"\n{conf['text']}\n{confluence_text(side, ev, sig, raw_sig, blocked)}\n{summary(ev, p)}")
    log_row(sym, "PIVOT TOUCHED", None, ev, " ; ".join(lines), now, price, conf)


# ----------------------------------------------------------------------------
# per-symbol run
# ----------------------------------------------------------------------------
def process_symbol(sym, p, st, fetch, notify, now):
    d15a = fetch(sym, "15min", 300)
    d60a = fetch(sym, "1h", 250)
    d5a = fetch(sym, "5min", 150)

    age_min = (pd.Timestamp(now) - d5a["time"].iloc[-1]).total_seconds() / 60.0
    if age_min > p["stale_minutes"]:
        return f"{sym}: market looks closed (last M5 candle {age_min:.0f} min old), skipped"

    c15 = closed_only(d15a, 15, now)
    c60 = closed_only(d60a, 60, now)
    c5 = closed_only(d5a, 5, now)
    bar = c15["time"].iloc[-1]
    bar_iso = bar.isoformat()
    price = float(d5a["close"].iloc[-1])

    ev = evaluate(c15, c60, c5, p, now)
    ev["pivots"] = get_pivot_sets(c60, p, now)
    ev["zones"] = active_zones(p, now)
    raw_sig = decide(ev, p)
    sig, blocked = apply_filters(raw_sig, ev, p, price)

    if not st.get("init"):
        st["init"] = True
        st["plan"] = None
        st["stats"] = {"plans": 0, "tp3": 0, "be": 0, "sl": 0}
        notify(f"NEXA SMC cloud runner started for {sym}.\n"
               f"Score now: BUY {ev['bull']} / SELL {ev['bear']} "
               f"(needs {p['min_score']}+ and a {p['min_gap']}-point lead)\n{summary(ev, p)}")
        log_row(sym, "STARTED", None, ev, f"buy {ev['bull']} sell {ev['bear']}", now, price)
        return f"{sym}: initialised"

    update_plan(sym, st, d5a, p, bar_iso, now, notify)
    update_plan(sym, st, d5a, p, bar_iso, now, notify, key="shadow", prefix="SHADOW ")

    # dead market (weekend close, holiday): volatility collapses and indicators like ADX become meaningless
    if p["dead_atr_ratio"] > 0:
        a_ser = atr(c15, p["atr_period"])
        base = float(a_ser.iloc[-104:-4].median())
        if base > 0 and float(a_ser.iloc[-1]) < p["dead_atr_ratio"] * base:
            return (f"{sym}: market looks dead (M15 ATR {float(a_ser.iloc[-1]):.2f} vs typical {base:.2f}),"
                    f" alerts paused")

    # Fibonacci area alert: once per leg, when price first enters the area
    fz = ev.get("fib")
    if p["fib_alerts"] and fz and fz["bot"] <= price <= fz["top"]:
        key = f"{fz['side']}:{fz['lo']:.2f}:{fz['hi']:.2f}"
        if st.get("fib_key") != key:
            st["fib_key"] = key
            name = "BUY" if fz["side"] > 0 else "SELL"
            conf = confluence(fz["side"], price, ev, p, sig, raw_sig, blocked)
            notify(f"NEXA-SMC {sym} FIB {name} AREA\n"
                   f"Price {fmt(price, p)} entered the {name} area\n{fib_line(fz, p, price)}\n"
                   f"{conf['text']}\n{summary(ev, p)}")
            log_row(sym, f"FIB {name} AREA", None, ev, f"price {fmt(price, p)}", now, price, conf)

    if blocked:
        bkey = f"{raw_sig}:{blocked.split(' ')[0]}"
        if st.get("blocked_key") != bkey:
            st["blocked_key"] = bkey
            log_row(sym, "SIGNAL BLOCKED", None, ev,
                    f"{'BUY' if raw_sig > 0 else 'SELL'}: {blocked}", now, price)
    elif st.get("blocked_key"):
        st["blocked_key"] = ""

    if (p["shadow_plans"] and raw_sig != 0 and blocked.startswith(NEW_RULE_PREFIXES)
            and st.get("shadow") is None):
        scb = st.get("shadow_closed_bar")
        if not scb or (bar - pd.Timestamp(scb)).total_seconds() / 60.0 >= p["cooldown_bars"] * 15:
            open_shadow(sym, st, ev, raw_sig, price, p, now, blocked)

    check_zones(sym, p, st, d5a, ev, sig, raw_sig, blocked, price, now, notify)
    check_pivots(sym, p, st, c60, d5a, ev, sig, raw_sig, blocked, price, now, notify)

    if st.get("plan") is None and sig != 0:
        cb = st.get("closed_bar")
        cooled = True
        if cb:
            gap = (bar - pd.Timestamp(cb)).total_seconds() / 60.0
            cooled = gap >= p["cooldown_bars"] * 15
        if cooled:
            open_plan(sym, st, ev, sig, price, p, bar_iso, now, notify)

    st["last_eval"] = {"bar": bar_iso, "bull": ev["bull"], "bear": ev["bear"], "signal": sig}
    note = f" BLOCKED: {blocked}" if blocked else ""
    return (f"{sym}: bar {bar_iso} BUY {ev['bull']} SELL {ev['bear']} raw {raw_sig} signal {sig}"
            f" plan {'yes' if st.get('plan') else 'no'}{note}")


# ----------------------------------------------------------------------------
def main():
    cfg = load_json(CONFIG_FILE, {})
    state = load_json(STATE_FILE, {})
    apikey = os.environ.get("TWELVEDATA_API_KEY", "")
    if not apikey:
        print("Missing TWELVEDATA_API_KEY")
        return 1
    notify = make_telegram_sender(os.environ.get("TELEGRAM_BOT_TOKEN", ""),
                                  os.environ.get("TELEGRAM_CHAT_ID", ""))

    def fetch(sym, interval, n):
        time.sleep(1.0)  # stay under 8 credits/min
        return fetch_candles(sym, interval, n, apikey)

    now = datetime.now(timezone.utc)
    failed = False
    for sym, scfg in cfg.get("symbols", {}).items():
        p = {**DEFAULTS, **cfg.get("global", {}), **scfg}
        st = state.setdefault(sym, {})
        try:
            print(process_symbol(sym, p, st, fetch, notify, now))
        except Exception as e:  # keep going with the other symbols
            failed = True
            print(f"{sym}: ERROR {e}")

    # monthly heartbeat so GitHub sees repository activity (public repos)
    state["_heartbeat"] = now.strftime("%Y-%m")
    save_json(STATE_FILE, state)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
