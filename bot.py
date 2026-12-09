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

def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())

def teams_match(tip_home: str, tip_away: str, api_home: str, api_away: str) -> bool:
    th = normalize(tip_home)
    ta = normalize(tip_away)
    ah = normalize(api_home)
    aa = normalize(api_away)
    return (th in ah or ah in th) and (ta in aa or aa in ta)

def settle_ah(side: str, line: float, home_score: int, away_score: int):
    if side == "home":
        adjusted = home_score + line
        if adjusted > away_score:
            return "WIN"
        elif adjusted < away_score:
            return "LOSS"
        else:
            return "PUSH"
    else:  # away
        adjusted = away_score + line
        if adjusted > home_score:
            return "WIN"
        elif adjusted < home_score:
            return "LOSS"
        else:
            return "PUSH"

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
        logger.error(f"Błąd zapisu: {e}")

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    if not API_KEY:
        logger.warning("Brak API_SPORTS_KEY")
        return

    rows = conn.execute(
        "SELECT id, msg_id, chat_id, home, away, side, line, odds, created_at FROM tips WHERE settled = 0"
    ).fetchall()

    logger.info(f"Do sprawdzenia tipów: {len(rows)}")

    for row in rows:
        tip_id, msg_id, chat_id, home, away, side, line, odds, created_at = row

        created = datetime.fromisoformat(created_at)
        if datetime.utcnow() - created < timedelta(hours=2):
            continue  # za wcześnie

        # Sprawdź mecze z ostatnich 2 dni
        dates = [(datetime.utcnow() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(3)]

        found = False
        for date in dates:
            try:
                url = "https://v1.basketball.api-sports.io/games"
                headers = {"x-apisports-key": API_KEY}
                params = {"date": date}
                resp = requests.get(url, headers=headers, params=params, timeout=15)
                data = resp.json()

                if data.get("errors") or not data.get("response"):
                    continue

                for game in data["response"]:
                    status = game.get("status", {}).get("short")
                    if status not in ("FT", "AOT"):
                        continue

                    api_home = game["teams"]["home"]["name"]
                    api_away = game["teams"]["away"]["name"]
                    home_score = game["scores"]["home"]["total"]
                    away_score = game["scores"]["away"]["total"]

                    if teams_match(home, away, api_home, api_away):
                        result = settle_ah(side, line, home_score, away_score)
                        emoji = "✅" if result == "WIN" else "❌" if result == "LOSS" else "🟡"
                        result_text = f"{emoji} {result}\nScore: {home_score}-{away_score}\n{side.upper()} {line:+.1f} @ {odds}"

                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=result_text,
                            reply_to_message_id=msg_id
                        )

                        conn.execute(
                            "UPDATE tips SET settled = 1, result_text = ? WHERE id = ?",
                            (result_text, tip_id)
                        )
                        conn.commit()
                        logger.info(f"Rozliczono tip {tip_id}: {result}")
                        found = True
                        break

                if found:
                    break
            except Exception as e:
                logger.error(f"Błąd API: {e}")

def main():
    if not BOT_TOKEN:
        raise ValueError("Brak BOT_TOKEN")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))

    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_results, "interval", minutes=25, args=[app])
    scheduler.start()

    logger.info("Bot startuje z rozliczaniem...")
    app.run_polling()

if __name__ == "__main__":
    main()
