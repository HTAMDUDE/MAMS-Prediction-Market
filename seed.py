"""Add a few example Mass Academy markets so the site isn't empty.

    python seed.py

Running the server locally (python app.py) also does this on startup.
"""

import random
import json
from datetime import datetime, timedelta

from app import (STARTING_BALANCE, TradeError, connect, create_market, delete_market, execute_trade, get_outcomes,
                 get_setting, log_activity, market_b, now_str, ou_labels, set_setting)

# Accounts that place the random sample bets. Their password hash isn't a real hash, so nobody can log in as them.
SAMPLE_TRADERS = ["sample_alex", "sample_blake", "sample_casey", "sample_drew", "sample_emery", "sample_finley",
                  "sample_harper", "sample_jordan"]

# (question, category, days until close, resolves-if rules, source, otherwise, outcomes[, extras])
# For an Over/Under market, give outcomes as None and put "ou_line" (and optionally "ou_unit") in extras.
# A Stocks Over/Under with "stock_ticker" settles itself from that stock's closing price on the closing day.
SAMPLES = [
    ("Will there be a snow day before winter break?", "Weather", 30,
     "Resolves YES if Mass Academy cancels a full day of school due to weather before the first day of winter break.",
     "The school's official closing announcement (email or website).",
     "A delayed opening or early dismissal does not count. If winter break is moved, the new first day is used.",
     ["Yes", "No"]),
    ("Will MAMS place top 3 at the regional Science Bowl?", "Competitions", 75,
     "Resolves YES if the official regional results list Mass Academy in 1st, 2nd or 3rd place.",
     "The official regional Science Bowl results page.",
     "If the event is cancelled or postponed past the closing date, this resolves NO.",
     ["Yes", "No"]),
    ("Which month will have the first snow day?", "Weather", 100,
     "The winner is the month of the first full-day weather cancellation this school year.",
     "The school's official closing announcement.",
     "\"None\" wins if there are no snow days by the end of March.",
     ["December", "January", "February", "March", "None"]),
    ("How many people will go to prom?", "Events", 150,
     "The winner is the range containing the number of students who attend Mass Academy's prom.",
     "The final attendance count announced by the prom organizers or student council.",
     "Tickets sold to people who don't show up don't count. If prom is cancelled, this market is cancelled and "
     "everyone is refunded.",
     ["Fewer than 40", "40-59", "60-79", "80-99"]),
    ("Will AAPL close over $250?", "Stocks", 14,
     "Resolves from Apple's (AAPL) official closing price on the closing day: Over if it closes above $250, "
     "Under if below.",
     "The official NASDAQ closing price.",
     "If the market is shut that day, the next trading day's close is used. A close of exactly $250 is a push "
     "and everyone is refunded.",
     None, {"ou_line": 250, "stock_ticker": "AAPL"}),
     ("How many people will attend cooking club?", "Events", 150,
          "The winner is the range containing the number of students who attend Mass Academy's prom.",
          "The final attendance count announced by the prom organizers or student council.",
          "Tickets sold to people who don't show up don't count. If prom is cancelled, this market is cancelled and "
          "everyone is refunded.",
          ["1-5", "5-10", "10-15", "20+"]),
    ("Will the class average on the next math test be over 85%?", "Academics", 20,
     "Resolves from the class average on the next math unit test, as reported by the teacher: Over if it is "
     "above 85%, Under if below.",
     "The class average announced by the math teacher.",
     "Retakes and curves applied after the average is first announced don't count. An average of exactly 85% is "
     "a push and everyone is refunded. If no test is given before the closing date, the market is cancelled.",
     None, {"ou_line": 85, "ou_unit": "%"}),
]

# site_settings key listing every sample market question that has been added. A sample market deleted on the site
# stays deleted; one taken out of SAMPLES is removed from the site.
SEEDED_KEY = "seeded_sample_markets"


def add_samples(db):
    """Bring the site's sample markets in line with SAMPLES. Returns how many were added."""
    samples = {q for q, *_ in SAMPLES}
    raw = get_setting(db, SEEDED_KEY)
    if raw:
        seeded = set(json.loads(raw))
    else:  # from before this was tracked: the samples on the site, plus any market the sample traders bet on
        ph = ",".join("?" * len(SAMPLE_TRADERS))
        seeded = samples & {r["question"] for r in db.execute("SELECT question FROM markets")}
        seeded |= {r["question"] for r in db.execute(
            f"SELECT DISTINCT m.question FROM markets m JOIN trades t ON t.market_id = m.id "
            f"JOIN users u ON u.id = t.user_id WHERE u.username IN ({ph})", SAMPLE_TRADERS)}

    for question in seeded - samples:  # taken out of SAMPLES
        for m in db.execute("SELECT id FROM markets WHERE question = ? AND created_by IS NULL AND status = 'open'",
                            (question,)).fetchall():
            delete_market(db, m["id"])
            print(f"Removed sample market: {question}")
        seeded.discard(question)

    existing = {r["question"] for r in db.execute("SELECT question FROM markets")}
    added = 0
    for question, category, days, description, source, otherwise, outcomes, *rest in SAMPLES:
        if question in existing or question in seeded:
            continue
        extras = rest[0] if rest else {}
        closes = (datetime.now() + timedelta(days=days)).replace(hour=15, minute=0, second=0, microsecond=0)
        while closes.weekday() >= 5:  # close on a weekday, so a stock market has a closing price that day
            closes += timedelta(days=1)
        line, unit = extras.get("ou_line"), extras.get("ou_unit", "")
        if line is not None:
            outcomes = ou_labels(line, unit)
        ticker = extras.get("stock_ticker")
        create_market(db, question, description, category, closes.strftime("%Y-%m-%d %H:%M:%S"),
                      outcomes, market_b(len(outcomes)), None, source, otherwise, ou_line=line, ou_unit=unit,
                      stock_ticker=ticker, stock_date=closes.date().isoformat() if ticker else None)
        seeded.add(question)
        added += 1
    set_setting(db, SEEDED_KEY, json.dumps(sorted(seeded)))
    add_volume(db)
    return added


def sample_trader_ids(db):
    ids = []
    for name in SAMPLE_TRADERS:
        row = db.execute("SELECT id FROM users WHERE username = ?", (name,)).fetchone()
        if row is None:
            cur = db.execute("INSERT INTO users (username, password_hash, balance, created_at) VALUES (?, '!', ?, ?)",
                             (name, STARTING_BALANCE * 20, now_str()))
            log_activity(db, cur.lastrowid, "signup", STARTING_BALANCE * 20, None, "Sample trader")
            row = {"id": cur.lastrowid}
        ids.append(row["id"])
    return ids


def add_volume(db):
    """Give every open sample market that nobody has bet on yet some random bets from the sample traders, spread
    over the last few days so the price chart has history."""
    questions = [s[0] for s in SAMPLES]
    ph = ",".join("?" * len(questions))
    markets = db.execute(f"SELECT id FROM markets WHERE status = 'open' AND question IN ({ph}) "
                         "AND NOT EXISTS (SELECT 1 FROM trades t WHERE t.market_id = markets.id)", questions).fetchall()
    if not markets:
        return
    traders = sample_trader_ids(db)
    for m in markets:
        mid = m["id"]
        outs = get_outcomes(db, mid)
        lean = [random.random() ** 2 for _ in outs]  # some outcomes get much more interest than others
        for _ in range(random.randint(8, 30)):
            outcome = random.choices(outs, weights=lean)[0]
            try:
                execute_trade(db, random.choice(traders), mid, outcome["id"], "buy", random.randint(10, 200))
            except TradeError:
                pass
        # spread the market's history over the past 1-7 days instead of all happening right now
        start = datetime.now() - timedelta(days=random.uniform(1, 7))
        span = (datetime.now() - start).total_seconds()
        db.execute("UPDATE markets SET created_at = ? WHERE id = ?", (start.strftime("%Y-%m-%d %H:%M:%S"), mid))
        for table in ("price_history", "trades", "activity"):
            ids = [r[0] for r in db.execute(f"SELECT id FROM {table} WHERE market_id = ? ORDER BY id", (mid,))]
            times = sorted(random.uniform(0, span) for _ in ids)
            if table == "price_history" and times:
                times[0] = 0  # the opening prices are from when the market was made
            for row_id, t in zip(ids, times):
                db.execute(f"UPDATE {table} SET created_at = ? WHERE id = ?",
                           ((start + timedelta(seconds=t)).strftime("%Y-%m-%d %H:%M:%S"), row_id))


if __name__ == "__main__":
    print(f"Added {add_samples(connect())} sample market(s).")
