import os
import re
import logging
import sqlite3
from datetime import datetime, timedelta
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("API_SPORTS_KEY")
CHANNEL = os.getenv("CHANNEL", "PinekCopyResult")

# Prosta baza
conn = sqlite3.connect("tips.db", check_same_thread=False)
conn.execute("""
CREATE TABLE IF NOT EXISTS tips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id INTEGER,
    chat_id INTEGER,
    home TEXT,
    away TEXT,
    side TEXT,
    line REAL,
    odds REAL,
    created_at TEXT,
    settled INTEGER DEFAULT 0,
    result_text TEXT
)
""")
conn.commit()

def parse_tip(text: str):
    if not text:
        return None

    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.IGNORECASE)
    if not teams:
        return None
    home = teams.group(1).strip()
    away = teams.group(2).strip()

    ah = re.search(r"Asian Handicap\s+([\d.]+)", text, re.IGNORECASE)
    if not ah:
        return None
    line = float(ah.group(1))

    if re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.IGNORECASE | re.DOTALL):
        side = "away"
        tip_line = -line
        odds_match = re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→\s*([\d,]+)", text, re.IGNORECASE)
    elif re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.IGNORECASE | re.DOTALL):
        side = "home"
        tip_line = line
        odds_match = re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→\s*([\d,]+)", text, re.IGNORECASE)
    else:
        return None

    if not odds_match:
        return None

    odds = float(odds_match.group(1).replace(",", "."))

    return {
        "home": home,
        "away": away,
        "side": side,
        "line": tip_line,
        "odds": odds
    }

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or not message.text:
        return

    tip = parse_tip(message.text)
    if not tip:
        return

    side_text = f"{tip['side'].upper()} {tip['line']:+.1f}".replace("+-", "-")
    reply = f"✅ Tip zapisany\n{side_text} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"

    try:
        await context.bot.send_message(
            chat_id=message.chat_id,
            text=reply,
            reply_to_message_id=message.message_id
        )

        conn.execute(
            "INSERT INTO tips (msg_id, chat_id, home, away, side, line, odds, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (message.message_id, message.chat_id, tip["home"], tip["away"], tip["side"], tip["line"], tip["odds"], datetime.utcnow().isoformat())
        )
        conn.commit()
        logger.info(f"Zapisano tip: {side_text}")
    except Exception as e:
        logger.error(f"Błąd: {e}")

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    """Proste sprawdzanie - na razie loguje, pełne matchowanie drużyn dodamy w kolejnej wersji"""
    rows = conn.execute("SELECT id, msg_id, chat_id, home, away, side, line, odds FROM tips WHERE settled = 0").fetchall()
    logger.info(f"Do sprawdzenia tipów: {len(rows)}")
    # Tu później dodamy prawdziwe pobieranie wyników z API-Sports

def main():
    if not BOT_TOKEN:
        raise ValueError("Brak BOT_TOKEN")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))

    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_results, "interval", minutes=30, args=[app])
    scheduler.start()

    logger.info("Bot startuje z bazą tipów...")
    app.run_polling()

if __name__ == "__main__":
    main()
