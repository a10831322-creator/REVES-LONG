"""Bot de señales: escanea BingX al cierre de cada vela y avisa por Telegram. NO abre órdenes."""
import json, logging, math, os, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import requests
import exchange
from strategy import Cfg, TF_MS, env, btc_trend, find_signals, outcome

# Railway pinta en rojo todo lo que va a stderr: ahí solo los errores
_info, _errors = logging.StreamHandler(sys.stdout), logging.StreamHandler()
_info.addFilter(lambda record: record.levelno < logging.ERROR)
_errors.setLevel(logging.ERROR)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[_info, _errors])
log = logging.getLogger("bot")
TOKEN, CHAT = os.getenv("TELEGRAM_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
TF = env("TIMEFRAME", "15m")
MIN_VOL = env("MIN_VOLUME_USDT", 2_000_000.0)
RISK = env("RISK_USDT", 10.0)
MAX_DRIFT_R = env("MAX_DRIFT_R", 0.25)   # no avisar si el precio ya se escapó
STATE = Path(env("DATA_DIR", ".")) / "state.json"
cfg = Cfg()

def load():
    try:
        return json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"open": {}, "seen": {}, "results": [], "offset": 0}

def save(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE)

http = requests.Session()     # reutiliza la conexión: menos cortes
_fails = 0

def telegram(method, **data):
    """Los envíos se reintentan; getUpdates no, porque se repite solo a los pocos segundos."""
    global _fails
    poll = method == "getUpdates"
    for attempt in range(1 if poll else 4):
        if attempt:
            time.sleep(2 ** attempt)
        try:
            r = http.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=data, timeout=20)
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            err = type(e).__name__          # sin mostrar el token
            continue
        if r.ok:
            _fails = 0
            return j["result"]
        err = f'{r.status_code} {j.get("description", "")}'
        if r.status_code == 429:
            time.sleep(min(j.get("parameters", {}).get("retry_after", 5), 30))
        elif r.status_code < 500:
            break
    _fails += 1
    if not poll or _fails % 5 == 0:         # un corte suelto al leer comandos no importa
        log.error("Telegram %s: %s", method, err)
    return None

def px(x):
    """Precio con 6 cifras, sin notación científica."""
    return f"{x:.{max(0, 5 - math.floor(math.log10(abs(x))))}f}" if x else "0"

def send(text):
    return telegram("sendMessage", chat_id=CHAT, text=text)

def stats(s):
    r = [x for x in s["results"]]
    if not r:
        return f"Sin operaciones cerradas. Abiertas: {len(s['open'])}"
    wins = sum(x for x in r if x > 0)
    loss = -sum(x for x in r if x <= 0)
    pf = f"{wins / loss:.2f}" if loss else "-"
    return (f"Cerradas {len(r)} | acierto {100 * sum(x > 0 for x in r) / len(r):.0f}% | "
            f"neto {sum(r):+.2f}R | PF {pf} | abiertas {len(s['open'])}")

def commands(s, extra=None):
    for u in telegram("getUpdates", offset=s["offset"], timeout=0) or []:
        s["offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != CHAT:
            continue
        words = msg.get("text", "").split() or [""]
        cmd = words[0].split("@")[0]
        if extra and cmd in extra:
            extra[cmd](words[1:])
        elif cmd == "/stats":
            send(stats(s))
        elif cmd == "/abiertas":
            rows = [f"{k} {'LONG' if v['side'] == 1 else 'SHORT'} @ {px(v['entry'])}" for k, v in s["open"].items()]
            rows += [f"{k} orden STOP pendiente @ {px(v['entry'])}" for k, v in s.get("pending", {}).items()]
            send("\n".join(rows) or "Ninguna")
        elif cmd == "/ping":
            send(f"Activo. {TF} modo {cfg.mode} | filtro BTC {cfg.btc} | máx. por lado {cfg.max_side}")

def track(s):
    for sym, sig in list(s["open"].items()):
        try:
            after = [k for k in exchange.klines(sym, TF, 1000) if k[0] > sig["t"]]
        except RuntimeError as e:
            log.warning(e)
            continue
        res = outcome(sig, after, cfg)
        if res:
            r, why, _ = res
            s["results"] = (s["results"] + [r])[-1000:]
            del s["open"][sym]
            send(f"{'✅' if r > 0 else '❌'} {sym} cerrada por {why}: {r:+.2f}R\n{stats(s)}")

def scan_one(sym):
    try:
        c = exchange.klines(sym, TF, 1000)
        if len(c) < 250 or time.time() * 1000 - c[-1][0] > 2 * TF_MS[TF]:
            return None
        sigs = find_signals(c, TF, cfg)
        if sigs and sigs[-1]["i"] == len(c) - 1:    # solo la vela recién cerrada
            return sym, sigs[-1]
    except Exception as e:
        log.warning("%s: %s", sym, e)
    return None

def message(sym, g):
    risk_pct = abs(g["entry"] - g["sl"]) / g["entry"]
    size = RISK / (risk_pct + cfg.cost / 100)
    kind = "compradores" if (g["side"] == 1) == (cfg.mode == "ruptura") else "vendedores"
    return (f"{'🟢 LONG' if g['side'] == 1 else '🔴 SHORT'} {sym} ({TF})\n"
            f"Precio vuelve a la línea de {kind} atrapados ({cfg.mode})\n"
            f"Línea: {px(g['line'])}\nEntrada: {px(g['entry'])}\nSL: {px(g['sl'])}\nTP: {px(g['tp'])}\n"
            f"R:R {cfg.rr:g} | posición ≈ {size:.0f} USDT para arriesgar {RISK:g}")

def cycle(s):
    track(s)
    syms = exchange.symbols(MIN_VOL)
    with ThreadPoolExecutor(8) as pool:
        found = [x for x in pool.map(scan_one, syms) if x]   # conserva el orden por volumen
    if cfg.btc and found:
        btc = btc_trend(exchange.klines("BTC-USDT", TF, 1000), TF, cfg)
        found = [(sym, g) for sym, g in found if btc.get(g["t"]) == g["side"]]
    sent = 0
    for sym, g in found:
        if sent >= cfg.max_signals or len(s["open"]) >= cfg.max_open:
            break
        if cfg.max_side and sum(v["side"] == g["side"] for v in s["open"].values()) >= cfg.max_side:
            continue
        if sym in s["open"] or s["seen"].get(sym) == g["t"]:
            continue
        try:
            price = exchange.price(sym)
        except (RuntimeError, KeyError, TypeError, ValueError) as e:
            log.warning("%s: %s", sym, e)
            continue
        drift = (price - g["entry"]) * g["side"] / abs(g["entry"] - g["sl"])   # en R
        if drift <= -1 or drift > MAX_DRIFT_R:       # ya tocó el SL o llega tarde
            continue
        if send(message(sym, g)):
            s["open"][sym], s["seen"][sym] = g, g["t"]
            sent += 1
            save(s)
    log.info("Escaneados %d | señales %d | enviadas %d", len(syms), len(found), sent)

def main():
    if not TOKEN or not CHAT:
        raise SystemExit("Faltan TELEGRAM_TOKEN y TELEGRAM_CHAT_ID")
    if TF not in ("5m", "15m", "30m", "1h"):
        raise SystemExit("TIMEFRAME debe ser 5m, 15m, 30m o 1h")
    s = load()
    for sym in [k for k in s["open"] if not exchange.is_crypto(k)]:
        del s["open"][sym]     # quita acciones, etc. abiertas por la versión anterior
    save(s)
    send(f"🤖 Bot iniciado: {TF}, modo {cfg.mode}. Comandos: /stats /abiertas /ping")
    done = 0
    while True:
        step = TF_MS[TF]
        bar = int((time.time() * 1000 - 5000) // step)
        if bar != done:
            try:
                cycle(s)
                done = bar
            except Exception:
                log.exception("Fallo en el ciclo")
                time.sleep(30)
        commands(s)
        save(s)
        time.sleep(5)

if __name__ == "__main__":
    main()
