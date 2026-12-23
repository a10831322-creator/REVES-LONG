"""Atrapados: detecta la trampa y da señal cuando el precio VUELVE a la línea.
La misma función se usa en vivo y en el backtest. Velas: (t_ms, o, h, l, c, v), solo cerradas."""
from dataclasses import dataclass
import os

def env(name, default):
    """Variable de entorno con el tipo de `default`. Si está vacía, usa `default`."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    if name.endswith("_FILTER"):      # interruptores: admiten también true/false y si/no
        raw = {"true": "1", "si": "1", "sí": "1", "false": "0", "no": "0"}.get(raw.lower(), raw)
    try:
        return type(default)(raw)
    except ValueError:
        raise SystemExit(f"Variable {name}={raw!r} no válida (ejemplo correcto: {default})")

@dataclass
class Cfg:
    mode: str = env("ENTRY_MODE", "ruptura")   # ruptura | rechazo
    look: int = env("TRAP_LOOKBACK", 30)
    bars: int = env("TRAP_BARS", 5)
    vol: float = env("TRAP_VOL", 1.2)
    buf: float = env("BUFFER_ATR", 0.10)
    away: float = env("AWAY_ATR", 0.5)
    life: int = env("ZONE_LIFE", 120)
    rr: float = env("RR", 1.5)
    ema: int = env("TREND_EMA", 50)
    trend: int = env("TREND_FILTER", 1)
    entry_vol: float = env("ENTRY_VOL", 1.0)
    cost: float = env("COST_PCT", 0.15)        # ida y vuelta, % del precio
    max_cost_r: float = env("MAX_COST_R", 0.25)
    max_hold: int = env("MAX_HOLD", 48)
    max_open: int = env("MAX_OPEN", 10)
    max_signals: int = env("MAX_SIGNALS", 5)    # por ciclo
    max_side: int = env("MAX_SIDE", 4)          # abiertas en la misma dirección; 0 = sin límite
    btc: int = env("BTC_FILTER", 0)             # 1 = solo a favor de la tendencia de BTC

TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
HTF = {"5m": "30m", "15m": "1h", "30m": "4h", "1h": "4h"}

def trend_series(c, tf, period):
    """+1/-1 según la EMA del timeframe superior, usando solo velas superiores ya cerradas."""
    step, htf = TF_MS[tf], TF_MS[HTF[tf]]
    out, ema, n, cur, k = [], None, 0, 0, 2 / (period + 1)
    for t, o, h, l, close, v in c:
        if (t + step) % htf == 0:   # esta vela cierra la vela superior
            ema = close if ema is None else ema + k * (close - ema)
            n += 1
            cur = (1 if close > ema else -1) if n >= period else 0
        out.append(cur)
    return out

def btc_trend(candles, tf, cfg):
    """{t: +1/-1/0} con la tendencia de BTC en cada vela."""
    return dict(zip((k[0] for k in candles), trend_series(candles, tf, cfg.ema)))

def find_signals(c, tf, cfg):
    signals, zones, pend = [], [], {}
    trend = trend_series(c, tf, cfg.ema)
    atr = None
    day, dh, dl, pdh, pdl = None, None, None, None, None
    for i, (t, o, h, l, close, v) in enumerate(c):
        pc = c[i - 1][4] if i else close
        tr = max(h - l, abs(h - pc), abs(l - pc))
        atr = tr if atr is None else (atr * 13 + tr) / 14
        d = t // 86_400_000
        if d != day:
            pdh, pdl, day, dh, dl = dh, dl, d, h, l
        else:
            dh, dl = max(dh, h), min(dl, l)
        if i < max(cfg.look, 20) + 1 or atr <= 0:
            continue
        vol_avg = sum(x[5] for x in c[i - 20:i]) / 20

        # 1) Señales: el precio vuelve a la línea
        for z in zones[:]:
            up, line = z["up"], z["line"]        # up=True: compradores atrapados
            if i - z["born"] > cfg.life or (cfg.mode == "rechazo" and (close > z["ext"] if up else close < z["ext"])):
                zones.remove(z)
                continue
            if not z["armed"]:                   # primero debe alejarse de la línea
                z["armed"] = close < line - cfg.away * atr if up else close > line + cfg.away * atr
                continue
            if cfg.mode == "ruptura":            # traspasa la línea y cierra al otro lado
                side = 1 if up else -1
                hit = (close - line) * side > cfg.buf * atr and (close - o) * side > 0
            else:                                # la toca y la rechaza
                side = -1 if up else 1
                touch = h >= line if up else l <= line
                hit = touch and (close - line) * side > 0 and (close - o) * side > 0
            if not hit:
                continue
            zones.remove(z)                      # una sola señal por zona
            recent = c[max(0, i - 4):i + 1]
            if side == 1:
                sl = min(x[3] for x in recent) - 0.3 * atr
            else:
                sl = max(x[2] for x in recent) + 0.3 * atr
            risk = min(max(abs(close - sl), 0.6 * atr), 2.5 * atr)
            if cfg.trend and trend[i] != side:
                continue
            if v < cfg.entry_vol * vol_avg or close * cfg.cost / 100 / risk > cfg.max_cost_r:
                continue
            signals.append({"i": i, "t": t, "side": side, "entry": close, "line": line,
                            "sl": close - side * risk, "tp": close + side * risk * cfg.rr})

        # 2) Trampas nuevas
        prev = c[i - cfg.look:i]
        levels = {True: [max(x[2] for x in prev), pdh], False: [min(x[3] for x in prev), pdl]}
        for up in (True, False):
            p = pend.get(up)
            if p:
                p["ext"] = max(p["ext"], h) if up else min(p["ext"], l)
                back = close < p["line"] - cfg.buf * atr if up else close > p["line"] + cfg.buf * atr
                if back:
                    zones.append({"up": up, "line": p["line"], "ext": p["ext"], "born": i, "armed": False})
                    del pend[up]
                elif i - p["born"] >= cfg.bars:
                    del pend[up]
            elif v >= cfg.vol * vol_avg:
                broken = [x for x in levels[up] if x is not None and
                          (pc <= x < close if up else close < x <= pc)]
                if broken:
                    pend[up] = {"line": max(broken) if up else min(broken), "ext": h if up else l, "born": i}
    return signals

def outcome(sig, candles_after, cfg):
    """(resultado en R neto, motivo, velas) o None si sigue abierta. SL y TP en la misma vela = SL."""
    side, entry = sig["side"], sig["entry"]
    risk = abs(entry - sig["sl"])
    cost = entry * cfg.cost / 100 / risk
    for n, (t, o, h, l, c, v) in enumerate(candles_after, 1):
        if (l <= sig["sl"]) if side == 1 else (h >= sig["sl"]):
            gap = min(o, sig["sl"]) if side == 1 else max(o, sig["sl"])
            return (gap - entry) * side / risk - cost, "SL", n
        if (h >= sig["tp"]) if side == 1 else (l <= sig["tp"]):
            return cfg.rr - cost, "TP", n
        if n >= cfg.max_hold:
            return (c - entry) * side / risk - cost, "Tiempo", n
    return None
