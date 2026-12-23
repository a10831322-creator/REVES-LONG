"""Entrada A FAVOR de la ruptura de la línea, al PRIMER retorno. LONG: línea roja. SHORT: línea verde.
Avisa por Telegram; NO abre órdenes.
    python bot_long.py
    python lineas.py long|short --top 40 --days 10      (backtest)"""
import argparse, os, time
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import bot, exchange
from strategy import Cfg, TF_MS, env, trend_series

DAY = 86_400_000
TF = env("LINE_TF", "1m")
TOP = env("MAX_SYMBOLS", 40)
NEAR = env("NEAR_ATR", 1.0)     # distancia (en ATR) a la que avisa para poner la orden STOP
LATE_R = 0.25                   # sin aviso previo, más allá de esto ya es tarde para entrar
NAMES = ("local", "ayer", "anteayer", "semana", "5m")
cfg = Cfg()
LIMIT = min(cfg.max_open, cfg.max_side or cfg.max_open)    # abiertas + órdenes pendientes

def levels(h1, m5, s):
    """{día: [mín ayer, anteayer, semana pasada]} y {día: mín primeros 5 min}. s=-1 usa máximos en espejo."""
    days, weeks = {}, {}
    for t, o, h, l, c, v in h1:
        x, d = (l if s == 1 else -h), t // DAY
        for table, key_ in ((days, d), (weeks, (d + 3) // 7)):     # semana de lunes a domingo, UTC
            table[key_] = min(x, table.get(key_, x))
    first = {t // DAY: (l if s == 1 else -h) for t, o, h, l, c, v in m5 if t % DAY == 0}
    lv = {d: [days.get(d - 1), days.get(d - 2), weeks.get((d + 3) // 7 - 1)] for d in set(days) | {max(days, default=0) + 1}}
    return lv, first

def run(candles, lv, first, s):
    """Devuelve (líneas vivas sin tocar, operaciones simuladas). En SHORT los precios van en negativo."""
    c = candles if s == 1 else [(t, -o, -l, -h, -x, v) for t, o, h, l, x, v in candles]
    zones, pend, trades, atr = [], {}, [], None
    for i, (t, o, h, l, close, v) in enumerate(c):
        pc = c[i - 1][4] if i else close
        tr = max(h - l, abs(h - pc), abs(l - pc))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        if i < cfg.look + 1 or atr <= 0:
            continue
        for z in zones[:]:
            if i - z["born"] > cfg.life:
                zones.remove(z)
            elif z["armed"] and l <= z["line"]:            # primer toque: orden ejecutada
                zones.remove(z)
                if valid(z, z["atr"]):
                    trades.append(simulate(z, c[i:i + cfg.max_hold], o))
            else:
                z["armed"] = z["armed"] or close > z["line"] + cfg.away * atr
                z["atr"] = atr
        vol_avg = sum(x[5] for x in c[i - 20:i]) / 20
        d = t // DAY
        found = [min(x[3] for x in c[i - cfg.look:i])] + lv.get(d, [None] * 3)
        found.append(first.get(d) if t % DAY >= 300_000 else None)
        for name, level in zip(NAMES, found):
            p = pend.get(name)
            if p:
                p["ext"] = min(p["ext"], l)
                if close > p["line"] + cfg.buf * atr:        # vuelve dentro: atrapados
                    del pend[name]
                    if not any(abs(z["line"] - p["line"]) < 0.2 * atr for z in zones):
                        zones.append({"line": p["line"], "ext": p["ext"], "born": i, "t": t,
                                      "name": name, "atr": atr, "armed": False})
                elif i - p["born"] >= cfg.bars:
                    del pend[name]
            elif level is not None and close < level <= pc and v >= cfg.vol * vol_avg:
                pend[name] = {"line": level, "ext": l, "born": i}
    return zones, [x for x in trades if x]

def plan(z, atr):
    """(entrada, SL, TP, riesgo). Se opera CONTRA la zona: en espejo, siempre hacia abajo."""
    risk = max(z["line"] - z["ext"] + 0.3 * atr, 0.6 * atr)
    return z["line"], z["line"] + risk, z["line"] - cfg.rr * risk, risk

def valid(z, atr):
    entry, _, _, risk = plan(z, atr)
    return abs(entry) * cfg.cost / 100 / risk <= cfg.max_cost_r

def simulate(z, after, first_open):
    """(t entrada, t salida, línea, R neto) o None. SL y TP en la misma vela = SL; en la de entrada no cuenta TP."""
    entry, sl, tp, risk = plan(z, z["atr"])
    entry = min(entry, first_open)
    cost = abs(entry) * cfg.cost / 100 / risk
    for n, (t, o, h, l, c, v) in enumerate(after):
        if h >= sl:
            r = (entry - (max(o, sl) if n else sl)) / risk
        elif n and l <= tp:
            r = (entry - tp) / risk
        elif n + 1 >= cfg.max_hold:
            r = (entry - c) / risk
        else:
            continue
        return after[0][0], t, z["name"], r - cost
    return None

# ─────────── En vivo ───────────
cache = {}

def key(sym, z):
    return f"{sym}|{z['t']}|{z['line']}"

def btc_now():
    return trend_series(exchange.klines("BTC-USDT", "15m", 999), "15m", cfg.ema)[-1]

def scan(sym, s):
    """(símbolo, (líneas vivas, velas)), o (símbolo, None) si falla: sin datos no se cancela nada."""
    try:
        day = int(time.time() * 1000) // DAY
        hit = cache.get(sym)
        if not hit or hit[0] != day:
            lv = levels(exchange.klines(sym, "1h", 400), exchange.klines(sym, "5m", 300), s)
            if day in lv[1]:                  # guarda solo si ya cerraron los primeros 5 min
                cache[sym] = (day, lv)
        else:
            lv = hit[1]
        c = exchange.klines(sym, TF, 999)     # 999 = una sola petición
        return sym, (run(c, *lv, s)[0], c)
    except Exception as e:
        bot.log.warning("%s: %s", sym, e)
        return sym, None

def scan_all(s, tracked):
    syms = exchange.symbols(bot.MIN_VOL)[:TOP]
    syms += [x for x in dict.fromkeys(tracked) if x not in syms]    # lo abierto se sigue aunque salga del top
    with ThreadPoolExecutor(8) as pool:
        data = {sym: r for sym, r in pool.map(lambda x: scan(x, s), syms) if r}
    return data, btc_now() if cfg.btc else 0

def exit_of(p, price, candles, d, now):
    """(motivo, precio) o None. Mira también las mechas de las velas posteriores a la entrada."""
    ticks = [(l, h) if d == 1 else (h, l) for t, o, h, l, c, v in candles if t >= p["t"]]
    for worst, best in ticks + [(price, price)]:
        if (worst - p["sl"]) * d <= 0:
            return "SL", p["sl"]
        if (best - p["tp"]) * d >= 0:
            return "TP", p["tp"]
    if candles and now - p["t"] >= cfg.max_hold * TF_MS[TF]:
        return "Tiempo", price
    return None

def watch(st, data, prices, s, trend):
    """El estado solo cambia si el aviso se ha entregado; si falla, se reintenta en la vuelta siguiente."""
    d = -s                                  # dirección real de la operación
    side, icon = ("LONG", "🟢") if d == 1 else ("SHORT", "🔴")
    now = int(time.time() * 1000)
    pend, px = st["pending"], bot.px

    for sym, p in list(st["open"].items()):                  # 1) posiciones seguidas
        if sym not in prices:
            continue
        out = exit_of(p, prices[sym], data[sym][1] if sym in data else (), d, now)
        if not out:
            continue
        why, end = out
        r = ((end - p["entry"]) * d - p["entry"] * cfg.cost / 100) / abs(p["entry"] - p["sl"])
        rest = {k: v for k, v in st["open"].items() if k != sym}
        results = (st["results"] + [r])[-1000:]
        head = (f"⏰ CIERRA A MERCADO {side} {sym}: tiempo máximo ({r:+.2f}R)" if why == "Tiempo"
                else f"{'✅' if r > 0 else '❌'} {side} {sym} cerrada por {why}: {r:+.2f}R")
        if bot.send(f"{head}\n{bot.stats(dict(st, open=rest, results=results))}"):
            st["open"], st["results"] = rest, results

    for sym, p in list(pend.items()):                        # 2) órdenes STOP avisadas
        if sym not in prices:
            continue
        zones, candles = data.get(sym, (None, ()))
        touched = (prices[sym] - p["entry"]) * d >= 0 or any(
            ((h if d == 1 else l) - p["entry"]) * d >= 0 for t, o, h, l, c, v in candles if t >= p["t"])
        gone = zones is not None and p["key"] not in {key(sym, z) for z in zones}
        against = cfg.btc and trend == -d
        if touched:
            if bot.send(f"{icon} {side} ACTIVADA {sym}\nTu orden STOP de {px(p['entry'])} debería estar dentro.\n"
                        f"Comprueba SL {px(p['sl'])} y TP {px(p['tp'])}"):
                st["open"][sym] = {"side": d, "entry": p["entry"], "sl": p["sl"], "tp": p["tp"], "t": now}
                st["seen"][p["key"]] = "fin"
                del pend[sym]
        elif gone or against:
            why = "la línea ya no vale" if gone else "BTC en contra"
            if bot.send(f"🚫 CANCELA la orden STOP {side} {sym} de {px(p['entry'])} ({why})"):
                if gone:
                    st["seen"][p["key"]] = "fin"
                del pend[sym]

    if cfg.btc and trend != d:
        data = {}                                            # filtro BTC: no hay avisos nuevos
    for sym, (zones, _) in data.items():                     # 3) avisos nuevos
        if len(st["open"]) + len(pend) >= LIMIT:
            break
        if sym not in prices or sym in st["open"] or sym in pend:
            continue
        x = prices[sym]
        for z in zones:
            k = key(sym, z)
            if not z["armed"] or k in st["seen"] or not valid(z, z["atr"]):
                continue
            entry, sl, tp, _ = (v * s for v in plan(z, z["atr"]))
            size = bot.RISK / (abs(entry - sl) / entry + cfg.cost / 100)
            text = (f"{sym} ({TF}) línea {z['name']}\nEntrada: {px(entry)}\nSL: {px(sl)}\nTP: {px(tp)}\n"
                    f"Posición ≈ {size:.0f} USDT para arriesgar {bot.RISK:g}")
            past = (x - entry) * d
            if past >= 0:                                    # tocada sin aviso previo
                if past > LATE_R * abs(entry - sl):
                    st["seen"][k] = "fin"
                    continue
                if bot.send(f"{icon} {side} TOCADA (sin aviso previo)\n{text}"):
                    st["open"][sym] = {"side": d, "entry": entry, "sl": sl, "tp": tp, "t": now}
                    st["seen"][k] = "fin"
                break
            if -past <= NEAR * z["atr"]:
                if bot.send(f"⏳ PREPARA orden STOP (condicional) {side}\n{text}"):
                    pend[sym] = {"key": k, "entry": entry, "sl": sl, "tp": tp, "t": now}
                break
    st["seen"] = dict(list(st["seen"].items())[-2000:])

def live(side):
    s = -1 if side == "long" else 1           # LONG usa líneas rojas; SHORT, verdes
    bot.TOKEN = os.getenv(f"TELEGRAM_TOKEN_{side.upper()}") or bot.TOKEN
    bot.STATE = Path(env("DATA_DIR", ".")) / f"state_{side}_inv.json"
    bot.cfg.mode = f"líneas {side}"
    bot.TF = TF
    if not bot.TOKEN or not bot.CHAT:
        raise SystemExit("Faltan el token de Telegram y TELEGRAM_CHAT_ID")
    st = bot.load()
    st.setdefault("pending", {})
    data, trend, done, job, test = {}, 0, 0, None, None
    pool = ThreadPoolExecutor(2)      # escaneo y backtest aparte: los precios se siguen vigilando

    def ask_backtest(args):
        nonlocal test
        if test:
            bot.send("Ya hay un backtest en marcha")
            return
        days = max(1, min(int(args[0]), 30)) if args and args[0].isdigit() else 7
        test = pool.submit(report, s, days, TOP)
        bot.send(f"⏳ Backtest de {days} días con {TOP} pares. Tarda unos minutos.")

    bot.send(f"🤖 Bot {side.upper()} iniciado ({TF}). Máx. {LIMIT} a la vez.\n"
             "Comandos: /stats /abiertas /ping /backtest 7")
    while True:
        try:
            bar = int((time.time() * 1000 - 3000) // TF_MS[TF])
            if job is None and bar != done:
                job, done = pool.submit(scan_all, s, [*st["open"], *st["pending"]]), bar
            if job and job.done():
                finished, job = job, None
                data, trend = finished.result()
                bot.log.info("Escaneados %d | líneas %d | pendientes %d | abiertas %d", len(data),
                             sum(len(z) for z, _ in data.values()), len(st["pending"]), len(st["open"]))
            if test and test.done():
                finished, test = test, None
                error = finished.exception()
                bot.send(f"Backtest fallido: {error}" if error else finished.result())
            watch(st, data, exchange.prices(), s, trend)
            bot.commands(st, {"/backtest": ask_backtest})
            bot.save(st)
        except Exception:
            bot.log.exception("Fallo en el ciclo")
            time.sleep(5)
        time.sleep(2)

# ─────────── Backtest ───────────
def stats_line(name, rs):
    if not rs:
        return f"{name}: sin operaciones"
    total = peak = drop = 0
    for r in rs:
        total += r
        peak = max(peak, total)
        drop = max(drop, peak - total)
    return (f"{name}: {len(rs)} ops | acierto {100 * sum(r > 0 for r in rs) / len(rs):.0f}% | "
            f"media {total / len(rs):+.3f}R | neto {total:+.1f}R | peor caída {drop:.1f}R")

def portfolio(trades):
    """Como en vivo: una posición por par y no más de LIMIT a la vez."""
    busy, taken = {}, []
    for trade in sorted(trades):
        t_in, t_out, sym = trade[:3]
        busy = {k: v for k, v in busy.items() if v >= t_in}
        if sym not in busy and len(busy) < LIMIT:
            busy[sym] = t_out
            taken.append(trade)
    return taken

def report(s, days, top, progress=lambda n, sym: None):
    d = -s
    btc = exchange.klines("BTC-USDT", "15m", days * 96 + 999)
    closes, trends = [k[0] + TF_MS["15m"] for k in btc], trend_series(btc, "15m", cfg.ema)

    def btc_ok(t):                       # tendencia de la última vela de BTC ya cerrada en t
        i = bisect_right(closes, t) - 1
        return i >= 0 and trends[i] == d

    trades, span, failed = [], 0, 0
    for n, sym in enumerate(exchange.symbols(bot.MIN_VOL)[:top], 1):
        progress(n, sym)
        try:
            lv = levels(exchange.klines(sym, "1h", days * 24 + 360),
                        exchange.klines(sym, "5m", days * 288 + 300), s)
            c = exchange.klines(sym, TF, days * DAY // TF_MS[TF])
            if c:
                span = max(span, (c[-1][0] - c[0][0]) / DAY)
            trades += [(t_in, t_out, sym, name, r) for t_in, t_out, name, r in run(c, *lv, s)[1]]
        except Exception as e:
            bot.log.warning("%s: %s", sym, e)
            failed += 1
    plain, filtered = portfolio(trades), portfolio([x for x in trades if btc_ok(x[0])])
    main = filtered if cfg.btc else plain
    rs = [x[4] for x in main]
    cut = int(len(rs) * 0.7)
    lines = [f"📊 Backtest {'LONG' if d == 1 else 'SHORT'} {TF} | {top} pares | {span:.1f} días | máx. {LIMIT} a la vez",
             stats_line("Sin filtro BTC", [x[4] for x in plain]),
             stats_line("Con filtro BTC", [x[4] for x in filtered]),
             f"\nDetalle {'con' if cfg.btc else 'sin'} filtro (tu ajuste actual):",
             stats_line("70% inicial", rs[:cut]), stats_line("30% final", rs[cut:])]
    lines += [stats_line(f"Línea {name}", [x[4] for x in main if x[3] == name]) for name in NAMES]
    if failed:
        lines.append(f"Pares sin datos: {failed}")
    return "\n".join(lines)

def backtest():
    a = argparse.ArgumentParser()
    a.add_argument("side", choices=("long", "short"))
    a.add_argument("--top", type=int, default=TOP)
    a.add_argument("--days", type=int, default=10)
    args = a.parse_args()
    text = report(-1 if args.side == "long" else 1, args.days, args.top,
                  lambda n, sym: print(f"\r{n}/{args.top} {sym}          ", end="", flush=True))
    print("\n" + text)

if __name__ == "__main__":
    backtest()
