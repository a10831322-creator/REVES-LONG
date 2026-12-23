"""Telegram en hilos aparte: los comandos responden aunque se esté escaneando
y un aviso que falla se reintenta en lugar de perderse."""
import json, logging, threading, time
from pathlib import Path
import requests

log = logging.getLogger("tg")
_cond = threading.Condition()
_queue, _file, _token, _chat = [], None, "", ""

def api(method, http_timeout=20, **data):
    """Respuesta de Telegram como dict. Nunca lanza excepciones ni escribe el token en el log."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{_token}/{method}", json=data, timeout=http_timeout)
        return r.json()
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error_code": 0, "description": type(e).__name__}

def _persist():
    if _file:
        try:
            _file.parent.mkdir(parents=True, exist_ok=True)
            tmp = _file.with_suffix(".tmp")
            tmp.write_text(json.dumps(_queue))
            tmp.replace(_file)
        except OSError as e:
            log.error("No se pudo guardar la cola: %s", e)

def send(text, ttl=None):
    """Encola un mensaje. Con `ttl` (segundos), si llega tarde se marca como NO operable."""
    with _cond:
        _queue.append({"text": text[:4000], "until": time.time() + ttl if ttl else None})
        del _queue[:-200]
        _persist()
        _cond.notify()
    return True

def deliver_one():
    """Intenta entregar el primer mensaje de la cola. Devuelve los segundos a esperar."""
    with _cond:
        if not _queue:
            return 0
        m = _queue[0]
    text = m["text"]
    if m["until"] and time.time() > m["until"]:
        text = "⚠️ AVISO RETRASADO, NO ENTRAR\n" + text
    j = api("sendMessage", chat_id=_chat, text=text)
    if not j.get("ok"):
        code = j.get("error_code", 0)
        log.error("sendMessage: %s %s", code, j.get("description"))
        if code == 429:
            return j.get("parameters", {}).get("retry_after", 5)
        if code not in (400, 403):        # red o servidor: se reintenta
            return 5
    with _cond:                           # entregado, o rechazado sin remedio
        if _queue and _queue[0] is m:
            _queue.pop(0)
            _persist()
    return 1                              # máx. ~1 mensaje por segundo al mismo chat

def _sender():
    while True:
        with _cond:
            while not _queue:
                _cond.wait()
        try:
            time.sleep(deliver_one())
        except Exception:
            log.exception("Fallo al enviar")
            time.sleep(5)

def parse(update):
    """Comando ('/ping') si viene del chat autorizado; si no, None."""
    msg = update.get("message") or update.get("channel_post") or {}
    words = (msg.get("text") or "").split()
    if not words or str(msg.get("chat", {}).get("id")) != _chat:
        return None
    return words[0].split("@")[0].lower()

def _receiver(handler):
    offset = 0
    while True:
        try:
            j = api("getUpdates", http_timeout=40, offset=offset, timeout=30)
            if not j.get("ok"):
                code = j.get("error_code", 0)
                if code == 409:
                    log.error("Otra copia del bot usa este token. Deja UNA sola réplica y un token por bot.")
                else:
                    log.error("getUpdates: %s %s", code, j.get("description"))
                time.sleep(10)
                continue
            for u in j["result"]:
                offset = u["update_id"] + 1
                cmd = parse(u)
                reply = handler(cmd) if cmd else None
                if reply:
                    send(reply)
        except Exception:
            log.exception("Fallo al leer comandos")
            time.sleep(10)

def setup(token, chat, queue_file=None):
    global _token, _chat, _file
    _token, _chat = token.strip().strip("\"'"), str(chat).strip().strip("\"'")
    _file = Path(queue_file) if queue_file else None
    if _file and _file.exists():
        try:
            _queue[:] = json.loads(_file.read_text())
        except (OSError, ValueError):
            log.warning("Cola de mensajes ilegible; se descarta")

def start(token, chat, handler, queue_file=None):
    """Comprueba token y chat (con un error claro si fallan) y arranca los hilos."""
    setup(token, chat, queue_file)
    for method, data, hint in (
            ("getMe", {}, "Token no válido: cópialo otra vez desde @BotFather."),
            ("sendChatAction", {"chat_id": _chat, "action": "typing"},
             "Chat no válido: abre tu bot, pulsa Iniciar y revisa TELEGRAM_CHAT_ID.")):
        j = api(method, **data)
        if not j.get("ok"):
            if j.get("error_code") in (400, 401, 403, 404):
                raise SystemExit(f"Telegram: {hint} ({j.get('description')})")
            log.warning("%s: %s (se seguirá intentando)", method, j.get("description"))
    api("deleteWebhook")                  # con un webhook activo getUpdates no funciona
    api("setMyCommands", commands=[{"command": c, "description": d} for c, d in
        (("stats", "Resultados"), ("abiertas", "Operaciones abiertas"), ("ping", "Estado del bot"))])
    threading.Thread(target=_sender, daemon=True).start()
    threading.Thread(target=_receiver, args=(handler,), daemon=True).start()
