"""Entrada A FAVOR de la ruptura de la línea, al PRIMER retorno. LONG: línea roja. SHORT: línea verde.
Avisa por Telegram; NO abre órdenes.
    python bot_long.py | python bot_short.py
    python lineas.py long|short --top 20 --days 10      (backtest)"""
import argparse, os, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import bot, exchange
from strategy import Cfg, TF_MS, env

DAY = 86_400_000
TF = env("LINE_TF", "1m")
TOP = env("MAX_SYMBOLS", 40)
NEAR = env("NEAR_ATR", 0.3)     # aviso previo para poner la orden límite
cfg = Cfg()

def levels(h1, m5, s):
    """{día: [mín ayer, anteayer, semana pasada]} y {día: mín primeros 5 min}. s=-1 usa máximos en espejo."""
    days, weeks = {}, {}
    for t, o, h, l, c, v in h1:
        x, d = (l if s == 1 else -h), t // DAY
        for table, key in ((days, d), (weeks, (d + 3) // 7)):     # semana de lunes a domingo, UTC
            table[key] = min(x, table.get(key, x))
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
        prev_atr, atr = atr, tr if atr is None else (atr * 13 + tr) / 14
        if i < cfg.look + 1 or atr <= 0:
            continue
        for z in zones[:]:
            if i - z["born"] > cfg.life:
                zones.remove(z)
            elif z["armed"] and l <= z["line"]:            # primer toque: orden límite ejecutada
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
        for name, level in zip(("local", "ayer", "anteayer", "semana", "5m"), found):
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
    """(t, R neto) o None. Si SL y TP caen en la misma vela, cuenta SL; en la vela de entrada no cuenta TP."""
    entry, sl, tp, risk = plan(z, z["atr"])
    entry = min(entry, first_open)
    cost = abs(entry) * cfg.cost / 100 / risk
    for n, (t, o, h, l, c, v) in enumerate(after):
        if h >= sl:
            return t, (entry - (max(o, sl) if n else sl)) / risk - cost
        if n and l <= tp:
            return t, (entry - tp) / risk - cost
        if n + 1 >= cfg.max_hold:
            return t, (entry - c) / risk - cost
    return None

# ─────────── En vivo ───────────
cache = {}

def scan(sym, s):
    try:
        day = int(time.time() * 1000) // DAY
        hit = cache.get(sym)
        if not hit or hit[0] != day:
            lv = levels(exchange.klines(sym, "1h", 400), exchange.klines(sym, "5m", 300), s)
            if day in lv[1]:                  # guarda solo si ya cerraron los primeros 5 min
                cache[sym] = (day, lv)
        else:
            lv = hit[1]
        c = exchange.klines(sym, TF, 1000)
        return sym, run(c, *lv, s)[0]
    except Exception as e:
        bot.log.warning("%s: %s", sym, e)
        return sym, []

def watch(st, zones, prices, s):
    d = -s                                  # dirección real de la operación
    side = "LONG" if d == 1 else "SHORT"
    now = int(time.time() * 1000)
    for sym, p in list(st["open"].items()):
        if sym not in prices:
            continue
        x, risk = prices[sym], abs(p["entry"] - p["sl"])
        why = ("SL" if (x - p["sl"]) * d <= 0 else "TP" if (x - p["tp"]) * d >= 0
               else "Tiempo" if now - p["t"] >= cfg.max_hold * TF_MS[TF] else None)
        if why:
            end = p["sl"] if why == "SL" else p["tp"] if why == "TP" else x
            r = (end - p["entry"]) * d / risk - p["entry"] * cfg.cost / 100 / risk
            st["results"] = (st["results"] + [r])[-1000:]
            del st["open"][sym]
            bot.send(f"{'✅' if r > 0 else '❌'} {side} {sym} cerrada por {why}: {r:+.2f}R\n{bot.stats(st)}")
    for sym, zs in zones.items():
        if sym not in prices:
            continue
        x = prices[sym] * s
        for z in zs:
            key = f"{sym}|{z['t']}|{z['line']}"
            if not z["armed"] or st["seen"].get(key) == "fin" or not valid(z, z["atr"]):
                continue
            if sym in st["open"] or len(st["open"]) >= cfg.max_open:
                continue
            entry, sl, tp, risk = (v * s for v in plan(z, z["atr"]))
            size = bot.RISK / (abs(risk) / entry + cfg.cost / 100)
            text = (f"{sym} ({TF}) línea {z['name']}\nEntrada: {entry:g}\nSL: {sl:g}\nTP: {tp:g}\n"
                    f"Posición ≈ {size:.0f} USDT para arriesgar {bot.RISK:g}")
            if x <= z["line"]:
                late = (z["line"] - x) / abs(risk) > 0.25          # el precio ya se escapó
                if not late and bot.send(f"{'🟢' if d == 1 else '🔴'} {side} TOCADA\n{text}"):
                    st["open"][sym] = {"side": d, "entry": entry, "sl": sl, "tp": tp, "t": now}
                st["seen"][key] = "fin"               # solo el primer toque
            elif x - z["line"] <= NEAR * z["atr"] and key not in st["seen"]:
                if bot.send(f"⏳ Prepara orden STOP (condicional) {side}\n{text}"):
                    st["seen"][key] = "avisada"
    st["seen"] = dict(list(st["seen"].items())[-2000:])

def live(side):
    s = -1 if side == "long" else 1           # LONG usa líneas rojas; SHORT, verdes
    bot.TOKEN = os.getenv(f"TELEGRAM_TOKEN_{side.upper()}") or bot.TOKEN
    bot.STATE = Path(env("DATA_DIR", ".")) / f"state_{side}_inv.json"
    bot.cfg.mode = f"líneas {side}"
    bot.TF = TF
    if not bot.TOKEN or not bot.CHAT:
        raise SystemExit("Faltan el token de Telegram y TELEGRAM_CHAT_ID")
    st, zones, done = bot.load(), {}, 0
    bot.send(f"🤖 Bot {side.upper()} iniciado ({TF})")
    while True:
        try:
            bar = int((time.time() * 1000 - 3000) // TF_MS[TF])
            if bar != done:
                syms = exchange.symbols(bot.MIN_VOL)[:TOP]
                with ThreadPoolExecutor(8) as pool:
                    zones = dict(pool.map(lambda x: scan(x, s), syms))
                done = bar
            watch(st, zones, exchange.prices(), s)
            bot.commands(st)
            bot.save(st)
        except Exception:
            bot.log.exception("Fallo en el ciclo")
            time.sleep(20)
        time.sleep(2)

# ─────────── Backtest ───────────
def backtest():
    a = argparse.ArgumentParser()
    a.add_argument("side", choices=("long", "short"))
    a.add_argument("--top", type=int, default=20)
    a.add_argument("--days", type=int, default=10)
    args = a.parse_args()
    s, tr = -1 if args.side == "long" else 1, []
    for n, sym in enumerate(exchange.symbols(0)[:args.top], 1):
        print(f"\r{n}/{args.top} {sym}          ", end="", flush=True)
        try:
            lv = levels(exchange.klines(sym, "1h", args.days * 24 + 360),
                        exchange.klines(sym, "5m", args.days * 288 + 300), s)
            tr += run(exchange.klines(sym, TF, args.days * DAY // TF_MS[TF]), *lv, s)[1]
        except RuntimeError as e:
            print(e)
    tr.sort()
    cut = int(len(tr) * 0.7)
    for name, part in (("70% inicial", tr[:cut]), ("30% final", tr[cut:])):
        r = [x for _, x in part]
        if r:
            print(f"\n{name}: ops {len(r)} | acierto {100 * sum(x > 0 for x in r) / len(r):.1f}% | "
                  f"media {sum(r) / len(r):+.3f}R | neto {sum(r):+.1f}R")
        else:
            print(f"\n{name}: sin operaciones")

if __name__ == "__main__":
    backtest()
