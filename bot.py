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
STAKE = 75.0

conn = sqlite3.connect("tips.db", check_same_thread=False)
conn.execute("""CREATE TABLE IF NOT EXISTS tips (
    id INTEGER PRIMARY KEY AUTOINCREMENT, msg_id INTEGER, chat_id INTEGER,
    sport TEXT, home TEXT, away TEXT, bet_type TEXT, selection TEXT, line REAL, odds REAL,
    created_at TEXT, settled INTEGER DEFAULT 0, result_text TEXT, profit REAL DEFAULT 0)""")
conn.commit()

def parse_tip(text):
    if not text: return None
    sport = "basketball"
    if re.search(r"soccer|football|pilka|premier league|liga", text, re.I): sport = "football"
    elif re.search(r"tennis|atp|wta", text, re.I): sport = "tennis"

    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.I)
    if not teams: return None
    home, away = teams.group(1).strip(), teams.group(2).strip()

    ah = re.search(r"(Asian Handicap|Handicap)\s+([\d.]+)", text, re.I)
    if ah:
        line = float(ah.group(2))
        if re.search(r"away\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"away","line":-line,"odds":extract_odds(text,"away")}
        if re.search(r"home\s*\([-+]?[\d.]+\)\s*:.*?→.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"home","line":line,"odds":extract_odds(text,"home")}

    ou = re.search(r"(over|under)\s*([\d.,]+).*?[🔻▼]", text, re.I)
    if ou:
        sel = ou.group(1).lower()
        line = float(ou.group(2).replace(",", "."))
        return {"sport":sport,"home":home,"away":away,"bet_type":"ou","selection":sel,"line":line,"odds":extract_odds(text, sel)}
    return None

def extract_odds(text, keyword):
    m = re.search(rf"{keyword}.*?(\d+[,.]\d+)\s*→", text, re.I)
    if m: return float(m.group(1).replace(",", "."))
    m = re.search(rf"{keyword}.*?→\s*([\d,]+)", text, re.I)
    return float(m.group(1).replace(",", ".")) if m else 1.85

def normalize(n):
    n = re.sub(r"\b(fc|sc|bk|basket|women|men|ii|2|united|lions)\b", "", n.lower())
    return re.sub(r"[^a-z0-9]", "", n)

def teams_match(th, ta, ah, aa):
    th, ta, ah, aa = normalize(th), normalize(ta), normalize(ah), normalize(aa)
    return (th[:5] in ah or ah[:5] in th) and (ta[:5] in aa or aa[:5] in ta)

def settle(bet_type, selection, line, home_score, away_score):
    if bet_type == "ah":
        if selection == "home":
            adjusted = home_score + line
            opponent = away_score
        else:
            adjusted = away_score + line
            opponent = home_score
        if adjusted > opponent: return "WIN"
        if adjusted < opponent: return "LOSS"
        return "PUSH"
    else:  # over/under
        total = home_score + away_score
        if selection == "over":
            if total > line: return "WIN"
            if total < line: return "LOSS"
            return "PUSH"
        else:
            if total < line: return "WIN"
            if total > line: return "LOSS"
            return "PUSH"

def calc_profit(result, odds):
    if result == "WIN": return round(STAKE * (odds - 1), 2)
    if result == "LOSS": return -STAKE
    return 0.0

def get_stats():
    data = conn.execute("SELECT COUNT(*), SUM(CASE WHEN profit>0 THEN 1 ELSE 0 END), SUM(profit) FROM tips WHERE settled=1").fetchone()
    total, wins, profit = data or (0, 0, 0)
    if not total: return "Brak rozliczonych tipów"
    yld = (profit / (total * STAKE)) * 100
    return f"📊 Tipy: {total} | W: {wins}\nZysk: {profit:+.2f} £ | Yield: {yld:+.2f}%"

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or not message.text: return
    tip = parse_tip(message.text)
    if not tip: return
    desc = f"{tip['selection'].upper()} {tip['line']:+.1f}" if tip["bet_type"] == "ah" else f"{tip['selection'].upper()} {tip['line']}"
    reply = f"✅ Tip zapisany ({tip['sport']})\n{desc} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"
    try:
        await context.bot.send_message(chat_id=message.chat_id, text=reply, reply_to_message_id=message.message_id)
        conn.execute("""INSERT INTO tips (msg_id,chat_id,sport,home,away,bet_type,selection,line,odds,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (message.message_id, message.chat_id, tip["sport"], tip["home"], tip["away"],
                      tip["bet_type"], tip["selection"], tip["line"], tip["odds"], datetime.utcnow().isoformat()))
        conn.commit()
    except Exception as e: logger.error(e)

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    if not API_KEY: return
    rows = conn.execute("SELECT id,msg_id,chat_id,sport,home,away,bet_type,selection,line,odds FROM tips WHERE settled=0").fetchall()
    logger.info(f"Do sprawdzenia: {len(rows)}")
    for r in rows:
        tip_id, msg_id, chat_id, sport, home, away, bet_type, selection, line, odds = r
        base = {"basketball": "https://v1.basketball.api-sports.io/games",
                "football": "https://v3.football.api-sports.io/fixtures",
                "tennis": "https://v1.tennis.api-sports.io/games"}.get(sport, "https://v1.basketball.api-sports.io/games")

        found = False
        for d in range(8):
            date = (datetime.utcnow() - timedelta(days=d)).strftime("%Y-%m-%d")
            try:
                r = requests.get(base, headers={"x-apisports-key": API_KEY}, params={"date": date}, timeout=20)
                data = r.json()
                if not data.get("response"): continue
                for g in data["response"]:
                    st = (g.get("status") or g.get("fixture", {}).get("status") or {}).get("short")
                    if st not in ("FT", "AOT", "AET"): continue
                    if sport == "football":
                        ah, aa = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
                        hs, aws = g["goals"]["home"], g["goals"]["away"]
                    else:
                        ah, aa = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
                        hs = g.get("scores", {}).get("home", {}).get("total")
                        aws = g.get("scores", {}).get("away", {}).get("total")
                    if hs is None or aws is None: continue
                    if teams_match(home, away, ah, aa):
                        res = settle(bet_type, selection, line, int(hs), int(aws))
                        profit = calc_profit(res, odds)
                        emoji = "✅" if res == "WIN" else "❌" if res == "LOSS" else "🟡"
                        txt = f"{emoji} {res}\nScore: {hs}-{aws}\n{selection.upper()} {line} @ {odds}\nZysk: {profit:+.2f} £\n\n{get_stats()}"
                        await context.bot.send_message(chat_id=chat_id, text=txt, reply_to_message_id=msg_id)
                        conn.execute("UPDATE tips SET settled=1, result_text=?, profit=? WHERE id=?", (txt, profit, tip_id))
                        conn.commit()
                        logger.info(f"OK: {home} vs {away} → {res}")
                        found = True
                        break
                if found: break
            except Exception as e:
                logger.error(e)

def main():
    if not BOT_TOKEN: raise ValueError("Brak BOT_TOKEN")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    sch = AsyncIOScheduler()
    sch.add_job(check_results, "interval", minutes=10, args=[app])
    sch.start()
    logger.info("Bot startuje (poprawione rozliczanie)...")
    app.run_polling()

if __name__ == "__main__":
    main()
