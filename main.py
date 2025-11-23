import os
import threading
import time
import sqlite3
from datetime import datetime

import requests
from flask import Flask, request, render_template, redirect, url_for, Response

from dotenv import load_dotenv
import openai

app = Flask(__name__)

# --------- Config & globals ---------
DB_FILE = "signals.db"

scanner_status = "⏸️ Остановлен"
last_signals = []
scanner_thread = None
scanner_lock = threading.Lock()

# Load env (for local .env, on Render env vars приходят из панели)
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("CHAT_ID", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

if OPENAI_API_KEY:
    openai.api_key = OPENAI_API_KEY


# --------- DB helpers ---------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                name TEXT,
                price REAL,
                change REAL,
                kind TEXT,
                ai_comment TEXT
        )"""
    )
    conn.commit()
    conn.close()


def save_signal_to_db(name, price, change, kind, ai_comment=None):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "INSERT INTO signals (ts, name, price, change, kind, ai_comment) VALUES (?, ?, ?, ?, ?, ?)",
        (datetime.utcnow().isoformat(), name, price, change, kind, ai_comment),
    )
    conn.commit()
    conn.close()


# --------- Telegram helpers ---------
def send_telegram(token, chat_id, message):
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        requests.post(url, json={"chat_id": chat_id, "text": message})
    except Exception:
        pass


# --------- OpenAI helpers ---------
def ai_comment_for_signal(name, price, change):
    if not OPENAI_API_KEY:
        return None
    try:
        prompt = (
            f"Кратко оцени ситуацию по монете {name}. "
            f"Текущая цена: {price}. Изменение за 24ч: {change:.2f}%. "
            "Напиши 1–2 коротких предложения на русском, без дисклеймеров, в неформальном стиле. "
            "Не давай финансовых советов, просто опиши, что происходит."
        )
        resp = openai.ChatCompletion.create(
            model="gpt-3.5-turbo",
            messages=[
                {"role": "system", "content": "Ты помогаешь кратко и по делу описывать рыночные движения криптовалют."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=80,
            temperature=0.7,
        )
        return resp["choices"][0]["message"]["content"].strip()
    except Exception:
        return None


# --------- Scanner core ---------
def fetch_trending():
    url = "https://api.coingecko.com/api/v3/search/trending"
    data = requests.get(url, timeout=15).json()
    return data.get("coins", [])


def process_coin(coin, send_to_telegram=True):
    global last_signals

    item = coin.get("item", {})
    name = item.get("name")
    data = item.get("data") or {}
    price = data.get("price") or 0
    change_info = data.get("price_change_percentage_24h") or {}
    change = change_info.get("usd")

    if change is None:
        return

    # classify
    kind = None
    if change >= 10:
        kind = "pump"
        emoji = "🚀"
    elif change <= -10:
        kind = "dump"
        emoji = "🔻"
    else:
        return  # неинтересно

    signal = f"{emoji} {name}: ${price} ({change:+.1f}%)"

    ai_text = ai_comment_for_signal(name, price, change)
    if ai_text:
        full_signal = f"{signal}\n💡 AI: {ai_text}"
    else:
        full_signal = signal

    # memory
    last_signals.append(full_signal)
    last_signals = last_signals[-20:]

    # db
    save_signal_to_db(name, price, change, kind, ai_text)

    # telegram
    if send_to_telegram:
        send_telegram(TELEGRAM_TOKEN, CHAT_ID, full_signal)


def scanner_loop():
    global scanner_status
    while True:
        if scanner_status != "🟢 Работает":
            break
        try:
            coins = fetch_trending()
            for coin in coins[:5]:
                process_coin(coin, send_to_telegram=True)
            # 5 минут
            for _ in range(300):
                if scanner_status != "🟢 Работает":
                    break
                time.sleep(1)
        except Exception:
            # при ошибке — подождать минуту
            for _ in range(60):
                if scanner_status != "🟢 Работает":
                    break
                time.sleep(1)


def ensure_scanner_thread():
    global scanner_thread
    with scanner_lock:
        if scanner_thread is None or not scanner_thread.is_alive():
            scanner_thread = threading.Thread(target=scanner_loop, daemon=True)
            scanner_thread.start()


# --------- Settings helpers ---------
def save_env_file(token, chat_id, openai_key):
    # Не перезаписываем уже существующие переменные окружения Render,
    # но локально .env поможет.
    lines = []
    if token:
        lines.append(f"TELEGRAM_TOKEN={token}")
    if chat_id:
        lines.append(f"CHAT_ID={chat_id}")
    if openai_key:
        lines.append(f"OPENAI_API_KEY={openai_key}")
    try:
        with open(".env", "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception:
        pass


# --------- Routes: Web UI ---------
@app.route("/")
def index():
    return render_template(
        "index.html",
        status=scanner_status,
        signals=last_signals,
        telegram_set=bool(TELEGRAM_TOKEN),
        openai_set=bool(OPENAI_API_KEY),
    )


@app.route("/start")
def start():
    global scanner_status
    scanner_status = "🟢 Работает"
    ensure_scanner_thread()
    return redirect(url_for("index"))


@app.route("/stop")
def stop():
    global scanner_status
    scanner_status = "⏸️ Остановлен"
    return redirect(url_for("index"))


@app.route("/scan")
def scan_once():
    try:
        coins = fetch_trending()
        for coin in coins[:5]:
            process_coin(coin, send_to_telegram=False)
    except Exception:
        pass
    return redirect(url_for("index"))


@app.route("/settings", methods=["GET", "POST"])
def settings():
    global TELEGRAM_TOKEN, CHAT_ID, OPENAI_API_KEY

    if request.method == "POST":
        token = request.form.get("telegram_token", "").strip()
        chat_id = request.form.get("chat_id", "").strip()
        openai_key = request.form.get("openai_key", "").strip()

        if token:
            TELEGRAM_TOKEN = token
            os.environ["TELEGRAM_TOKEN"] = token
        if chat_id:
            CHAT_ID = chat_id
            os.environ["CHAT_ID"] = chat_id
        if openai_key:
            OPENAI_API_KEY = openai_key
            os.environ["OPENAI_API_KEY"] = openai_key
            openai.api_key = openai_key

        save_env_file(TELEGRAM_TOKEN, CHAT_ID, OPENAI_API_KEY)
        return redirect(url_for("settings"))

    masked_token = "установлен" if TELEGRAM_TOKEN else "не задан"
    masked_chat = CHAT_ID if CHAT_ID else "не задан"
    masked_openai = "установлен" if OPENAI_API_KEY else "не задан"

    return render_template(
        "settings.html",
        token_status=masked_token,
        chat_status=masked_chat,
        openai_status=masked_openai,
    )


@app.route("/export")
def export_csv():
    def generate():
        yield "ts,name,price,change,kind,ai_comment\n"
        conn = sqlite3.connect(DB_FILE)
        c = conn.cursor()
        for row in c.execute("SELECT ts, name, price, change, kind, ai_comment FROM signals ORDER BY id DESC"):
            ts, name, price, change, kind, ai_comment = row
            ai_comment = (ai_comment or "").replace("\n", " ").replace("\r", " ")
            line = f"{ts},{name},{price},{change},{kind},"{ai_comment}"\n"
            yield line
        conn.close()

    return Response(generate(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=signals.csv"})


# --------- Telegram webhook ---------
@app.route("/telegram", methods=["POST"])
def telegram_webhook():
    global CHAT_ID, scanner_status
    data = request.get_json(force=True, silent=True) or {}
    message = data.get("message") or {}
    chat = message.get("chat") or {}
    text = message.get("text") or ""

    chat_id = chat.get("id")
    if chat_id:
        CHAT_ID = str(chat_id)

    if not text:
        return "ok"

    text = text.strip().lower()

    if text.startswith("/start"):
        send_telegram(TELEGRAM_TOKEN, CHAT_ID, "Привет! Я Crypto Scout 🤖\nКоманды: /scan, /status, /stop, /go")
    elif text.startswith("/scan"):
        try:
            coins = fetch_trending()
            for coin in coins[:3]:
                process_coin(coin, send_to_telegram=True)
        except Exception:
            send_telegram(TELEGRAM_TOKEN, CHAT_ID, "Не удалось сканировать сейчас 😔")
    elif text.startswith("/status"):
        send_telegram(TELEGRAM_TOKEN, CHAT_ID, f"Статус сканера: {scanner_status}")
    elif text.startswith("/stop"):
        scanner_status = "⏸️ Остановлен"
        send_telegram(TELEGRAM_TOKEN, CHAT_ID, "Сканер остановлен ⏸️")
    elif text.startswith("/go"):
        scanner_status = "🟢 Работает"
        ensure_scanner_thread()
        send_telegram(TELEGRAM_TOKEN, CHAT_ID, "Сканер запущен 🚀")

    return "ok"


# --------- App start ---------
if __name__ == "__main__":
    init_db()
    port = int(os.getenv("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
