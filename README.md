# Bot LONG de línea (BingX, solo cripto)

VERSIÓN INVERTIDA: avisa de LONG cuando el precio vuelve por primera vez a la línea roja (compradores atrapados), desde abajo. Usa orden STOP (condicional), no límite. **No abre órdenes.**

## Mensajes
- ⏳ PREPARA: pon en BingX una orden STOP (condicional) con esa entrada, SL y TP.
- 🟢 ACTIVADA: esa orden ya debería estar dentro. Comprueba SL y TP.
- 🚫 CANCELA: borra la orden STOP.
- 🟢 TOCADA: llegó sin aviso previo.
- ⏰ CIERRA A MERCADO: se acabó el tiempo máximo (`MAX_HOLD` velas); cierra tú la posición.

## Ajustes (Variables de Railway)
- `NEAR_ATR=1`: antelación del aviso PREPARA.
- `MAX_SIDE=4`: máximo de posiciones más órdenes pendientes (0 = solo manda `MAX_OPEN`).
- `BTC_FILTER=0`: con 1, solo avisa si BTC (EMA 50 de 1h) va a favor.

## Instalación en Railway
1. Sube el contenido de esta carpeta a un repositorio privado (incluidos los archivos que empiezan por punto).
2. New Project -> Deploy from GitHub repo.
3. Variables: las de `.env.example`. El token es de un bot creado con @BotFather; usa uno distinto para cada bot.
4. Añade un Volume en `/data` y deja una sola réplica.

Para el chat ID: escribe un mensaje a tu bot y abre `https://api.telegram.org/bot<TOKEN>/getUpdates`.

## Backtest
En Telegram: `/backtest 7` (días, máximo 30). O en tu ordenador:

    pip install -r requirements.txt
    python lineas.py long --top 40 --days 10

Comandos en Telegram: /stats /abiertas /ping /backtest 7
