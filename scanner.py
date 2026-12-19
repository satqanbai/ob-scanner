#!/usr/bin/env python3
"""
Order block scanner (BigBeluga Smart Money Concepts port), Binance USDT-M, 1h.
Sends limit-order levels to Telegram. No external packages needed.

Env vars: TG_TOKEN, TG_CHAT  (if missing, prints to screen)
Optional: SEND_EMPTY=1  (message even when there are no new signals)
          FORCE_STATS=1 (send the statistics message now)
Paper-trading tracker: every signal is stored in signals.json and checked
against later candles (limit filled? stop or take first?). No real orders.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- settings
TOP_N = 100            # how many coins to scan (by 24h volume)
MIN_QUOTE_VOL = 50e6   # min 24h turnover in USDT
INTERVAL = "1h"
BARS = 1500            # candles per coin (spot fallback uses 1000)
MSLEN = 5              # swing length, same as indicator default
OB_SHOW = 5            # last N blocks per side (indicator default)

STOP_PCT = 1.0         # stop distance from limit, %
TAKE_PCT = 5.0         # take distance from limit, %
MAX_BLOCK_PCT = 100    # block height must be <= this, so 1% stop sits beyond the block
MAX_DIST_PCT = 3.0     # only signals where price is within this % of the limit
MAX_ATR_PCT = 1.2      # skip too volatile coins (ATR200 of 1h candle, % of price)
CLEAR_PATH = False      # skip if an opposite block sits between limit and take

STABLES = {"USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT", "EURUSDT", "BUSDUSDT"}
FAPI = "https://fapi.binance.com"
SPOT = "https://data-api.binance.vision"   # public market data, works where fapi is blocked
OKX = "https://www.okx.com"                # last-resort source (GitHub servers are often blocked by Binance)
OKX_BARS = 700


# ---------------------------------------------------------------- http
def http_json(url, retries=3):
    last = None
    for k in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (403, 451):   # blocked region: retrying is pointless
                break
        except Exception as e:  # noqa
            last = e
        if k < retries - 1:
            time.sleep(1.5 * (k + 1))
    raise last


def send_telegram(text):
    token, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT")
    if not token or not chat:
        print(text)
        return
    for i in range(0, len(text), 3800):
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[i:i + 3800]}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=25)
        except urllib.error.HTTPError as e:
            print("telegram error", e.code, e.read().decode()[:300], file=sys.stderr)
            raise


# ---------------------------------------------------------------- symbols / klines
def okx_check(d):
    if str(d.get("code")) != "0":
        raise RuntimeError("okx error: " + str(d)[:200])
    return d["data"]


def top_symbols():
    """returns (symbols, mode); mode is 'futures', 'spot' or 'okx'"""
    errs = []
    try:
        info = http_json(FAPI + "/fapi/v1/exchangeInfo", retries=1)
        ok = {s["symbol"] for s in info["symbols"]
              if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL"
              and s["status"] == "TRADING" and s.get("underlyingType", "COIN") == "COIN"}
        tick = http_json(FAPI + "/fapi/v1/ticker/24hr", retries=1)
        rows = [(float(t["quoteVolume"]), t["symbol"]) for t in tick
                if t["symbol"] in ok and t["symbol"] not in STABLES
                and float(t["quoteVolume"]) >= MIN_QUOTE_VOL]
        rows.sort(reverse=True)
        return [s for _, s in rows[:TOP_N]], "futures"
    except Exception as e:  # noqa
        errs.append(f"binance futures: {e}")
    try:
        tick = http_json(SPOT + "/api/v3/ticker/24hr", retries=1)
        bad = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")
        rows = [(float(t["quoteVolume"]), t["symbol"]) for t in tick
                if t["symbol"].endswith("USDT") and t["symbol"] not in STABLES
                and not t["symbol"].endswith(bad) and float(t["quoteVolume"]) >= MIN_QUOTE_VOL]
        rows.sort(reverse=True)
        return [s for _, s in rows[:TOP_N]], "spot"
    except Exception as e:  # noqa
        errs.append(f"binance spot: {e}")
    try:
        tick = okx_check(http_json(OKX + "/api/v5/market/tickers?instType=SWAP", retries=2))
        rows = []
        for t in tick:
            iid = t["instId"]
            if not iid.endswith("-USDT-SWAP") or iid.startswith("1000"):
                continue
            if iid.split("-")[0] + "USDT" in STABLES:
                continue
            qv = float(t["volCcy24h"]) * float(t["last"])
            if qv >= MIN_QUOTE_VOL:
                rows.append((qv, iid))
        rows.sort(reverse=True)
        return [s for _, s in rows[:TOP_N]], "okx"
    except Exception as e:  # noqa
        errs.append(f"okx: {e}")
    raise RuntimeError(" | ".join(errs))


def okx_klines(inst):
    """OKX candles, oldest first, in Binance-like row format; last row is the forming candle"""
    rows = okx_check(http_json(f"{OKX}/api/v5/market/candles?instId={inst}&bar=1H&limit=300"))
    while len(rows) < OKX_BARS:
        older = okx_check(http_json(
            f"{OKX}/api/v5/market/history-candles?instId={inst}&bar=1H&after={rows[-1][0]}&limit=100"))
        if not older:
            break
        rows += older
        time.sleep(0.12)
    rows.reverse()
    return [[int(r[0]), r[1], r[2], r[3], r[4], r[5]] for r in rows]


def klines(sym, mode):
    if mode == "okx":
        return okx_klines(sym)
    if mode == "futures":
        url = f"{FAPI}/fapi/v1/klines?symbol={sym}&interval={INTERVAL}&limit={BARS}"
    else:
        url = f"{SPOT}/api/v3/klines?symbol={sym}&interval={INTERVAL}&limit={min(BARS, 1000)}"
    return http_json(url)


# ---------------------------------------------------------------- indicator port
def atr_series(H, L, C, length=200):
    n = len(C)
    out = [None] * n
    tr = [H[0] - L[0]] + [max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1]))
                          for i in range(1, n)]
    if n < length:
        return out
    a = sum(tr[:length]) / length
    out[length - 1] = a
    for i in range(length, n):
        a = (a * (length - 1) + tr[i]) / length
        out[i] = a
    return out


class OB:
    __slots__ = ("top", "btm")

    def __init__(self, top, btm):
        self.top, self.btm = top, btm


class MS:  # market structure state
    pass


def find(H, L, t, loc, use_max, useob):
    """index (bars back from t) of the highest high / lowest low since loc"""
    n = t - loc
    rng = n - 1 if n - 1 > 0 else n
    idx = 0
    if use_max:
        mx = 0.0
        for i in range(0, rng + 1):
            j = t - i
            if j < 0:
                break
            if H[j] >= mx:
                mx, idx = H[j], i
        if useob and t - idx - 1 >= 0 and H[t - idx - 1] > H[t - idx]:
            idx += 1
    else:
        mn = 99999999.0
        for i in range(0, rng + 1):
            j = t - i
            if j < 0:
                break
            if L[j] <= mn:
                mn, idx = L[j], i
        if useob and t - idx - 1 >= 0 and L[t - idx - 1] < L[t - idx]:
            idx += 1
    return idx


def _ov(s, c):
    return ((s.btm > c.btm and s.btm < c.top) or (s.top < c.top and s.btm > c.btm)
            or (s.top > c.top and s.btm < c.btm) or (s.top < c.top and s.top > c.btm))


def hide_overlap(bull, bear):  # mode "Recent", as in the indicator
    if len(bull) > 1:
        for i in range(len(bull) - 1, 0, -1):
            if i < len(bull) and _ov(bull[i], bull[0]):
                bull.pop(i)
    if len(bear) > 1:
        for i in range(len(bear) - 1, 0, -1):
            if i < len(bear) and _ov(bear[i], bear[0]):
                bear.pop(i)
    if bull and bear:
        for i in range(len(bull) - 1, -1, -1):
            if i < len(bull) and bear and _ov(bull[i], bear[0]):
                bull.pop(0)
    if bull and bear:
        for i in range(len(bear) - 1, -1, -1):
            if i < len(bear) and bull and _ov(bear[i], bull[0]):
                bear.pop(0)


def structure(O, H, L, C, ATR):
    """returns (bull_blocks, bear_blocks), newest first, after the last candle"""
    n = len(C)
    blob, brob = [], []
    ms = MS()
    ms.start = 0
    ms.loc = None
    up = dn = None
    php, phn, plp, pln = [None], [None], [None], [None]

    for t in range(n):
        # pivots (5 left / 5 right)
        if t >= 2 * MSLEN:
            p = t - MSLEN
            if H[p] > max(H[p - MSLEN:p]) and H[p] >= max(H[p + 1:t + 1]):
                phn.insert(0, p)
                php.insert(0, H[p])
            if L[p] < min(L[p - MSLEN:p]) and L[p] <= min(L[p + 1:t + 1]):
                pln.insert(0, p)
                plp.insert(0, L[p])
        if php and php[0] is not None and H[t] > php[0]:
            php.clear()
            phn.clear()
        if plp and plp[0] is not None and L[t] < plp[0]:
            plp.clear()
            pln.clear()

        crossup = crossdn = False
        if up is None:
            up = H[t]
        if dn is None:
            dn = L[t]
        if H[t] > up:
            up, dn, crossup = H[t], L[t], True
        if L[t] < dn:
            up, dn, crossdn = H[t], L[t], True

        loc0 = ms.loc
        cache = {}

        def idbull():
            if "bu" not in cache:
                cache["bu"] = find(H, L, t, loc0, False, True)
            return cache["bu"]

        def idbear():
            if "be" not in cache:
                cache["be"] = find(H, L, t, loc0, True, True)
            return cache["be"]

        def add_bull(i):
            a = ATR[t - i]
            if a is None:
                return
            top = H[t - i] if (L[t - i] + a) > H[t - i] else (L[t - i] + a)
            blob.insert(0, OB(top, L[t - i]))

        def add_bear(i):
            a = ATR[t - i]
            if a is None:
                return
            btm = L[t - i] if (H[t - i] - a) < L[t - i] else (H[t - i] - a)
            brob.insert(0, OB(H[t - i], btm))

        if ms.start == 0:
            ms.start, ms.bos, ms.choch = 1, H[t], L[t]
            ms.loc = ms.temp = ms.xloc = t
            ms.trend, ms.main = 0, None

        if ms.start == 1:
            if L[t] <= ms.choch and C[t] >= ms.choch:
                ms.choch, ms.xloc = L[t], t
            elif H[t] >= ms.bos and C[t] <= ms.bos:
                ms.bos, ms.xloc = H[t], t
            elif C[t] <= ms.choch:
                add_bull(idbull())
                ms.trend, ms.choch, ms.bos, ms.start = -1, ms.bos, None, 2
                ms.loc = ms.temp = ms.xloc = t
                ms.main = L[t]
            elif C[t] >= ms.bos:
                add_bear(idbear())
                ms.trend, ms.bos, ms.start = 1, None, 2
                ms.loc = ms.temp = ms.xloc = t
                ms.main = H[t]

        if ms.start == 2:
            if ms.trend == -1:
                if L[t] <= ms.main:
                    ms.main, ms.temp = L[t], t
                if t % MSLEN == 0:
                    if ms.bos is not None and php and php[0] is not None and php[0] < ms.choch:
                        ms.choch = php[0]
                        ms.loc = ms.xloc = ms.temp = phn[0]
                if ms.bos is None:
                    if t >= 1 and crossup and C[t] > O[t] and C[t - 1] > O[t - 1]:
                        ms.bos, ms.loc = ms.main, ms.temp
                        ms.xloc = ms.loc
                if ms.bos is not None and L[t] <= ms.bos and C[t] >= ms.bos:
                    ms.bos, ms.xloc = L[t], t
                elif ms.bos is not None and C[t] <= ms.bos:
                    add_bear(idbear())
                    i = find(H, L, t, ms.loc, True, False)
                    ms.xloc, ms.bos = t, None
                    ms.choch, ms.loc = H[t - i], t - i
                if H[t] >= ms.choch and C[t] <= ms.choch:
                    ms.choch, ms.xloc = H[t], t
                elif C[t] >= ms.choch:
                    add_bull(idbull())
                    i = find(H, L, t, ms.loc, False, False)
                    ms.choch = L[t - i] if ms.bos is None else ms.bos
                    ms.bos, ms.main, ms.trend = None, H[t], 1
                    ms.loc = ms.xloc = ms.temp = t
            elif ms.trend == 1:
                if H[t] >= ms.main:
                    ms.main, ms.temp = H[t], t
                if ms.bos is None:
                    if t >= 1 and crossdn and C[t] < O[t] and C[t - 1] < O[t - 1]:
                        ms.bos, ms.loc = ms.main, ms.temp
                        ms.xloc = ms.loc
                if t % MSLEN == 0:
                    if ms.bos is not None and plp and plp[0] is not None and plp[0] > ms.choch:
                        ms.choch = plp[0]
                        ms.loc = ms.xloc = ms.temp = pln[0]
                if ms.bos is not None and H[t] >= ms.bos and C[t] <= ms.bos:
                    ms.bos, ms.xloc = H[t], t
                elif ms.bos is not None and C[t] >= ms.bos:
                    add_bull(idbull())
                    i = find(H, L, t, ms.loc, False, False)
                    ms.xloc, ms.bos = t, None
                    ms.choch, ms.loc = L[t - i], t - i
                if L[t] <= ms.choch and C[t] >= ms.choch:
                    ms.choch, ms.xloc = L[t], t
                elif C[t] <= ms.choch:
                    add_bear(idbear())
                    i = find(H, L, t, ms.loc, True, False)
                    ms.choch = H[t - i] if ms.bos is None else ms.bos
                    ms.bos, ms.main, ms.trend = None, L[t], -1
                    ms.loc = ms.temp = ms.xloc = t

        # mitigation (close method) and overlap hiding
        lo, hi = min(C[t], O[t]), max(C[t], O[t])
        blob[:] = [b for b in blob if not lo < b.btm]
        brob[:] = [b for b in brob if not hi > b.top]
        hide_overlap(blob, brob)

    return blob[:OB_SHOW], brob[:OB_SHOW]


# ---------------------------------------------------------------- signals
def analyze(sym, kl):
    closed, price = kl[:-1], float(kl[-1][4])
    if len(closed) < 400:
        return []
    O = [float(k[1]) for k in closed]
    H = [float(k[2]) for k in closed]
    L = [float(k[3]) for k in closed]
    C = [float(k[4]) for k in closed]
    ATR = atr_series(H, L, C)
    if ATR[-1] is None or ATR[-1] / C[-1] * 100 > MAX_ATR_PCT:
        return []
    bull, bear = structure(O, H, L, C, ATR)
    out = []
    for b in bear:  # red block -> SHORT, limit at the bottom edge
        lim = b.btm
        if (b.top - b.btm) / lim * 100 > MAX_BLOCK_PCT or price >= lim:
            continue
        dist = (lim / price - 1) * 100
        stop, take = lim * (1 + STOP_PCT / 100), lim * (1 - TAKE_PCT / 100)
        if dist > MAX_DIST_PCT:
            continue
        if CLEAR_PATH and any(g.top > take and g.btm < lim for g in bull):
            continue
        out.append(("ШОРТ", sym, lim, stop, take, dist))
    for g in bull:  # green block -> LONG, limit at the top edge
        lim = g.top
        if (g.top - g.btm) / lim * 100 > MAX_BLOCK_PCT or price <= lim:
            continue
        dist = (price / lim - 1) * 100
        stop, take = lim * (1 - STOP_PCT / 100), lim * (1 + TAKE_PCT / 100)
        if dist > MAX_DIST_PCT:
            continue
        if CLEAR_PATH and any(b.btm < take and b.top > lim for b in bear):
            continue
        out.append(("ЛОНГ", sym, lim, stop, take, dist))
    return out


# ---------------------------------------------------------------- paper tracker
STATE_FILE = "signals.json"
HOUR = 3600 * 1000
EXPIRE_H = 48          # unfilled limit is cancelled after this many hours
STATS_HOUR_UTC = 5     # daily statistics at 05:00 UTC (10:00 Kazakhstan)
USD_PER_R = 20         # $ lost on one stop (e.g. $100 margin x 20x x 1%)
DEDUPE_DAYS = 7


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:  # noqa
        return []


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def klines_from(sym, mode, start_ms):
    if mode == "okx":
        rows = okx_check(http_json(
            f"{OKX}/api/v5/market/candles?instId={sym}&bar=1H&before={start_ms - 1}&limit=300"))
        rows = [[int(r[0]), r[1], r[2], r[3], r[4], r[5]] for r in rows]
        rows.reverse()
        return rows
    if mode == "futures":
        url = f"{FAPI}/fapi/v1/klines?symbol={sym}&interval={INTERVAL}&startTime={start_ms}&limit=1000"
    else:
        url = f"{SPOT}/api/v3/klines?symbol={sym}&interval={INTERVAL}&startTime={start_ms}&limit=1000"
    return http_json(url)


def update_signals(state, now_ms, fetch=None):
    """Walk later candles: pending -> open (limit touched) -> tp / sl / expired.
    Conservative rules: on the fill candle only the stop is checked;
    if one candle touches both stop and take, it counts as a stop."""
    fetch = fetch or klines_from
    for sg in state:
        if sg["status"] not in ("pending", "open"):
            continue
        try:
            kl = fetch(sg["symbol"], sg["mode"], sg["cursor"])
        except Exception as e:  # noqa
            print("track skip", sg["symbol"], e, file=sys.stderr)
            continue
        short = sg["side"] == "ШОРТ"
        for k in kl:
            ot = int(k[0])
            if ot + HOUR > now_ms:
                break  # candle still forming
            if ot < sg["cursor"]:
                continue
            h, l = float(k[2]), float(k[3])
            sg["cursor"] = ot + HOUR
            hit_sl = h >= sg["stop"] if short else l <= sg["stop"]
            hit_tp = l <= sg["take"] if short else h >= sg["take"]
            if sg["status"] == "pending":
                filled = h >= sg["limit"] if short else l <= sg["limit"]
                if not filled:
                    if ot + HOUR - sg["from_ts"] >= EXPIRE_H * HOUR:
                        sg["status"], sg["closed_ts"] = "expired", ot
                        break
                    continue
                sg["status"], sg["filled_ts"] = "open", ot
                if hit_sl:
                    sg["status"], sg["closed_ts"] = "sl", ot
                    break
                continue
            if hit_sl:
                sg["status"], sg["closed_ts"] = "sl", ot
                break
            if hit_tp:
                sg["status"], sg["closed_ts"] = "tp", ot
                break


def is_dup(state, side, sym, lim, now_ms):
    return any(s["symbol"] == sym and s["side"] == side
               and now_ms - s["from_ts"] < DEDUPE_DAYS * 24 * HOUR
               and abs(s["limit"] / lim - 1) < 0.002 for s in state)


def stats_block(state, since_ms, title):
    rows = [s for s in state if since_ms is None or s["from_ts"] >= since_ms]
    c = {k: sum(1 for s in rows if s["status"] == k)
         for k in ("pending", "open", "tp", "sl", "expired")}
    closed = c["tp"] + c["sl"]
    ratio = TAKE_PCT / STOP_PCT
    net_r = ratio * c["tp"] - c["sl"]
    wr = f"{c['tp'] / closed * 100:.0f}%" if closed else "әлі жоқ"
    return (f"{title}\nСигнал: {len(rows)} | күтуде: {c['pending']} | ашық: {c['open']} | "
            f"орындалмады: {c['expired']}\nТейк: {c['tp']} | Стоп: {c['sl']} | винрейт: {wr}\n"
            f"Нәтиже: {net_r:+.0f}R (≈ ${net_r * USD_PER_R:+.0f})")


def stats_text(state, now_ms):
    be = 100 / (1 + TAKE_PCT / STOP_PCT)
    return "\n\n".join([
        stats_block(state, now_ms - 7 * 24 * HOUR, "Статистика: соңғы 7 күн"),
        stats_block(state, None, "Статистика: барлығы"),
        f"Безубыток винрейт ≈ {be:.1f}%. Комиссия мен слиппедж есептелмеген. "
        f"Мағыналы қорытынды үшін кемінде 30 жабылған сделка керек.",
    ])


# ---------------------------------------------------------------- main
def fmt(x):
    return f"{x:.6g}"


def disp(sym):
    return sym.replace("-USDT-SWAP", "USDT")


def main():
    now_ms = int(time.time() * 1000)
    state = load_state()
    update_signals(state, now_ms)

    try:
        syms, mode = top_symbols()
    except Exception as e:  # noqa
        save_state(state)
        msg = f"Сканер деректер ала алмады: {e}"
        print(msg, file=sys.stderr)
        if os.environ.get("FORCE_STATS") == "1":
            send_telegram(msg[:1500])
        raise
    new, errors = [], 0
    for s in syms:
        try:
            kl = klines(s, mode)
            from_ts = int(kl[-1][0]) + HOUR   # first candle after the signal
            for side, sym, lim, stop, take, dist in analyze(s, kl):
                if is_dup(state, side, sym, lim, now_ms):
                    continue
                rec = {"symbol": sym, "side": side, "limit": lim, "stop": stop,
                       "take": take, "mode": mode, "from_ts": from_ts,
                       "cursor": from_ts, "status": "pending", "dist": round(dist, 2)}
                state.append(rec)
                new.append(rec)
        except Exception as e:  # noqa
            errors += 1
            print("skip", s, e, file=sys.stderr)
        time.sleep(0.3)
    save_state(state)

    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    new.sort(key=lambda r: r["dist"])
    if new:
        lines = [f"Жаңа сигналдар {stamp} ({len(syms)} монета, {mode})"]
        if mode != "futures":
            src = "OKX" if mode == "okx" else "Binance спот"
            lines.append(f"Ескерту: Binance фьючерс API GitHub-қа жабық, деректер көзі: {src}. "
                         "Деңгейлер Binance-тен аздап ерекшеленуі мүмкін: лимитті қоймас бұрын "
                         "өз Binance графигіңде тексер.")
        for r in new[:20]:
            lines.append(f"\n{r['side']} {disp(r['symbol'])}\nЛимит: {fmt(r['limit'])}\n"
                         f"Стоп: {fmt(r['stop'])}\nТейк: {fmt(r['take'])}\n"
                         f"Бағаға дейін: {r['dist']:.2f}%")
        send_telegram("\n".join(lines))
    elif os.environ.get("SEND_EMPTY") == "1":
        send_telegram(f"{stamp}: жаңа сигнал жоқ ({len(syms)} монета, қате: {errors})")

    if os.environ.get("FORCE_STATS") == "1" or time.gmtime().tm_hour == STATS_HOUR_UTC:
        send_telegram(stats_text(state, now_ms))
    print(f"done: {len(syms)} coins, {len(new)} new signals, {errors} errors, mode={mode}")


if __name__ == "__main__":
    main()
