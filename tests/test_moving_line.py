import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_moving_line.db")

import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "moving_line.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def future(days=2):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def past(hours=2):
    return (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def make_user(name, balance=1000.0, is_admin=0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, is_admin, appmod.now_str(), f"{name}@example.com"),
    )
    db.commit()
    uid = cur.lastrowid
    db.close()
    return uid


def login(client, username, password="secret1"):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": password, "csrf_token": csrf(r)},
                       follow_redirects=True)


def make_ml_market(line=80.0, unit="%", step=1.0, lo=None, hi=None, closes_at=None, created_by=None):
    db = appmod.connect()
    mid = appmod.create_market(
        db, "What will the physics test average be?",
        "The official class average announced by the teacher in Canvas.",
        "Classes", closes_at or future(), ["Over", "Under"], appmod.market_b(2),
        created_by=created_by, ou_line=appmod.round_tenth(line), ou_unit=unit,
        line_step=step, line_min=lo, line_max=hi,
    )
    db.close()
    return mid


def _line(db, mid):
    return db.execute("SELECT ou_line FROM markets WHERE id = ?", (mid,)).fetchone()["ou_line"]


def _row(db, mid):
    return db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()


def _expected(db, mid, pressure):
    """Where the line should be once open Over minus Under stakes total `pressure`."""
    return appmod.line_for_pressure(_row(db, mid), pressure)


def test_exact_line_movement_and_rounded_display(env):
    u1 = make_user("alice", 2000.0)
    mid = make_ml_market(line=80.0, step=1.0, lo=0.0, hi=100.0)

    db = appmod.connect()
    # Bet Ⓜ500 on Over -> locks the current line 80.0, then the line moves up a bit under 5 steps
    appmod.execute_line_bet(db, u1, mid, "over", 500.0)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    bet = db.execute("SELECT * FROM line_bets WHERE market_id = ?", (mid,)).fetchone()
    assert m["ou_line"] == _expected(db, mid, 500.0)
    assert 84.5 < m["ou_line"] < 85.0  # close to 1 step per Ⓜ100 near the opening line
    assert bet["locked_line"] == 80.0
    assert bet["stake"] == 500.0

    # Bet Ⓜ33 on Under -> locks that line, then moves it back down, stored exactly
    first_line = m["ou_line"]
    u3 = make_user("carol", 2000.0)
    appmod.execute_line_bet(db, u3, mid, "under", 33.0)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    bet2 = db.execute("SELECT * FROM line_bets WHERE market_id = ? ORDER BY id DESC LIMIT 1", (mid,)).fetchone()
    assert m["ou_line"] == _expected(db, mid, 467.0)
    assert bet2["locked_line"] == first_line
    # The next bet locks the exact stored line; people only see 1 decimal place
    appmod.execute_line_bet(db, u1, mid, "over", 1.0)
    bet3 = db.execute("SELECT * FROM line_bets WHERE market_id = ? ORDER BY id DESC LIMIT 1", (mid,)).fetchone()
    assert bet3["locked_line"] == m["ou_line"]
    shown = appmod.line_text(m["ou_line"], "%")
    assert re.fullmatch(r"\d+\.\d%", shown)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    b = appmod.bundle(db, m)
    assert b["moving_line"]["text"] == b["ou"]["text"] == appmod.line_text(m["ou_line"], "%")

    # Clamping at max bound (100.0)
    u2 = make_user("whale", 5000.0)
    appmod.execute_line_bet(db, u2, mid, "over", 5000.0)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    assert m["ou_line"] == 100.0
    db.close()


def test_no_free_middle_and_no_cashout_arbitrage(env):
    alice = make_user("alice", 2000.0)
    bob = make_user("bob", 2000.0)
    mid = make_ml_market(line=80.0, step=2.0)

    db = appmod.connect()
    # Alice bets Ⓜ100 Over -> locks 80.0, line moves up about 2
    appmod.execute_line_bet(db, alice, mid, "over", 100.0)
    bet_id = db.execute("SELECT id FROM line_bets WHERE user_id = ?", (alice,)).fetchone()["id"]
    bal_after_bet = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"]
    assert bal_after_bet == 1900.0

    # Immediate cash-out must NEVER mint coins (<= stake)
    appmod.cashout_line_bet(db, alice, bet_id)
    bal_after_cashout = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"]
    assert bal_after_cashout <= 2000.0
    m = db.execute("SELECT ou_line FROM markets WHERE id = ?", (mid,)).fetchone()
    assert m["ou_line"] == 80.0  # line moved back to 80.0

    # Now Alice bets Over Ⓜ100 (locks 80.0), then Bob bets Over Ⓜ400 (line -> about 90)
    appmod.execute_line_bet(db, alice, mid, "over", 100.0)
    bet2 = db.execute("SELECT * FROM line_bets WHERE user_id = ? AND status = 'open'", (alice,)).fetchone()
    appmod.execute_line_bet(db, bob, mid, "over", 400.0)
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    assert m["ou_line"] == _expected(db, mid, 500.0)
    assert 89.0 < m["ou_line"] < 90.0

    # The line moved Alice's way, but a cash-out still never pays more than the stake: a profit there could be
    # farmed with a second account pushing the line. Winnings come from being right at settlement.
    q_fav = appmod.quote_moving_line_cashout(m, bet2, move_line=True)
    assert q_fav["p_win"] > 0.5
    assert q_fav["gross"] == 100.0

    # Net worth includes Alice's open bet value
    worth_alice = appmod.net_worths(db)[alice]
    assert worth_alice > bal_after_cashout - 100.0
    db.close()


def test_small_bets_move_the_line_like_one_big_bet(env):
    alice = make_user("alice", 1000.0)
    split, whole = make_ml_market(line=85.0), make_ml_market(line=85.0)
    db = appmod.connect()
    for _ in range(50):
        appmod.execute_line_bet(db, alice, split, "over", 4.0)
    appmod.execute_line_bet(db, alice, whole, "over", 200.0)
    assert _line(db, split) == _line(db, whole) == _expected(db, whole, 200.0)
    avg = db.execute("SELECT AVG(locked_line) FROM line_bets WHERE market_id = ?", (split,)).fetchone()[0]
    whole_lock = db.execute("SELECT locked_line FROM line_bets WHERE market_id = ?", (whole,)).fetchone()[0]
    assert whole_lock == 85.0
    expected_avg = sum(_expected(db, split, 4.0 * i) for i in range(50)) / 50
    assert avg == pytest.approx(expected_avg) and avg > 85.0  # splitting up only gets you worse lines, never better
    db.close()


@pytest.mark.parametrize("stakes", [[4.0] * 100 + [600.0], [800.0, 200.0], [200.0, 800.0], [5000.0, 1000.0]])
@pytest.mark.parametrize("side", ["over", "under"])
@pytest.mark.parametrize("newest_first", [False, True])
def test_pushing_the_line_then_cashing_out_never_profits(env, stakes, side, newest_first):
    # Two accounts working together, so it also covers pushing the line for a friend
    users = [make_user("alice", 10000.0), make_user("bob", 10000.0)]
    mid = make_ml_market(line=85.0)
    db = appmod.connect()
    for i, stake in enumerate(stakes):
        appmod.execute_line_bet(db, users[i == len(stakes) - 1], mid, side, stake)
    bets = db.execute("SELECT id, user_id FROM line_bets ORDER BY id").fetchall()
    for bet in reversed(bets) if newest_first else bets:
        appmod.cashout_line_bet(db, bet["user_id"], bet["id"])
    assert db.execute("SELECT SUM(balance) FROM users").fetchone()[0] <= 20000.0
    assert _line(db, mid) == 85.0
    db.close()


def test_near_tie_settles_on_the_exact_line_and_shows_it(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid = make_ml_market(line=85.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 4.0)  # locks 85, line -> just under 85.04
    appmod.execute_line_bet(db, bob, mid, "over", 4.0)    # locks that, shown as 85% while open
    bob_line = db.execute("SELECT locked_line FROM line_bets WHERE user_id = ?", (bob,)).fetchone()[0]
    assert 85.0 < bob_line < 85.05 and appmod.line_text(bob_line, "%") == "85%"
    db.execute("UPDATE markets SET ou_result = 85.0 WHERE id = ?", (mid,))
    appmod.resolve_market(db, mid, appmod.get_outcomes(db, mid)[1]["id"])
    assert db.execute("SELECT status FROM line_bets WHERE user_id = ?", (bob,)).fetchone()["status"] == "lost"
    assert db.execute("SELECT status FROM line_bets WHERE user_id = ?", (alice,)).fetchone()["status"] == "pushed"
    detail = " ".join(str(v) for v in tuple(db.execute("SELECT * FROM activity WHERE kind = 'loss'").fetchone()))
    assert f"Over {bob_line:,.8f}".rstrip("0") + "%" in detail
    db.close()


def test_moving_line_limit_orders(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid = make_ml_market(line=80.0, step=1.0)

    db = appmod.connect()
    outs = appmod.get_outcomes(db, mid)
    over_id, under_id = outs[0]["id"], outs[1]["id"]

    # Alice places Over limit at <= 78.0 for Ⓜ100 (line is 80.0 -> sits open)
    msg = appmod.place_line_limit_order(db, alice, mid, over_id, 100.0, 78.0)
    assert "placed" in msg.lower()
    lo = db.execute("SELECT * FROM limit_orders WHERE user_id = ?", (alice,)).fetchone()
    assert lo["status"] == "open"
    assert lo["target_line"] == 78.0

    # Bob bets Under Ⓜ300 -> pushes line from 80.0 down to 77.0 -> triggers Alice's Over limit!
    appmod.execute_line_bet(db, bob, mid, "under", 300.0)
    lo = db.execute("SELECT * FROM limit_orders WHERE user_id = ?", (alice,)).fetchone()
    assert lo["status"] == "filled"
    alice_bet = db.execute("SELECT * FROM line_bets WHERE user_id = ?", (alice,)).fetchone()
    assert alice_bet is not None
    assert alice_bet["side"] == "over"
    assert alice_bet["locked_line"] <= 78.0
    assert alice_bet["stake"] == 100.0

    # Alice can't also take Under while she holds Over
    with pytest.raises(appmod.TradeError, match="open Over bet"):
        appmod.place_line_limit_order(db, alice, mid, under_id, 50.0, 77.0)

    # Marketable Under limit for someone else (line is 78.0, Under at 77.0 or higher fills immediately)
    carol = make_user("carol", 1000.0)
    msg2 = appmod.place_line_limit_order(db, carol, mid, under_id, 50.0, 77.0)
    assert "filled immediately" in msg2.lower()
    db.close()


def test_per_ticket_resolution_win_loss_push(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    carol = make_user("carol", 1000.0)
    mid = make_ml_market(line=80.0, step=1.0)

    db = appmod.connect()
    # Alice bets Over Ⓜ200: locks 80.0, line -> about 82
    appmod.execute_line_bet(db, alice, mid, "over", 200.0)
    # Bob bets Over Ⓜ200: locks about 82, line -> about 84
    appmod.execute_line_bet(db, bob, mid, "over", 200.0)
    # Carol bets Under Ⓜ200: locks about 84, line -> back to Bob's line
    appmod.execute_line_bet(db, carol, mid, "under", 200.0)
    bob_line = db.execute("SELECT locked_line FROM line_bets WHERE user_id = ?", (bob,)).fetchone()[0]
    assert _line(db, mid) == bob_line

    # Actual measured value = Bob's line: Alice wins Over 80, Bob pushes, Carol wins Under about 84
    outs = appmod.get_outcomes(db, mid)
    db.execute("UPDATE markets SET ou_result = ? WHERE id = ?", (bob_line, mid))
    db.commit()
    appmod.resolve_market(db, mid, outs[0]["id"])

    bal = {r["id"]: r["balance"] for r in db.execute("SELECT id, balance FROM users")}
    assert bal[alice] == 1200.0  # 1000 - 200 + 400
    assert bal[bob] == 1000.0    # 1000 - 200 + 200 (push)
    assert bal[carol] == 1200.0  # 1000 - 200 + 400

    statuses = {r["user_id"]: r["status"] for r in db.execute("SELECT user_id, status FROM line_bets WHERE market_id = ?", (mid,))}
    assert statuses[alice] == "won"
    assert statuses[bob] == "pushed"
    assert statuses[carol] == "won"
    db.close()


def test_cancel_market_refunds_line_bets(env):
    alice = make_user("alice", 1000.0)
    mid = make_ml_market(line=80.0, step=1.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 150.0)
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"] == 850.0
    appmod.cancel_market(db, mid)
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"] == 1000.0
    st = db.execute("SELECT status FROM line_bets WHERE market_id = ?", (mid,)).fetchone()["status"]
    assert st == "refunded"
    db.close()


def test_http_routes_and_quote_and_cashout(env):
    make_user("admin", 2000.0, is_admin=1)
    make_user("trader", 1000.0)
    mid = make_ml_market(line=80.0, unit="%", step=1.0)

    login(env, "trader")
    r = env.get(f"/market/{mid}")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "Moving Line" in body
    assert "80%" in body

    db = appmod.connect()
    over_id = appmod.get_outcomes(db, mid)[0]["id"]
    db.close()

    # /api/quote returns moving_line payload
    q = env.get(f"/api/quote?market={mid}&outcome={over_id}&action=buy&value=200").get_json()
    assert q["ok"] is True
    assert q["moving_line"] is True
    assert q["locked_line"] == 80.0
    db = appmod.connect()
    assert q["new_line"] == _expected(db, mid, 200.0)
    db.close()
    assert q["shares"] == 400.0

    # Place bet via POST /market/<mid>/trade
    tok = csrf(r)
    r2 = env.post(f"/market/{mid}/trade", data={
        "csrf_token": tok, "outcome_id": over_id, "action": "buy",
        "order_type": "market", "value": "200", "worst_line": "80.0",
    }, follow_redirects=True)
    assert r2.status_code == 200
    assert "Over 80%" in r2.get_data(as_text=True)

    # Check portfolio renders open moving-line bet
    rp = env.get("/portfolio")
    assert rp.status_code == 200
    assert "Open moving-line bets" in rp.get_data(as_text=True)

    # Cash out via POST /line-bets/<bid>/cashout
    db = appmod.connect()
    bid = db.execute("SELECT id FROM line_bets WHERE market_id = ?", (mid,)).fetchone()["id"]
    db.close()
    r3 = env.post(f"/line-bets/{bid}/cashout", data={"csrf_token": csrf(rp)}, follow_redirects=True)
    assert r3.status_code == 200
    assert "Cashed out" in r3.get_data(as_text=True)


def test_custom_line_step_and_sell_tab_and_standard_cashout(env):
    # Custom line_step parsing (accepts arbitrary positive values, rejects invalid)
    ml, err = appmod.parse_moving_line_fields({"ou_line": "80.0", "ou_unit": "%", "line_step": "1.75"})
    assert err is None and ml["line_step"] == 1.75
    _, err_bad = appmod.parse_moving_line_fields({"ou_line": "80.0", "line_step": "0"})
    assert err_bad is not None

    make_user("trader", 1000.0)
    mid = make_ml_market(line=80.0, unit="%", step=1.75)
    login(env, "trader")

    db = appmod.connect()
    over_id = appmod.get_outcomes(db, mid)[0]["id"]
    db.close()

    r = env.get(f"/market/{mid}")
    r2 = env.post(f"/market/{mid}/trade", data={
        "csrf_token": csrf(r), "outcome_id": over_id, "action": "buy",
        "order_type": "market", "value": "100",
    }, follow_redirects=True)
    assert r2.status_code == 200
    assert 'id="ml-sell-bet"' in r2.get_data(as_text=True)

    # Sell via the standard Sell tab (POST /market/<mid>/trade with action=sell & bet_id)
    db = appmod.connect()
    bid = db.execute("SELECT id FROM line_bets WHERE market_id = ?", (mid,)).fetchone()["id"]
    db.close()
    r3 = env.post(f"/market/{mid}/trade", data={
        "csrf_token": csrf(r2), "action": "sell", "bet_id": bid,
    }, follow_redirects=True)
    assert r3.status_code == 200
    assert "Cashed out" in r3.get_data(as_text=True)

    # Standard Yes/No market: Cash out button sells 100% of held shares
    db = appmod.connect()
    std_mid = appmod.create_market(
        db, "Will it snow tomorrow?", "Official NWS forecast confirms measurable snow at MAMS.",
        "Other", future(), ["Yes", "No"], appmod.market_b(2),
    )
    yes_id = appmod.get_outcomes(db, std_mid)[0]["id"]
    db.close()

    rs = env.get(f"/market/{std_mid}")
    rs2 = env.post(f"/market/{std_mid}/trade", data={
        "csrf_token": csrf(rs), "outcome_id": yes_id, "action": "buy", "value": "100",
    }, follow_redirects=True)
    assert "cashout-position" in rs2.get_data(as_text=True)
    rs3 = env.post(f"/market/{std_mid}/cashout-position", data={
        "csrf_token": csrf(rs2), "outcome_id": yes_id, "side": "for",
    }, follow_redirects=True)
    assert rs3.status_code == 200
    db = appmod.connect()
    rem = db.execute("SELECT shares FROM positions WHERE outcome_id = ?", (yes_id,)).fetchone()
    assert rem is None or rem["shares"] < 1e-6
    db.close()


def test_cash_out_shows_what_it_pays(env):
    alice, bob = make_user("alice", 1000.0), make_user("bob", 1000.0)
    mid = make_ml_market(line=80.0, closes_at=(datetime.now() + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S"))
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 200.0)
    appmod.execute_line_bet(db, alice, mid, "over", 100.0)
    appmod.execute_line_bet(db, bob, mid, "under", 50.0)
    login(env, "alice")
    page = env.get(f"/market/{mid}").get_data(as_text=True)
    bets = db.execute("SELECT * FROM line_bets WHERE user_id = ? ORDER BY id", (alice,)).fetchall()
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    first = appmod.quote_moving_line_cashout(m, bets[0])
    assert first["late"] > 0 and f"Ⓜ{first['net']:,.2f}" in page  # shown after the late fee

    # net worth = cashing everything out one after another
    worth = appmod.net_worths(db)[alice]
    second_before = appmod.quote_moving_line_cashout(m, bets[1])["net"]
    bal = lambda: db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    start = bal()
    appmod.cashout_line_bet(db, alice, bets[0]["id"], min_net=first["net"])
    assert bal() == pytest.approx(start + first["net"])

    # the other bet is now worth less, so a click with the old value is refused and nothing changes
    with pytest.raises(appmod.TradeError, match="line moved"):
        appmod.cashout_line_bet(db, alice, bets[1]["id"], min_net=second_before + 1.0)
    assert db.execute("SELECT status FROM line_bets WHERE id = ?", (bets[1]["id"],)).fetchone()[0] == "open"
    m = db.execute("SELECT * FROM markets WHERE id = ?", (mid,)).fetchone()
    q = appmod.quote_moving_line_cashout(m, bets[1])
    appmod.cashout_line_bet(db, alice, bets[1]["id"], min_net=q["net"])
    # gross values add up to the net worth figure (net worth leaves out late fees, like normal markets)
    assert worth == pytest.approx(start + first["gross"] + q["gross"], abs=0.02)
    db.close()


def test_market_page_has_live_hooks_and_lock_labels(env):
    make_user("alice", 1000.0)
    mid = make_ml_market(line=80.0, step=1.0, lo=0.0, hi=100.0)
    login(env, "alice")
    html = env.get(f"/market/{mid}").get_data(as_text=True)
    assert 'data-live-state="open"' in html and 'id="chart-history"' in html
    assert 'data-ml-lock="0"' in html and 'data-ml-lock="1"' in html  # buttons show the line you'd lock
    assert 'data-line-min="0.0"' in html and 'data-line-max="100.0"' in html
    assert "50¢" not in html  # moving lines are priced by the line, not a 50¢ price


def test_one_account_cannot_hold_both_sides(env):
    alice = make_user("alice", 1000.0)
    mid = make_ml_market(line=80.0, step=2.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 100.0)  # locks 80, line -> 82
    with pytest.raises(appmod.TradeError, match="open Over bet"):
        appmod.execute_line_bet(db, alice, mid, "under", 100.0)
    appmod.execute_line_bet(db, alice, mid, "over", 50.0)   # adding to the same side is fine
    # An Under limit order that would fill later is skipped, not filled
    outs = appmod.get_outcomes(db, mid)
    db.execute("INSERT INTO limit_orders (user_id, market_id, outcome_id, side, action, limit_price, target_line, "
               "amount, remaining, status, created_at, updated_at) VALUES (?, ?, ?, 'for', 'buy', 0.5, 70.0, 50, 50, "
               "'open', ?, ?)", (alice, mid, outs[1]["id"], appmod.now_str(), appmod.now_str()))
    db.commit()
    bob = make_user("bob", 1000.0)
    appmod.execute_line_bet(db, bob, mid, "over", 100.0)
    assert db.execute("SELECT COUNT(*) FROM line_bets WHERE user_id = ? AND side = 'under'", (alice,)).fetchone()[0] == 0
    # After cashing out every Over bet, Under is allowed
    for b in db.execute("SELECT id FROM line_bets WHERE user_id = ? AND status = 'open'", (alice,)).fetchall():
        appmod.cashout_line_bet(db, alice, b["id"])
    appmod.execute_line_bet(db, alice, mid, "under", 100.0)
    db.close()


def test_pages_are_gzipped_and_live_polls_skip_unchanged_pages(env):
    import gzip
    make_user("trader", 1000.0)
    bob = make_user("bob", 1000.0)
    mid = make_ml_market(line=80.0)
    login(env, "trader")
    gz = {"Accept-Encoding": "gzip"}
    r = env.get(f"/market/{mid}", headers=gz)
    assert r.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in r.headers["Vary"]
    version = r.headers["X-Live-Version"]
    assert f'data-live-version="{version}"' in gzip.decompress(r.data).decode()
    assert "Content-Encoding" not in env.get(f"/market/{mid}").headers  # clients that can't take gzip get plain

    live = {"X-Live": "1", "X-Live-Version": version}
    r = env.get(f"/market/{mid}", headers=live)
    assert r.status_code == 204 and r.data == b""
    db = appmod.connect()
    appmod.execute_line_bet(db, bob, mid, "over", 10.0)
    db.close()
    r = env.get(f"/market/{mid}", headers=live)
    assert r.status_code == 200 and r.headers["X-Live-Version"] != version

    r = env.get(f"/static/app.js?v={appmod.ASSET_VERSION}", headers=gz)
    assert r.headers["Content-Encoding"] == "gzip" and "immutable" in r.headers["Cache-Control"]
    assert gzip.decompress(r.data) == open(os.path.join(appmod.BASE_DIR, "static", "app.js"), "rb").read()
    r.close()


def test_portfolio_only_values_the_viewer(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    mid = make_ml_market(line=80.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 100.0)
    appmod.execute_line_bet(db, bob, mid, "under", 50.0)
    everyone = appmod.open_book_values(db)
    assert appmod.open_book_values(db, alice) == {alice: everyone[alice]}
    db.close()


def test_market_starring_pins_to_top(env):
    make_user("alice", 1000.0)
    make_user("bob", 1000.0)
    db = appmod.connect()
    m1 = appmod.create_market(db, "First market by volume", "Resolved by official results announced at MAMS.",
                              "Other", future(5), ["Yes", "No"], appmod.market_b(2))
    m2 = appmod.create_market(db, "Second market to star", "Resolved by official results announced at MAMS.",
                              "Other", future(5), ["Yes", "No"], appmod.market_b(2))
    # Give m1 trading volume so it normally sorts ahead of m2
    yes1 = appmod.get_outcomes(db, m1)[0]["id"]
    uid_bob = db.execute("SELECT id FROM users WHERE username = 'bob'").fetchone()["id"]
    appmod.execute_trade(db, uid_bob, m1, yes1, "buy", 200.0)
    db.close()

    login(env, "alice")
    r0 = env.get("/")
    html0 = r0.get_data(as_text=True)
    assert html0.index("First market by volume") < html0.index("Second market to star")

    # Alice stars m2 via fetch JSON
    r_star = env.post(f"/market/{m2}/star", data={"csrf_token": csrf(r0)},
                      headers={"X-Requested-With": "fetch"})
    assert r_star.status_code == 200
    assert r_star.get_json() == {"ok": True, "starred": True}

    # For Alice, m2 now appears above m1 in the market grid
    html1 = env.get("/").get_data(as_text=True)
    grid1 = html1[html1.index('id="market-grid"'):]
    assert grid1.index("Second market to star") < grid1.index("First market by volume")

    # For Bob, m1 still appears above m2 (starring is per-user)
    login(env, "bob")
    html_bob = env.get("/").get_data(as_text=True)
    grid_bob = html_bob[html_bob.index('id="market-grid"'):]
    assert grid_bob.index("First market by volume") < grid_bob.index("Second market to star")


def test_open_markets_sort_by_closing_date_unless_pinned_or_starred(env):
    make_user("alice", 1000.0)
    db = appmod.connect()
    m_later = appmod.create_market(db, "Closes in 10 days", "Resolved by official results announced at MAMS.",
                                   "Other", future(10), ["Yes", "No"], appmod.market_b(2))
    m_sooner = appmod.create_market(db, "Closes in 2 days", "Resolved by official results announced at MAMS.",
                                    "Other", future(2), ["Yes", "No"], appmod.market_b(2))
    m_pinned = appmod.create_market(db, "Pinned closes in 20 days", "Resolved by official results announced at MAMS.",
                                    "Other", future(20), ["Yes", "No"], appmod.market_b(2))
    db.execute("UPDATE markets SET featured = 1 WHERE id = ?", (m_pinned,))
    db.commit()
    db.close()

    login(env, "alice")
    html = env.get("/").get_data(as_text=True)
    grid = html[html.index('id="market-grid"'):]
    # Pinned first, then closing soonest (2 days), then later (10 days)
    assert grid.index("Pinned closes in 20 days") < grid.index("Closes in 2 days") < grid.index("Closes in 10 days")


@pytest.mark.parametrize("stake", [10.0, 100.0, 1000.0, 5000.0])
@pytest.mark.parametrize("side", ["over", "under"])
def test_bet_then_cash_out_straight_away_never_profits(env, stake, side):
    alice = make_user("alice", 10000.0)
    mid = make_ml_market(line=80.0, step=1.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, side, stake)
    bet = db.execute("SELECT id FROM line_bets").fetchone()["id"]
    appmod.cashout_line_bet(db, alice, bet)
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] <= 10000.0
    m = _row(db, mid)
    assert m["ou_line"] == 80.0 and m["line_pressure"] == 0.0
    db.close()


def test_a_whale_dump_cant_wipe_out_other_bets(env):
    honest = [make_user(f"fan{i}", 1000.0) for i in range(3)]
    whale = make_user("whale", 20000.0)
    mid = make_ml_market(line=80.0, step=1.0)
    db = appmod.connect()
    for u in honest:
        appmod.execute_line_bet(db, u, mid, "over", 300.0)
    before = _line(db, mid)
    appmod.execute_line_bet(db, whale, mid, "under", 10000.0)
    after = _line(db, mid)
    # Ⓜ10,000 would have moved the old straight-line model 100 points; the bell curve damps it hard
    assert before - after < 40.0
    m = _row(db, mid)
    for b in db.execute("SELECT * FROM line_bets WHERE side = 'over'").fetchall():
        q = appmod.quote_moving_line_cashout(m, b, move_line=False)
        assert q["gross"] > 0.1 * b["stake"]  # hurt, but nowhere near Ⓜ0.00
    # each extra Ⓜ1,000 pushes the line less than the one before
    moves, last = [], _line(db, mid)
    for _ in range(3):
        appmod.execute_line_bet(db, whale, mid, "under", 1000.0)
        moves.append(last - _line(db, mid))
        last = _line(db, mid)
    assert moves[0] > moves[1] > moves[2] > 0
    db.close()


def test_backfill_keeps_existing_lines_where_they_are(env):
    alice, bob = make_user("alice", 2000.0), make_user("bob", 2000.0)
    mid = make_ml_market(line=80.0, step=1.0)
    db = appmod.connect()
    appmod.execute_line_bet(db, alice, mid, "over", 400.0)
    appmod.execute_line_bet(db, bob, mid, "under", 100.0)
    # pretend this market was made before the new columns: line set by the old model, nothing else stored
    db.execute("UPDATE markets SET ou_line = 83.0, line_anchor = NULL, line_pressure = 0 WHERE id = ?", (mid,))
    db.commit()
    appmod.backfill_line_pressure(db)
    m = _row(db, mid)
    assert m["line_pressure"] == 300.0
    assert appmod.line_for_pressure(m, 300.0) == pytest.approx(83.0, abs=1e-6)
    # and backing every stake out lands on the line's anchor, not some drifted value
    for b in db.execute("SELECT * FROM line_bets ORDER BY id DESC").fetchall():
        appmod.cashout_line_bet(db, b["user_id"], b["id"])
    assert _line(db, mid) == pytest.approx(m["line_anchor"], abs=1e-6)
    db.close()


def test_home_page_shows_the_line_not_fifty_cents(env):
    alice = make_user("alice", 5000.0)
    mid = make_ml_market(line=80.0)
    db = appmod.connect()
    db.execute("UPDATE markets SET featured = 1 WHERE id = ?", (mid,))
    db.commit()
    appmod.execute_line_bet(db, alice, mid, "over", 300.0)
    shown = appmod.line_text(_line(db, mid), "%")
    db.close()
    login(env, "alice")
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", env.get("/").get_data(as_text=True)))
    assert "50¢" not in text
    assert f"Over {shown} Under {shown}" in text
    assert "chance of Over" not in text
    assert f"moving line {shown} ▲" in text  # movers strip: the line and how far it moved
