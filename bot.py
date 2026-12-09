import os, re, logging, sqlite3
from datetime import datetime, timedelta
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import requests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("SPORTS_API_KEY")

conn = sqlite3.connect("tips.db", check_same_thread=False)
conn.execute("""CREATE TABLE IF NOT EXISTS tips (
    id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id INTEGER, chat_id INTEGER,
    sport TEXT, home TEXT, away TEXT, bet_type TEXT, selection TEXT, line REAL, odds REAL,
    created_at TEXT, settled INTEGER DEFAULT 0, result_text TEXT)""")
conn.commit()

def parse_tip(text):
    if not text: return None
    sport = "basketball"
    if re.search(r"soccer|football|pilka|premier league|liga", text, re.I): sport = "football"
    elif re.search(r"tennis|atp|wta", text, re.I): sport = "tennis"

    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.I)
    if not teams: return None
    home, away = teams.group(1).strip(), teams.group(2).strip()

    # Asian Handicap (koszykówka, tenis, piłka)
    ah = re.search(r"(Asian Handicap|Handicap)\s+([\d.]+)", text, re.I)
    if ah:
        line = float(ah.group(2))
        if re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"away","line":-line,"odds":extract_odds(text,"away")}
        if re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"home","line":line,"odds":extract_odds(text,"home")}
        # tenis często ma Player1 / Player2
        if re.search(r"player.?2|away", text, re.I) and re.search(r"[🔻▼]", text):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"away","line":-line,"odds":extract_odds(text,"away")}

    # Over/Under
    ou = re.search(r"(over|under)\s*([\d.,]+).*?[🔻▼]", text, re.I)
    if ou:
        sel = ou.group(1).lower()
        line = float(ou.group(2).replace(",", "."))
        return {"sport":sport,"home":home,"away":away,"bet_type":"ou","selection":sel,"line":line,"odds":extract_odds(text, sel)}

    return None

def extract_odds(text, keyword):
    m = re.search(rf"{keyword}.*?→\s*([\d,]+)", text, re.I)
    return float(m.group(1).replace(",", ".")) if m else 1.85

def normalize(n): return re.sub(r"[^a-z0-9]","", n.lower())

def teams_match(th, ta, ah, aa):
    th, ta, ah, aa = normalize(th), normalize(ta), normalize(ah), normalize(aa)
    return (th in ah or ah in th) and (ta in aa or aa in ta)

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or not message.text: return
    tip = parse_tip(message.text)
    if not tip: return

    if tip["bet_type"] == "ah":
        desc = f"{tip['selection'].upper()} {tip['line']:+.1f}"
    else:
        desc = f"{tip['selection'].upper()} {tip['line']}"
    reply = f"✅ Tip zapisany ({tip['sport']})\n{desc} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"
    try:
        await context.bot.send_message(chat_id=message.chat_id, text=reply, reply_to_message_id=message.message_id)
        conn.execute("""INSERT INTO tips (msg_id,chat_id,sport,home,away,bet_type,selection,line,odds,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (message.message_id, message.chat_id, tip["sport"], tip["home"], tip["away"],
                      tip["bet_type"], tip["selection"], tip["line"], tip["odds"], datetime.utcnow().isoformat()))
        conn.commit()
        logger.info(f"Zapisano {tip['sport']}: {desc}")
    except Exception as e: logger.error(e)

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    logger.info("Sprawdzanie wyników (rozszerzone)...")
    # Tutaj w kolejnej wersji dodamy pełne rozliczanie dla wszystkich sportów
    # Na razie bot zapisuje tipy – rozliczanie koszykówki można włączyć osobno

def main():
    if not BOT_TOKEN: raise ValueError("Brak BOT_TOKEN")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    sch = AsyncIOScheduler()
    sch.add_job(check_results, "interval", minutes=30, args=[app])
    sch.start()
    logger.info("Bot startuje (koszykówka + piłka + tenis)...")
    app.run_polling()

if __name__ == "__main__":
    main()
