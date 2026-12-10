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
    created_at TEXT, settled INTEGER DEFAULT 0, profit REAL DEFAULT 0)""")
conn.commit()

def parse_tip(text: str):
    if not text:
        return None

    sport = "basketball"
    if re.search(r"soccer|football|pilka|liga", text, re.I):
        sport = "football"
    elif re.search(r"tennis", text, re.I):
        sport = "tennis"

    teams = re.search(r"Teams:\s*(.+?)\s*-\s*(.+?)(?:\n|$)", text, re.I)
    if not teams:
        return None
    home = teams.group(1).strip()
    away = teams.group(2).strip()

    # Handicap
    ah = re.search(r"(?:Asian\s+)?Handicap\s+([+-]?[\d.]+)", text, re.I)
    if ah and re.search(r"[🔻▼]", text):
        base_line = abs(float(ah.group(1)))

        # Spadek na home
        if re.search(r"home\s*\([+-]?[\d.]+\)\s*:.*?[🔻▼]", text, re.I | re.S):
            # Jeśli w nawiasie jest minus → home ma minus
            home_line_match = re.search(r"home\s*\(([+-]?[\d.]+)\)", text, re.I)
            if home_line_match and home_line_match.group(1).startswith("-"):
                line = -base_line
            else:
                line = base_line
            return {
                "sport": sport, "home": home, "away": away,
                "bet_type": "ah", "selection": "home", "line": line,
                "odds": extract_odds(text, "home")
            }

        # Spadek na away
        if re.search(r"away\s*\([+-]?[\d.]+\)\s*:.*?[🔻▼]", text, re.I | re.S):
            away_line_match = re.search(r"away\s*\(([+-]?[\d.]+)\)", text, re.I)
            if away_line_match and away_line_match.group(1).startswith("-"):
                line = -base_line
            else:
                line = base_line
            return {
                "sport": sport, "home": home, "away": away,
                "bet_type": "ah", "selection": "away", "line": line,
                "odds": extract_odds(text, "away")
            }

    # Over/Under
    ou = re.search(r"(over|under)\s*([\d.,]+).*?[🔻▼]", text, re.I)
    if ou:
        sel = ou.group(1).lower()
        line = float(ou.group(2).replace(",", "."))
        return {
            "sport": sport, "home": home, "away": away,
            "bet_type": "ou", "selection": sel, "line": line,
            "odds": extract_odds(text, sel)
        }

    return None

def extract_odds(text: str, keyword: str) -> float:
    m = re.search(rf"{keyword}.*?(\d+[,.]\d+)\s*→", text, re.I)
    return float(m.group(1).replace(",", ".")) if m else 1.85

def normalize(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())

def teams_match(th, ta, ah, aa) -> bool:
    th, ta, ah, aa = normalize(th), normalize(ta), normalize(ah), normalize(aa)
    return (th[:6] in ah or ah[:6] in th) and (ta[:6] in aa or aa[:6] in ta)

def settle(bet_type, selection, line, home_score, away_score):
    if bet_type == "ah":
        adjusted = (home_score if selection == "home" else away_score) + line
        opponent = away_score if selection == "home" else home_score
        if adjusted > opponent: return "WIN"
        if adjusted < opponent: return "LOSS"
        return "PUSH"
    total = home_score + away_score
    if selection == "over":
        return "WIN" if total > line else "LOSS" if total < line else "PUSH"
    return "WIN" if total < line else "LOSS" if total > line else "PUSH"

def calc_profit(result, odds):
    if result == "WIN": return round(STAKE * (odds - 1), 2)
    if result == "LOSS": return -STAKE
    return 0.0

def get_stats():
    row = conn.execute("SELECT COUNT(*), SUM(profit > 0), COALESCE(SUM(profit), 0) FROM tips WHERE settled = 1").fetchone()
    total, wins, profit = row
    if not total: return ""
    yld = (profit / (total * STAKE)) * 100
    return f"\n\n📊 {total} tipów | W: {int(wins or 0)} | Zysk: {profit:+.2f} £ | Yield: {yld:+.1f}%"

async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.channel_post
    if not message or not message.text: return
    tip = parse_tip(message.text)
    if not tip: return

    if tip["bet_type"] == "ah":
        desc = f"{tip['selection'].upper()} {tip['line']:+.1f}"
    else:
        desc = f"{tip['selection'].upper()} {tip['line']}"

    reply = f"{desc} @ {tip['odds']}\n{tip['home']} vs {tip['away']}"

    try:
        await context.bot.send_message(chat_id=message.chat_id, text=reply, reply_to_message_id=message.message_id)
        conn.execute("""INSERT INTO tips (msg_id, chat_id, sport, home, away, bet_type, selection, line, odds, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                     (message.message_id, message.chat_id, tip["sport"], tip["home"], tip["away"],
                      tip["bet_type"], tip["selection"], tip["line"], tip["odds"], datetime.utcnow().isoformat()))
        conn.commit()
    except Exception as e:
        logger.error(e)

async def check_results(context: ContextTypes.DEFAULT_TYPE):
    if not API_KEY: return
    rows = conn.execute("SELECT id, msg_id, chat_id, sport, home, away, bet_type, selection, line, odds FROM tips WHERE settled = 0").fetchall()
    for row in rows:
        tip_id, msg_id, chat_id, sport, home, away, bet_type, selection, line, odds = row
        base = {"football": "https://v3.football.api-sports.io/fixtures",
                "tennis": "https://v1.tennis.api-sports.io/games"}.get(sport, "https://v1.basketball.api-sports.io/games")
        for days in range(7):
            date = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
            try:
                data = requests.get(base, headers={"x-apisports-key": API_KEY}, params={"date": date}, timeout=20).json()
                if not data.get("response"): continue
                for game in data["response"]:
                    status = (game.get("status") or game.get("fixture", {}).get("status") or {}).get("short")
                    if status not in ("FT", "AOT", "AET"): continue
                    if sport == "football":
                        api_home = game["teams"]["home"]["name"]
                        api_away = game["teams"]["away"]["name"]
                        hs, aws = game["goals"]["home"], game["goals"]["away"]
                    else:
                        api_home = game["teams"]["home"]["name"]
                        api_away = game["teams"]["away"]["name"]
                        hs = game.get("scores", {}).get("home", {}).get("total")
                        aws = game.get("scores", {}).get("away", {}).get("total")
                    if hs is None or aws is None: continue
                    if teams_match(home, away, api_home, api_away):
                        result = settle(bet_type, selection, line, int(hs), int(aws))
                        profit = calc_profit(result, odds)
                        emoji = "✅" if result == "WIN" else "❌" if result == "LOSS" else "🟡"
                        text = f"{emoji} {result}\n{hs}-{aws}\n{selection.upper()} {line:+.1f} @ {odds}\n{profit:+.2f} £{get_stats()}"
                        await context.bot.send_message(chat_id=chat_id, text=text, reply_to_message_id=msg_id)
                        conn.execute("UPDATE tips SET settled = 1, profit = ? WHERE id = ?", (profit, tip_id))
                        conn.commit()
                        break
            except Exception as e:
                logger.error(e)

def main():
    if not BOT_TOKEN: raise ValueError("Brak BOT_TOKEN")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    sch = AsyncIOScheduler()
    sch.add_job(check_results, "interval", minutes=10, args=[app])
    sch.start()
    logger.info("Bot gotowy")
    app.run_polling()

if __name__ == "__main__":
    main()
