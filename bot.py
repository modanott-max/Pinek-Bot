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
    home TEXT, away TEXT, side TEXT, line REAL, odds REAL,
    created_at TEXT, settled INTEGER DEFAULT 0, result_text TEXT)""")
conn.commit()

def parse_tip(text):
    if not text: return None
    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.I)
    if not teams: return None
    home, away = teams.group(1).strip(), teams.group(2).strip()
    ah = re.search(r"Asian Handicap\s+([\d.]+)", text, re.I)
    if not ah: return None
    line = float(ah.group(1))
    if re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
        side, tip_line = "away", -line
        odds_m = re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→\s*([\d,]+)", text, re.I)
    elif re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
        side, tip_line = "home", line
        odds_m = re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→\s*([\d,]+)", text, re.I)
    else: return None
    if not odds_m: return None
    odds = float(odds_m.group(1).replace(",", "."))
    return {"home":home,"away":away,"side":side,"line":tip_line,"odds":odds}

def normalize(n): return re.sub(r"[^a-z0-9]","",n.lower())
def teams_match(th,ta,ah,aa):
    th,ta,ah,aa = normalize(th),normalize(ta),normalize(ah),normalize(aa)
    return (th in ah or ah in th) and (ta in aa or aa in ta)

def settle_ah(side, line, hs, aws):
    adj = (hs if side=="home" else aws) + line
    other = aws if side=="home" else hs
    if adj > other: return "WIN"
    if adj < other: return "LOSS"
    return "PUSH"

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or not message.text: return
    tip = parse_tip(message.text)
    if not tip: return
    side_text = f"{tip['side'].upper()} {tip['line']:+.1f}".replace("+-", "-")
    reply = f"✅ Tip zapisany\n{side_text} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"
    try:
        await context.bot.send_message(chat_id=message.chat_id, text=reply, reply_to_message_id=message.message_id)
        conn.execute("INSERT INTO tips (msg_id,chat_id,home,away,side,line,odds,created_at) VALUES (?,?,?,?,?,?,?,?)",
                     (message.message_id, message.chat_id, tip["home"], tip["away"], tip["side"], tip["line"], tip["odds"], datetime.utcnow().isoformat()))
        conn.commit()
        logger.info(f"Zapisano: {side_text}")
    except Exception as e: logger.error(e)

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    try:
        if not API_KEY: 
            logger.warning("Brak SPORTS_API_KEY")
            return
        rows = conn.execute("SELECT id,msg_id,chat_id,home,away,side,line,odds,created_at FROM tips WHERE settled=0").fetchall()
        logger.info(f"Do sprawdzenia: {len(rows)}")
        for r in rows:
            tip_id,msg_id,chat_id,home,away,side,line,odds,created_at = r
            if datetime.utcnow() - datetime.fromisoformat(created_at) < timedelta(hours=2): continue
            for d in range(3):
                date = (datetime.utcnow() - timedelta(days=d)).strftime("%Y-%m-%d")
                try:
                    resp = requests.get("https://v1.basketball.api-sports.io/games",
                                        headers={"x-apisports-key": API_KEY}, params={"date": date}, timeout=20)
                    data = resp.json()
                    if not data.get("response"): continue
                    for g in data["response"]:
                        if g.get("status",{}).get("short") not in ("FT","AOT"): continue
                        if teams_match(home, away, g["teams"]["home"]["name"], g["teams"]["away"]["name"]):
                            res = settle_ah(side, line, g["scores"]["home"]["total"], g["scores"]["away"]["total"])
                            emoji = "✅" if res=="WIN" else "❌" if res=="LOSS" else "🟡"
                            txt = f"{emoji} {res}\nScore: {g['scores']['home']['total']}-{g['scores']['away']['total']}\n{side.upper()} {line:+.1f} @ {odds}"
                            await context.bot.send_message(chat_id=chat_id, text=txt, reply_to_message_id=msg_id)
                            conn.execute("UPDATE tips SET settled=1, result_text=? WHERE id=?", (txt, tip_id))
                            conn.commit()
                            logger.info(f"Rozliczono {tip_id}: {res}")
                            break
                except Exception as e: logger.error(e)
    except Exception as e: logger.error(f"Błąd check: {e}")

def main():
    if not BOT_TOKEN: raise ValueError("Brak BOT_TOKEN")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    sch = AsyncIOScheduler()
    sch.add_job(check_results, "interval", minutes=25, args=[app])
    sch.start()
    logger.info("Bot startuje z rozliczaniem...")
    app.run_polling()

if __name__ == "__main__":
    main()
