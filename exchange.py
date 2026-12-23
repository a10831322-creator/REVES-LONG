"""Datos públicos de BingX (perpetuos USDT-M). No necesita API key."""
import threading, time
import requests
from strategy import TF_MS

BASE = "https://open-api.bingx.com"
# BingX TradFi: acciones (NCSK), índices (NCSI), materias primas (NCCO) y divisas (NCFX)
NO_CRYPTO = ("NCSK", "NCSI", "NCCO", "NCFX")
_lock, _next = threading.Lock(), 0.0

def _get(path, params=None):
    global _next
    for attempt in range(4):
        with _lock:                      # máx. ~8 peticiones por segundo
            wait = _next - time.time()
            if wait > 0:
                time.sleep(wait)
            _next = time.time() + 0.125
        try:
            r = requests.get(BASE + path, params=params, timeout=15)
            r.raise_for_status()
            j = r.json()
            if j.get("code") == 0:
                return j.get("data") or []
            err = f'{j.get("code")} {j.get("msg")}'
        except (requests.RequestException, ValueError) as e:
            err = str(e)
        if attempt < 3:
            time.sleep(2 ** attempt)
    raise RuntimeError(f"BingX {path}: {err}")

def is_crypto(symbol):
    return not symbol.startswith(NO_CRYPTO)

def price(symbol):
    """Último precio negociado (no el cierre de la última vela)."""
    return float(_get("/openApi/swap/v1/ticker/price", {"symbol": symbol})["price"])

def symbols(min_volume):
    """Pares cripto USDT activos, ordenados por volumen de 24 h."""
    active = {x["symbol"] for x in _get("/openApi/swap/v2/quote/contracts")
              if x["symbol"].endswith("-USDT") and is_crypto(x["symbol"]) and str(x.get("status", 1)) == "1"}
    vols = {x["symbol"]: float(x.get("quoteVolume") or 0) for x in _get("/openApi/swap/v2/quote/ticker")}
    return sorted((s for s in active if vols.get(s, 0) >= min_volume), key=lambda s: -vols.get(s, 0))

def klines(symbol, tf, total=1000):
    """Últimas `total` velas CERRADAS, de antigua a reciente."""
    rows, end = {}, None
    while len(rows) < total:
        p = {"symbol": symbol, "interval": tf, "limit": min(1000, total - len(rows) + 1)}
        if end:
            p["endTime"] = end
        data = _get("/openApi/swap/v3/quote/klines", p)
        before = len(rows)
        for k in data:
            t = int(k["time"])
            if t + TF_MS[tf] <= time.time() * 1000:
                rows[t] = (t, float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]), float(k["volume"]))
        if len(rows) == before:
            break
        end = min(rows) - 1
    return [rows[t] for t in sorted(rows)][-total:]

def prices():
    """{símbolo: último precio} de todos los pares, en una sola petición."""
    return {x["symbol"]: float(x["price"]) for x in _get("/openApi/swap/v1/ticker/price")}
