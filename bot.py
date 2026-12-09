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
    if re.search(r"soccer|football|pilka|premier|liga", text, re.I): sport = "football"
    elif re.search(r"tennis|atp|wta", text, re.I): sport = "tennis"

    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.I)
    if not teams: return None
    home, away = teams.group(1).strip(), teams.group(2).strip()

    ah = re.search(r"(Asian Handicap|Handicap)\s+([\d.]+)", text, re.I)
    if ah:
        line = float(ah.group(2))
        if re.search(r"away.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"away","line":-line,"odds":extract_odds(text,"away")}
        if re.search(r"home.*?[🔻▼]", text, re.I|re.S):
            return {"sport":sport,"home":home,"away":away,"bet_type":"ah","selection":"home","line":line,"odds":extract_odds(text,"home")}

    ou = re.search(r"(over|under)\s*([\d.,]+).*?[🔻▼]", text, re.I)
    if ou:
        sel = ou.group(1).lower()
        line = float(ou.group(2).replace(",", "."))
        return {"sport":sport,"home":home,"away":away,"bet_type":"ou","selection":sel,"line":line,"odds":extract_odds(text, sel)}
    return None

def extract_odds(text, keyword):
    m = re.search(rf"{keyword}.*?(\d+[,.]\d+)\s*→", text, re.I)
    return float(m.group(1).replace(",", ".")) if m else 1.85

def normalize(n):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(fc|sc|united|ii|2)\b", "", n.lower()))

def teams_match(th, ta, ah, aa):
    th, ta, ah, aa = normalize(th), normalize(ta), normalize(ah), normalize(aa)
    return (th[:4] in ah or ah[:4] in th) and (ta[:4] in aa or aa[:4] in ta)

def settle(bet_type, selection, line, hs, aws):
    if bet_type == "ah":
        adj = (hs if selection == "home" else aws) + line
        opp = aws if selection == "home" else hs
        if adj > opp: return "WIN"
        if adj < opp: return "LOSS"
        return "PUSH"
    total = hs + aws
    if selection == "over":
        return "WIN" if total > line else "LOSS" if total < line else "PUSH"
    return "WIN" if total < line else "LOSS" if total > line else "PUSH"

def calc_profit(res, odds):
    return round(STAKE * (odds - 1), 2) if res == "WIN" else -STAKE if res == "LOSS" else 0.0

def get_stats():
    t, w, p = conn.execute("SELECT COUNT(*), SUM(profit>0), SUM(profit) FROM tips WHERE settled=1").fetchone() or (0,0,0)
    if not t: return "Brak tipów"
    return f"📊 {t} tipów | W:{w} | Zysk:{p:+.2f}£ | Yield:{(p/(t*STAKE))*100:+.2f}%"

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post
    if not msg or not msg.text: return
    tip = parse_tip(msg.text)
    if not tip: return
    desc = f"{tip['selection'].upper()} {tip['line']}"
    reply = f"✅ Tip zapisany ({tip['sport']})\n{desc} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"
    try:
        await context.bot.send_message(chat_id=msg.chat_id, text=reply, reply_to_message_id=msg.message_id)
        conn.execute("INSERT INTO tips (msg_id,chat_id,sport,home,away,bet_type,selection,line,odds,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (msg.message_id, msg.chat_id, tip["sport"], tip["home"], tip["away"], tip["bet_type"], tip["selection"], tip["line"], tip["odds"], datetime.utcnow().isoformat()))
        conn.commit()
    except Exception as e: logger.error(e)

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    if not API_KEY: return
    rows = conn.execute("SELECT id,msg_id,chat_id,sport,home,away,bet_type,selection,line,odds FROM tips WHERE settled=0").fetchall()
    for r in rows:
        tid, mid, cid, sport, home, away, btype, sel, line, odds = r
        base = {"football":"https://v3.football.api-sports.io/fixtures","tennis":"https://v1.tennis.api-sports.io/games"}.get(sport, "https://v1.basketball.api-sports.io/games")
        for d in range(7):
            date = (datetime.utcnow()-timedelta(days=d)).strftime("%Y-%m-%d")
            try:
                data = requests.get(base, headers={"x-apisports-key":API_KEY}, params={"date":date}, timeout=20).json()
                if not data.get("response"): continue
                for g in data["response"]:
                    st = (g.get("status") or g.get("fixture",{}).get("status") or {}).get("short")
                    if st not in ("FT","AOT","AET"): continue
                    if sport=="football":
                        ah,aa = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
                        hs,aws = g["goals"]["home"], g["goals"]["away"]
                    else:
                        ah,aa = g["teams"]["home"]["name"], g["teams"]["away"]["name"]
                        hs = g.get("scores",{}).get("home",{}).get("total")
                        aws = g.get("scores",{}).get("away",{}).get("total")
                    if hs is None or aws is None: continue
                    if teams_match(home, away, ah, aa):
                        res = settle(btype, sel, line, int(hs), int(aws))
                        profit = calc_profit(res, odds)
                        emoji = "✅" if res=="WIN" else "❌" if res=="LOSS" else "🟡"
                        txt = f"{emoji} {res}\nScore: {hs}-{aws}\n{sel.upper()} {line} @ {odds}\nZysk: {profit:+.2f} £\n\n{get_stats()}"
                        await context.bot.send_message(chat_id=cid, text=txt, reply_to_message_id=mid)
                        conn.execute("UPDATE tips SET settled=1, result_text=?, profit=? WHERE id=?", (txt, profit, tid))
                        conn.commit()
                        break
            except Exception as e: logger.error(e)

def main():
    if not BOT_TOKEN: raise ValueError("Brak tokenu")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    AsyncIOScheduler().add_job(check_results, "interval", minutes=8, args=[app]).start()
    logger.info("Bot gotowy")
    app.run_polling()

if __name__ == "__main__":
    main()
