import os, re, logging, sqlite3, asyncio, difflib, unicodedata, time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote_plus

import requests
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes

logging.basicConfig(level=logging.INFO)
# biblioteka httpx zapisuje w logach pełne adresy zapytań, a w nich jest token bota - wyciszamy to
for _name in ("httpx", "httpcore", "telegram"):
    logging.getLogger(_name).setLevel(logging.WARNING)
log = logging.getLogger("tipsbot")

# ---------------------------------------------------------------- USTAWIENIA
# Wszystko ustawiasz w Railway -> Variables. W kodzie nic nie musisz zmieniać.
BOT_TOKEN = os.getenv("BOT_TOKEN")
API_KEY = os.getenv("SPORTS_API_KEY")          # klucz API-Sports (piłka + koszykówka)
STAKE = float(os.getenv("STAKE", "75"))
CURRENCY = os.getenv("CURRENCY", "£")

# Znaki, które bot sam dobiera do wyniku (można zmienić w Railway: EMOJI_WIN, EMOJI_VOID, EMOJI_LOSS)
EMOJI = {"WIN": os.getenv("EMOJI_WIN", "🟢"),
         "VOID": os.getenv("EMOJI_VOID", "🟠"),
         "LOSS": os.getenv("EMOJI_LOSS", "🔴")}
LABELS = {"WIN": "WIN", "VOID": "VOID (zwrot)", "LOSS": "LOSS"}
_diag = {"check": None, "api_error": None, "post": None, "search": None}   # do komendy "status"
_fetch_info = {}   # (sport, data) -> ile meczów zwróciło API (do diagnostyki w "status")

# Ochrona limitu darmowego API-Sports (ok. 100 zapytań dziennie; zmienisz w Railway, jeśli masz inny plan)
API_DAILY_LIMIT = int(os.getenv("API_DAILY_LIMIT", "90"))   # tyle zapytań dziennie bot wykona maksymalnie
API_PROBE_BUDGET = int(os.getenv("API_PROBE_BUDGET", "50")) # z tego tyle może pójść na pierwsze, szybkie sprawdzenie
# Darmowy plan API-Sports pozwala pytać tylko o dni od wczoraj do jutra (±1 dzień od dziś) i ma limit 10 zapytań/min.
# Jeśli masz płatny plan, ustaw API_DATE_WINDOW_DAYS na większą liczbę albo 0 (bez ograniczenia).
API_DATE_WINDOW_DAYS = int(os.getenv("API_DATE_WINDOW_DAYS", "1"))
API_MIN_GAP_SECONDS = float(os.getenv("API_MIN_GAP_SECONDS", "6.5"))   # odstęp między zapytaniami (limit 10/min)
_last_call = {"t": 0.0}


def parse_chat(v):
    """Przyjmuje ID (-100123...) albo @nazwa_kanalu."""
    v = (v or "").strip()
    if not v:
        return None
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    return v if v.startswith("@") else "@" + v


SOURCE = parse_chat(os.getenv("SOURCE_CHAT_ID"))  # kanał z typami (puste = każdy inny kanał)
TARGET = parse_chat(os.getenv("TARGET_CHAT_ID"))  # kanał, na którym bot rozlicza (np. @twoj_kanal)

# Baza: jeśli jest dysk /data (Railway Volume), zapisujemy tam, inaczej lokalnie
DB_PATH = os.getenv("DB_PATH") or ("/data/tips.db" if os.path.isdir("/data") else "tips.db")

MIN_WAIT = {"football": 110, "basketball": 140, "tennis": 75}   # minuty po starcie
GIVE_UP_HOURS = 48
VOID_WORDS = ("retire", "walkover", "w/o", "cancel", "postpon", "abandon", "suspend")

API_SPORTS_URL = {
    "football": "https://v3.football.api-sports.io/fixtures",
    "basketball": "https://v1.basketball.api-sports.io/games",
}
ESPN_TENNIS = "https://site.api.espn.com/apis/site/v2/sports/tennis/{tour}/scoreboard"

# ---------------------------------------------------------------- BAZA
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS tips3 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_msg_id INTEGER, target_msg_id INTEGER,
    sport TEXT, home TEXT, away TEXT,
    bet_type TEXT, selection TEXT, line REAL, odds REAL, unit TEXT,
    created_at TEXT, start_at TEXT,
    tries INTEGER DEFAULT 0, next_check TEXT,
    settled INTEGER DEFAULT 0, result TEXT, profit REAL DEFAULT 0)""")
for col in ("hint TEXT", "res_msg_id INTEGER", "probed INTEGER DEFAULT 0"):  # dla baz utworzonych wcześniej dokładamy kolumny
    try:
        db.execute(f"ALTER TABLE tips3 ADD COLUMN {col}")
    except sqlite3.OperationalError:
        pass
db.commit()

# ---------------------------------------------------------------- PARSER
# linia typu:  · home (-13.5):  2,18 → 1,60 🔻
ARROW_LINE = re.compile(
    r"^\W*(home|away|over|under)\s*\(?\s*([+-]?\d+(?:[.,]\d+)?)\s*\)?\s*:\s*"
    r"(\d+[.,]\d+)\s*→\s*(\d+[.,]\d+)\s*[🔻▼]",
    re.I | re.M,
)


def num(s: str) -> float:
    return float(s.replace(",", "."))


def parse_tip(text: str, extra: str = ""):
    """extra = dodatkowy tekst, np. adresy z linków w poście (tam bywa data meczu)."""
    if not text:
        return None
    # tekst wklejony jako markdown: [nazwa](link) -> zostaje sama nazwa, a adres idzie do "extra" (bywa w nim data)
    md_link = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
    extra = f"{extra} " + " ".join(unquote_plus(u) for _, u in md_link.findall(text))
    text = md_link.sub(r"\1", text).replace("`", "")
    lines = text.strip().splitlines()
    first = lines[0] if lines else ""

    sport = None
    m = re.search(r"\b(basketball|football|soccer|tennis)\b", first, re.I)
    if m:
        w = m.group(1).lower()
        sport = "football" if w in ("football", "soccer") else w
    if not sport:
        return None

    teams = re.search(r"Teams:\s*(.+?)\s+[-–]\s+(.+?)\s*$", text, re.I | re.M)
    if not teams:
        return None
    home, away = teams.group(1).strip(), teams.group(2).strip()

    main = re.split(r"Alternative lines", text, flags=re.I)[0]

    m = ARROW_LINE.search(main)
    if not m:
        return None

    # 1. połowa (piłka i koszykówka) oraz 2. połowa (tylko piłka) obsługujemy; kwarty i pojedyncze sety pomijamy
    header = main[:m.start()]
    period = None
    if re.search(r"\b(1st|first)\s+half\b", header, re.I):
        period = "h1"
    elif sport == "football" and re.search(r"\b(2nd|second)\s+half\b", header, re.I):
        period = "h2"
    elif re.search(r"\b(half|quarter|period)\b|\b(1st|2nd|3rd|4th|first|second)\s+(half|quarter|set|period)\b",
                   header, re.I):
        log.info("Pomijam typ spoza całego meczu i połowy (kwarty, sety, 2. połowa w koszykówce)")
        return None
    if period and sport == "tennis":
        return None

    sel = m.group(1).lower()
    line = num(m.group(2))
    odds = max(num(m.group(3)), num(m.group(4)))  # WYŻSZY kurs z dwóch przy strzałce
    bet_type = "ah" if sel in ("home", "away") else "ou"

    # tenis: handicap/total w setach czy w gemach?
    unit = "main"
    if sport == "tennis":
        hdr = re.search(r"^(?!.*teams).*\b(handicap|over|under|total)\b.*$", main, re.I | re.M)
        if hdr and re.search(r"\bsets?\b", hdr.group(0), re.I):
            unit = "sets"
    if period:
        unit = period            # "h1" / "h2": rozliczamy po wyniku danej połowy

    start_in = timedelta(0)
    s = re.search(r"Starts in\s+(\d+)\s*([a-z]+)", text, re.I)
    if s:
        n, u = int(s.group(1)), s.group(2).lower()
        start_in = timedelta(hours=n) if u.startswith("h") else timedelta(minutes=n)

    # opcjonalna ręczna data meczu (do testów starych typów), np. linia: Date: 2026-12-09 23:00 (czas UTC)
    start_at = None
    d = re.search(r"Date:\s*(\d{4}-\d{2}-\d{2})(?:[ T]+(\d{1,2}:\d{2}))?", text, re.I)
    if d:
        hhmm = (d.group(2) or "12:00").zfill(5)
        start_at = datetime.fromisoformat(f"{d.group(1)}T{hhmm}").replace(tzinfo=timezone.utc)

    # data meczu gdziekolwiek w poście lub w jego linkach (np. link Google: "2026-12-10 Liga ...")
    hint = None
    h = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", f"{text}\n{extra}")
    if h:
        hint = h.group(1)

    return {"sport": sport, "home": home, "away": away, "bet_type": bet_type,
            "selection": sel, "line": line, "odds": odds, "unit": unit,
            "start_in": start_in, "start_at": start_at, "hint": hint}


# ---------------------------------------------------------------- DOPASOWANIE NAZW
def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", strip_accents(name).lower())


def tokens(name: str) -> set:
    return {t for t in re.findall(r"[a-z]+", strip_accents(name).lower()) if len(t) > 2}


def sim(a: str, b: str, tennis=False) -> float:
    if tennis and (tokens(a) & tokens(b)):   # wspólne nazwisko
        return 1.0
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a in b or b in a:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def find_game(sport, home, away, games):
    """Zwraca (mecz, czy_odwrócone) albo (None, False)."""
    t = sport == "tennis"
    for g in games:
        d = min(sim(home, g["home"], t), sim(away, g["away"], t))
        s = min(sim(home, g["away"], t), sim(away, g["home"], t))
        if t:  # w tenisie kolejność graczy bywa różna
            if d >= 0.6 and d >= s:
                return g, False
            if s >= 0.6 and s > d:
                return g, True
        elif d >= 0.6 and d > s:
            return g, False
    return None, False


# ---------------------------------------------------------------- ROZLICZANIE
def settle(bet_type, selection, line, hs, aws):
    if bet_type == "ah":
        mine, opp = (hs, aws) if selection == "home" else (aws, hs)
        adj = mine + line
        return "WIN" if adj > opp else "LOSS" if adj < opp else "PUSH"
    total = hs + aws
    if selection == "over":
        return "WIN" if total > line else "LOSS" if total < line else "PUSH"
    return "WIN" if total < line else "LOSS" if total > line else "PUSH"


def calc_profit(result, odds):
    if result == "WIN":
        return round(STAKE * (odds - 1), 2)
    if result == "LOSS":
        return -STAKE
    return 0.0


def get_stats():
    total, wins, profit = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(result='WIN'),0), COALESCE(SUM(profit),0) "
        "FROM tips3 WHERE settled = 1 AND result != 'VOID'").fetchone()
    if not total:
        return ""
    yld = profit / (total * STAKE) * 100
    return f"\n\n📊 {total} tipów | W: {wins} | Zysk: {profit:+.2f} {CURRENCY} | Yield: {yld:+.1f}%"


def describe(bet_type, selection, line, unit):
    base = f"{selection.upper()} {line:+.1f}" if bet_type == "ah" else f"{selection.upper()} {line}"
    return base + {"sets": " (sety)", "h1": " (1. połowa)", "h2": " (2. połowa)"}.get(unit, "")


# ---------------------------------------------------------------- WYNIKI Z API
def fetch_apisports(sport, date):
    r = requests.get(API_SPORTS_URL[sport], headers={"x-apisports-key": API_KEY},
                     params={"date": date}, timeout=20)
    r.raise_for_status()
    data = r.json()
    if data.get("errors"):
        log.warning("API-Sports errors: %s", data["errors"])
        _diag["api_error"] = str(data["errors"])[:200]
    out, seen = [], []
    for g in data.get("response", []):
        try:   # zapamiętujemy wszystkie mecze z dnia (także niezakończone) - tylko do diagnostyki
            st = (g["fixture"]["status"] if sport == "football" else g["status"]).get("short")
            seen.append((g["teams"]["home"]["name"], g["teams"]["away"]["name"], st))
        except (KeyError, TypeError, AttributeError):
            pass
        try:
            h1 = h2 = None
            if sport == "football":
                ok = g["fixture"]["status"]["short"] in ("FT", "AET", "PEN")
                ft = g["score"]["fulltime"]          # wynik po 90 minutach
                hs, aws = ft["home"], ft["away"]
                ht = g["score"].get("halftime") or {}   # wynik do przerwy
                if None not in (ht.get("home"), ht.get("away"), hs, aws):
                    h1 = (int(ht["home"]), int(ht["away"]))
                    h2 = (int(hs) - h1[0], int(aws) - h1[1])
            else:
                ok = g["status"]["short"] in ("FT", "AOT")
                sc = g["scores"]
                hs, aws = sc["home"]["total"], sc["away"]["total"]
                qs = [sc[s].get(k) for s in ("home", "away") for k in ("quarter_1", "quarter_2")]
                if None not in qs:
                    h1 = (int(qs[0]) + int(qs[1]), int(qs[2]) + int(qs[3]))
            if ok and hs is not None and aws is not None:
                out.append({"home": g["teams"]["home"]["name"], "away": g["teams"]["away"]["name"],
                            "main": (int(hs), int(aws)), "sets": None, "void": False, "h1": h1, "h2": h2})
        except (KeyError, TypeError):
            continue
    _fetch_info[(sport, date)] = {"total": len(data.get("response", [])), "finished": len(out), "seen": seen[:600],
                                  "error": str(data["errors"])[:160] if data.get("errors") else ""}
    return out


def iter_comps(node):
    if isinstance(node, dict):
        if isinstance(node.get("competitors"), list) and "status" in node:
            yield node
        else:
            for v in node.values():
                yield from iter_comps(v)
    elif isinstance(node, list):
        for v in node:
            yield from iter_comps(v)


def fetch_tennis(date):
    """ESPN (darmowe, bez klucza): ATP i WTA. Challenger/ITF nie są dostępne."""
    out = []
    for tour in ("atp", "wta"):
        try:
            r = requests.get(ESPN_TENNIS.format(tour=tour), params={"dates": date.replace("-", "")}, timeout=20)
            r.raise_for_status()
            data = r.json()
        except Exception:
            log.exception("Błąd ESPN (%s)", tour)
            continue
        for comp in iter_comps(data):
            try:
                cs = sorted(comp["competitors"], key=lambda c: c.get("order", 0))
                if len(cs) != 2:
                    continue
                names, lines = [], []
                for c in cs:
                    ath = c.get("athlete") or {}
                    names.append(ath.get("displayName") or ath.get("shortName") or "")
                    lines.append([int(float(l["value"])) for l in c.get("linescores", [])
                                  if l.get("value") is not None])
                if not all(names):
                    continue
                st = (comp.get("status") or {}).get("type") or {}
                txt = " ".join(str(st.get(k, "")) for k in ("name", "description", "detail", "shortDetail")).lower()
                void = any(w in txt for w in VOID_WORDS)
                if not st.get("completed") and not void:
                    continue
                gh, ga = sum(lines[0]), sum(lines[1])
                sh = sum(1 for x, y in zip(lines[0], lines[1]) if x > y)
                sa = sum(1 for x, y in zip(lines[0], lines[1]) if y > x)
                out.append({"home": names[0], "away": names[1], "main": (gh, ga),
                            "sets": (sh, sa), "void": void})
            except (KeyError, TypeError, ValueError):
                continue
    return out


def fetch_games(sport, date):
    return fetch_tennis(date) if sport == "tennis" else fetch_apisports(sport, date)


_calls = {"day": None, "n": 0}     # licznik zapytań do API-Sports w danej dobie (UTC)
_games_cache = {}                  # (sport, data) -> (czas, lista meczów), żeby nie pytać API w kółko
CACHE_SECONDS = 480


async def get_games(sport, date, probe=False):
    """Mecze z danego dnia. Zwraca None, gdy skończył się dzienny limit zapytań."""
    key = (sport, date)
    hit = _games_cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    if sport != "tennis":                       # ESPN (tenis) nie ma limitu, API-Sports ma
        today = datetime.now(timezone.utc).date()
        if API_DATE_WINDOW_DAYS > 0 and abs((datetime.fromisoformat(date).date() - today).days) > API_DATE_WINDOW_DAYS:
            # dzień poza oknem darmowego planu - nie tracimy na niego zapytania
            _fetch_info[key] = {"total": 0, "finished": 0, "seen": [],
                                "error": f"dzień poza oknem planu (±{API_DATE_WINDOW_DAYS} d od dziś), nie pytałem API"}
            return []
        if _calls["day"] != today:
            _calls["day"], _calls["n"] = today, 0
        if _calls["n"] >= (API_PROBE_BUDGET if probe else API_DAILY_LIMIT):
            log.warning("Limit zapytań API-Sports na dziś (%s) - pomijam", _calls["n"])
            return None
        _calls["n"] += 1
        wait = API_MIN_GAP_SECONDS - (time.time() - _last_call["t"])   # limit 10 zapytań na minutę
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call["t"] = time.time()
    try:
        games = await asyncio.to_thread(fetch_games, sport, date)
    except Exception:
        log.exception("Błąd API")
        return []
    if not (_fetch_info.get(key) or {}).get("error"):   # odpowiedzi z błędem nie zapamiętujemy
        _games_cache[key] = (time.time(), games)
    return games


# ---------------------------------------------------------------- RĘCZNE ROZLICZANIE
# Odpowiadasz (Reply) na wiadomość bota z typem i wklejasz kolorowy znak lub słowo:
#   zielony  -> WIN   (🟢 🟩 💚 ✅ ✔ ...  albo: win, wygrana)
#   pomarańczowy/żółty -> VOID (🟠 🟧 🧡 🟡 🔶 ...  albo: void, zwrot)
#   czerwony -> LOSS  (🔴 🟥 ❤ ❌ 🔻 ...  albo: lost, przegrana)
# Dowolny kształt, liczy się kolor: bot sprawdza nazwę znaku Unicode (GREEN / ORANGE / YELLOW / RED).
GREEN_EXTRA = set("✅✔☑")
RED_EXTRA = set("❌❎✖❤♥🛑⛔🚫")
ORANGE_EXTRA = set("⚠")
TIP_MSG = re.compile(r"\s*(HOME|AWAY|OVER|UNDER)\s+([+-]?\d+(?:\.\d+)?)(\s*\((?:sety|1\. połowa|2\. połowa)\))?\s*@\s*(\d+(?:\.\d+)?)"
                     r"\s*\n\s*(.+?)\s+vs\s+(.+?)\s*$", re.S)
RE_WIN = re.compile(r"\b(win|won|wygr\w*)", re.I)
RE_VOID = re.compile(r"\b(void|push|zwrot\w*|anul\w*)", re.I)
RE_LOSS = re.compile(r"\b(los[st]|lose|przegr\w*)", re.I)


def parse_manual(text):
    if not text:
        return None
    for c in text:
        if c in GREEN_EXTRA:
            return "WIN"
        if c in RED_EXTRA:
            return "LOSS"
        if c in ORANGE_EXTRA:
            return "VOID"
        words = unicodedata.name(c, "").split()
        if "GREEN" in words:
            return "WIN"
        if "ORANGE" in words or "YELLOW" in words:
            return "VOID"
        if "RED" in words:
            return "LOSS"
    if RE_WIN.search(text):
        return "WIN"
    if RE_VOID.search(text):
        return "VOID"
    if RE_LOSS.search(text):
        return "LOSS"
    return {"w": "WIN", "v": "VOID", "l": "LOSS"}.get(text.strip().lower())


async def manual_result(msg, context):
    """Ręczny wynik: odpowiedź na wiadomość bota (z typem albo z jego wynikiem, żeby poprawić)."""
    rep = msg.reply_to_message
    res = parse_manual(msg.text or msg.caption)
    if not rep or not res:
        return
    row = db.execute(
        "SELECT id, target_msg_id, home, away, bet_type, selection, line, odds, unit FROM tips3 "
        "WHERE target_msg_id = ? OR res_msg_id = ?", (rep.message_id, rep.message_id)).fetchone()
    if row:
        tip_id, tmsg, home, away, bet_type, sel, line, odds, unit = row
    else:
        # wiadomości nie ma w bazie (np. baza zniknęła po restarcie): odczytujemy typ z tekstu wiadomości bota
        t = parse_tip(rep.text or rep.caption or "")          # pełny typ z kanału
        m = None if t else TIP_MSG.match(rep.text or "")       # albo skrócona wiadomość bota
        if not t and not m:
            log.info("Wynik ręczny: odpowiedź nie dotyczy typu")
            await context.bot.send_message(
                chat_id=TARGET, reply_to_message_id=msg.message_id, allow_sending_without_reply=True,
                text="⚠️ Nie rozpoznaję tej wiadomości. Odpowiedz (Reply) na post z typem.")
            return
        if t:
            sel, line, unit, odds = t["selection"], t["line"], t["unit"], t["odds"]
            home, away, bet_type = t["home"], t["away"], t["bet_type"]
        else:
            unit = "sets" if "sety" in (m.group(3) or "") else "h1" if "1." in (m.group(3) or "") \
                else "h2" if "2." in (m.group(3) or "") else "main"
            sel, line = m.group(1).lower(), float(m.group(2))
            odds, home, away = float(m.group(4)), m.group(5).strip(), m.group(6).strip()
            bet_type = "ah" if sel in ("home", "away") else "ou"
        tmsg = rep.message_id
        ts = datetime.now(timezone.utc).isoformat()
        cur = db.execute(
            "INSERT INTO tips3 (source_msg_id, target_msg_id, sport, home, away, bet_type, selection, line, "
            "odds, unit, created_at, start_at, settled) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (None, tmsg, "manual", home, away, bet_type, sel, line, odds, unit, ts, ts))
        tip_id = cur.lastrowid
        log.info("Typ nie był w bazie, odtworzono go z wiadomości bota")
    profit = calc_profit(res, odds)
    db.execute("UPDATE tips3 SET settled = 1, result = ?, profit = ? WHERE id = ?", (res, profit, tip_id))
    db.commit()
    emoji, label = EMOJI[res], LABELS[res]
    sent = await reply(context, tmsg,
                       f"{emoji} {label} (ręcznie)\n{home} vs {away}\n"
                       f"{describe(bet_type, sel, line, unit)} @ {odds}\n"
                       f"{profit:+.2f} {CURRENCY}{get_stats()}", tip_id)
    log.info("Rozliczono ręcznie: %s vs %s -> %s", home, away, res)


# ---------------------------------------------------------------- BOT
def chat_matches(chat, ref):
    if ref is None:
        return False
    if isinstance(ref, int):
        return chat.id == ref
    return (chat.username or "").lower() == ref.lstrip("@").lower()


async def on_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.channel_post
    if not msg:
        return
    text = msg.text or msg.caption
    log.info("Post z kanału: id=%s username=%s", msg.chat_id, msg.chat.username)

    when = datetime.now(timezone.utc).strftime("%H:%M UTC")
    chan = msg.chat.username or msg.chat_id
    from_target = chat_matches(msg.chat, TARGET)
    if from_target:
        # Na kanale docelowym: "status", ręczny wynik (odpowiedź kolorowym znakiem) albo typ do rozliczenia.
        try:
            if (text or "").strip().lower() in ("status", "/status"):
                await send_status(context)
                return
            if msg.reply_to_message:
                _diag["post"] = f"{when}, kanał docelowy, odpowiedź na post (ręczny wynik)"
                await manual_result(msg, context)
                return
        except Exception:
            log.exception("Błąd przy obsłudze posta na kanale docelowym")
            return
    elif SOURCE is None or not chat_matches(msg.chat, SOURCE):
        _diag["post"] = f"{when}, kanał {chan}, pominięty (bot czyta typy z kanału docelowego, a SOURCE_CHAT_ID to inny)"
        return

    urls = [unquote_plus(e.url) for e in (msg.entities or msg.caption_entities or []) if getattr(e, "url", None)]
    tip = parse_tip(text, " ".join(urls))
    if not tip:
        log.info("Nie rozpoznano typu w tym poście")
        sample = (text or "(brak tekstu - to zdjęcie albo plik?)")[:70].replace("\n", " / ")
        _diag["post"] = f"{when}, kanał {chan}, NIE rozpoznano typu. Początek posta: {sample}"
        return

    # ten sam typ mógł wpaść z dwóch kanałów albo jako powtórny alert - nie rozliczamy go dwa razy
    since = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat()
    dup = db.execute(
        "SELECT 1 FROM tips3 WHERE settled = 0 AND home = ? AND away = ? AND bet_type = ? AND selection = ? "
        "AND line = ? AND unit = ? AND created_at > ?",
        (tip["home"], tip["away"], tip["bet_type"], tip["selection"], tip["line"], tip["unit"], since)).fetchone()
    if dup:
        _diag["post"] = f"{when}, kanał {chan}, typ rozpoznany, ale ten sam typ już czeka na wynik (pominięto duplikat)"
        return
    _diag["post"] = f"{when}, kanał {chan}, typ rozpoznany" + (" (rozliczę go pod tym postem)" if from_target else "")

    now = datetime.now(timezone.utc)
    start_at = tip["start_at"] or (now + tip["start_in"])
    out = (f"{describe(tip['bet_type'], tip['selection'], tip['line'], tip['unit'])} @ {tip['odds']}\n"
           f"{tip['home']} vs {tip['away']}")
    try:
        if from_target:
            anchor = msg.message_id      # typ już jest na kanale docelowym: wynik pojawi się jako odpowiedź pod nim
        else:
            anchor = (await context.bot.send_message(chat_id=TARGET, text=out)).message_id
        db.execute(
            """INSERT INTO tips3 (source_msg_id, target_msg_id, sport, home, away, bet_type,
               selection, line, odds, unit, created_at, start_at, next_check, hint)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (msg.message_id, anchor, tip["sport"], tip["home"], tip["away"],
             tip["bet_type"], tip["selection"], tip["line"], tip["odds"], tip["unit"],
             now.isoformat(), start_at.isoformat(), None, tip["hint"]))
        db.commit()
        log.info("Zapisano typ: %s", out.replace("\n", " | "))
    except Exception:
        log.exception("Nie udało się wysłać/zapisać typu (czy bot jest adminem na kanale docelowym?)")


async def reply(context, target_msg_id, text, tip_id=None):
    sent = await context.bot.send_message(chat_id=TARGET, text=text, reply_to_message_id=target_msg_id,
                                          allow_sending_without_reply=True)
    if tip_id is not None:   # zapamiętujemy wiadomość z wynikiem, żeby można ją było poprawić odpowiedzią
        db.execute("UPDATE tips3 SET res_msg_id = ? WHERE id = ?", (sent.message_id, tip_id))
        db.commit()
    return sent


async def send_status(context):
    """Po wpisaniu na kanale słowa 'status' bot pokazuje, co u niego słychać (bez zaglądania w logi)."""
    open_n = db.execute("SELECT COUNT(*) FROM tips3 WHERE settled = 0").fetchone()[0]
    done_n = db.execute("SELECT COUNT(*) FROM tips3 WHERE settled = 1").fetchone()[0]
    lines = ["🔧 Status bota",
             f"Klucz API-Sports: {'ustawiony' if API_KEY else 'BRAK (dodaj SPORTS_API_KEY w Railway)'}",
             f"Typy czytam z: kanał docelowy{' + ' + str(SOURCE) if SOURCE is not None else ''}",
             f"Baza: {DB_PATH} | rozliczone: {done_n} | czekają: {open_n}",
             f"Zapytania API-Sports dziś: {_calls['n']}/{API_DAILY_LIMIT}",
             f"Ostatnie sprawdzanie: {_diag['check'] or 'jeszcze nie było'}",
             f"Ostatni błąd API: {_diag['api_error'] or 'brak'}",
             f"Ostatni post: {_diag['post'] or 'bot nie dostał jeszcze żadnego posta od startu'}",
             f"Ostatnie szukanie wyniku: {_diag['search'] or 'jeszcze nie było'}"]
    for home, away, sport, probed, tries in db.execute(
            "SELECT home, away, sport, probed, tries FROM tips3 WHERE settled = 0 ORDER BY id DESC LIMIT 8"):
        lines.append(f"• {home} vs {away} ({sport}), sprawdzone od razu: {'tak' if probed else 'nie'}, prób: {tries}")
    await context.bot.send_message(chat_id=TARGET, text="\n".join(lines))


def describe_search(sport, home, away, dates):
    """Krótki opis, co zwróciło API i który mecz był najbardziej podobny (do raportu 'status')."""
    parts, best = [], (0.0, None)
    for d in dates:
        info = _fetch_info.get((sport, d.isoformat()))
        if not info:
            parts.append(f"{d.isoformat()}: brak danych")
            continue
        parts.append(f"{d.isoformat()}: {info['total']} meczów, {info['finished']} zakończonych"
                     + (f" [BŁĄD API: {info['error']}]" if info.get("error") else ""))
        for h, a, st in info["seen"]:
            s = max(min(sim(home, h), sim(away, a)), min(sim(home, a), sim(away, h)))
            if s > best[0]:
                best = (s, (h, a, st, d.isoformat()))
    txt = "; ".join(parts)
    if best[1]:
        h, a, st, dd = best[1]
        txt += f". Najbardziej podobny: {h} vs {a} ({dd}, status {st}, zgodność {best[0]:.2f})"
    else:
        txt += ". Brak podobnych meczów w API"
    return txt


async def check_results(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(timezone.utc)
    _diag["check"] = now.strftime("%Y-%m-%d %H:%M UTC")
    rows = db.execute(
        "SELECT id, target_msg_id, sport, home, away, bet_type, selection, line, odds, unit, "
        "start_at, tries, next_check, hint, probed FROM tips3 WHERE settled = 0").fetchall()

    for (tip_id, tmsg, sport, home, away, bet_type, sel, line, odds, unit,
         start_at, tries, next_check, hint, probed) in rows:
        try:
            start = datetime.fromisoformat(start_at)
            age = now - start
            # Pierwsze sprawdzenie ("probe") robimy od razu, bez względu na datę: jeśli mecz z ostatnich
            # dni jest już zakończony w API, typ zostaje rozliczony natychmiast. Dopiero potem czekamy.
            probe = not probed
            if not probe:
                if age < timedelta(minutes=MIN_WAIT.get(sport, 120)):
                    continue
                if next_check and now < datetime.fromisoformat(next_check):
                    continue

            if not probe and age > timedelta(hours=GIVE_UP_HOURS):
                db.execute("UPDATE tips3 SET settled = 2 WHERE id = ?", (tip_id,))
                db.commit()
                await reply(context, tmsg, f"⚠️ Nie znalazłem wyniku w API: {home} vs {away}\n"
                                           f"Rozlicz ręcznie: odpowiedz na tę wiadomość znakiem 🟢 🟠 lub 🔴.", tip_id)
                continue

            if sport != "tennis" and not API_KEY:
                log.warning("Brak SPORTS_API_KEY w Railway - nie mogę szukać wyniku: %s vs %s", home, away)
                continue

            # w które dni szukać: dzień startu, a jeśli w poście była data, to ona i dzień przed/po
            # (API i serwis z typami mogą liczyć dni w różnych strefach czasowych)
            day = timedelta(days=1)
            if probe:   # szybkie sprawdzenie: dziś, wczoraj i dni z posta
                dates = [now.date(), now.date() - day]
            else:
                dates = [start.date()]
            if hint:
                hd = datetime.fromisoformat(hint).date()
                dates += [hd - day, hd, hd + day]
            elif tries >= 2 and not probe:
                dates.append(start.date() - day)
            dates = list(dict.fromkeys(dates))

            game, flipped, skipped = None, False, False
            for d in dates:   # po znalezieniu meczu nie pytamy API o kolejne dni
                games = await get_games(sport, d.isoformat(), probe)
                if games is None:
                    skipped = True
                    break
                game, flipped = find_game(sport, home, away, games)
                if game:
                    break
            log.info("Szukam wyniku%s: %s vs %s (%s), dni: %s -> %s", " (od razu)" if probe else "",
                     home, away, sport, [x.isoformat() for x in dates],
                     "ZNALEZIONO" if game else ("pominięto (limit)" if skipped else "brak"))
            if not game and not skipped:
                _diag["search"] = f"{home} vs {away} -> " + describe_search(sport, home, away, dates)
                log.info("Diagnostyka: %s", _diag["search"])
            if probe and not game:
                db.execute("UPDATE tips3 SET probed = 1 WHERE id = ?", (tip_id,))
                db.commit()
                continue
            if not game and skipped:
                continue
            if not game:
                delay = timedelta(minutes=20) if tries < 6 else timedelta(hours=3)
                db.execute("UPDATE tips3 SET tries = tries + 1, next_check = ? WHERE id = ?",
                           ((now + delay).isoformat(), tip_id))
                db.commit()
                continue

            if game["void"]:
                db.execute("UPDATE tips3 SET settled = 1, result = 'VOID', profit = 0 WHERE id = ?", (tip_id,))
                db.commit()
                await reply(context, tmsg, f"{EMOJI['VOID']} VOID (krecz/walkower/odwołany)\n"
                                           f"{home} vs {away}{get_stats()}", tip_id)
                continue

            if unit in ("h1", "h2"):
                score = game.get(unit)
                if not score:   # API nie podaje wyniku do przerwy dla tego meczu - spróbujemy później
                    log.warning("Brak wyniku połowy w API dla %s vs %s", home, away)
                    _diag["search"] = f"{home} vs {away} -> mecz znaleziony, ale API nie podaje wyniku połówek"
                    delay = timedelta(minutes=20) if tries < 6 else timedelta(hours=3)
                    db.execute("UPDATE tips3 SET tries = tries + 1, probed = 1, next_check = ? WHERE id = ?",
                               ((now + delay).isoformat(), tip_id))
                    db.commit()
                    continue
            elif unit == "sets" and game["sets"]:
                score = game["sets"]
            else:
                score = game["main"]
            hs, aws = score
            if flipped:
                hs, aws = aws, hs

            result = settle(bet_type, sel, line, hs, aws)
            if result == "PUSH":      # remis na linii = zwrot stawki
                result = "VOID"
            profit = calc_profit(result, odds)
            db.execute("UPDATE tips3 SET settled = 1, result = ?, profit = ? WHERE id = ?",
                       (result, profit, tip_id))
            db.commit()
            await reply(context, tmsg,
                        f"{EMOJI[result]} {LABELS[result]}\n{home} {hs}-{aws} {away}\n"
                        f"{describe(bet_type, sel, line, unit)} @ {odds}\n"
                        f"{profit:+.2f} {CURRENCY}{get_stats()}", tip_id)
        except Exception:
            log.exception("Błąd przy rozliczaniu typu %s", tip_id)


def main():
    if not BOT_TOKEN:
        raise ValueError("Brak BOT_TOKEN w zmiennych Railway")
    if TARGET is None:
        raise ValueError("Brak TARGET_CHAT_ID w zmiennych Railway (np. @nazwa_kanalu)")
    log.info("Baza: %s | typy czytam z kanału docelowego %s i źródła: %s", DB_PATH, TARGET, SOURCE or "brak")
    log.info("Klucz API-Sports: %s", "ustawiony" if API_KEY else "BRAK - piłka i koszykówka nie będą rozliczane")
    # po każdym starcie sprawdzamy od nowa wszystkie typy czekające na wynik (np. po poprawce w kodzie)
    db.execute("UPDATE tips3 SET probed = 0, next_check = NULL WHERE settled = 0")
    db.commit()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, on_channel_post))
    app.job_queue.run_repeating(check_results, interval=300, first=30)
    log.info("Bot gotowy")
    app.run_polling(allowed_updates=["channel_post"])


if __name__ == "__main__":
    main()
