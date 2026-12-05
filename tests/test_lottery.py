import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_lottery.db")

import credit  # noqa: E402
import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "lottery.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def make_user(name, balance=1000.0, is_admin=0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, is_admin, appmod.now_str(), f"{name}@example.com"),
    )
    uid = cur.lastrowid
    appmod.log_activity(db, uid, "signup", balance, None, "Starting balance")
    db.commit()
    db.close()
    return uid


def login(client, name):
    tok = csrf(client.get("/login"))
    client.post("/login", data={"csrf_token": tok, "username": name, "password": "secret1"})


def test_combinatorics_exact_counts():
    assert len(appmod.LOTTERY_ALL_CODES) == 336
    win = "472"
    counts = {"jackpot": 0, "match1000": 0, "match100": 0, "none": 0}
    for c in appmod.LOTTERY_ALL_CODES:
        tier, share = appmod.score_lottery_ticket(c, win)
        counts[tier] += 1
        assert share == appmod.LOTTERY_TIER_SHARES.get(tier, 0.0)
    assert counts == {"jackpot": 1, "match1000": 5, "match100": 150, "none": 180}
    assert sum(appmod.LOTTERY_TIER_SHARES.values()) == pytest.approx(1.0)

def test_next_draw_is_friday_245pm():
    # Monday -> same week Friday 14:45
    mon = datetime(2026, 12, 7, 10, 0, 0)
    nxt = appmod.next_lottery_draw_dt(mon)
    assert nxt.weekday() == 4
    assert (nxt.hour, nxt.minute, nxt.second) == (14, 45, 0)
    assert nxt.date() == datetime(2026, 12, 11).date()
    # Friday 14:45 -> next week Friday 14:45
    fri_exact = datetime(2026, 12, 11, 14, 45, 0)
    nxt2 = appmod.next_lottery_draw_dt(fri_exact)
    assert nxt2.date() == datetime(2026, 12, 18).date()


def test_buy_tickets_global_uniqueness_cap_sellout_and_net_worth(env):
    alice = make_user("alice", 20000.0)
    bob = make_user("bob", 20000.0)
    carol = make_user("carol", 20000.0)
    dave = make_user("dave", 20000.0)
    db = appmod.connect()

    # Net worth values each open ticket at Ⓜ50 (spending Ⓜ100 lowers net worth by Ⓜ50).
    nw_before = appmod.net_worths(db)[alice]
    codes_a = appmod.buy_lottery_tickets(db, alice, 100)
    assert len(codes_a) == 100
    assert len(set(codes_a)) == 100
    nw_after = appmod.net_worths(db)[alice]
    assert nw_after == pytest.approx(nw_before - 100 * 50.0)

    # Per-user weekly limit is 100
    with pytest.raises(appmod.TradeError, match="100"):
        appmod.buy_lottery_tickets(db, alice, 1)

    # Bob and Carol buy 100 each -> all distinct!
    codes_b = appmod.buy_lottery_tickets(db, bob, 100)
    codes_c = appmod.buy_lottery_tickets(db, carol, 100)
    assert len(set(codes_a) | set(codes_b) | set(codes_c)) == 300

    # Dave buys remaining 36 -> sold out at 336!
    with pytest.raises(appmod.TradeError, match="Only 36"):
        appmod.buy_lottery_tickets(db, dave, 37)
    codes_d = appmod.buy_lottery_tickets(db, dave, 36)
    assert len(set(codes_a) | set(codes_b) | set(codes_c) | set(codes_d)) == 336
    with pytest.raises(appmod.TradeError, match="sold out"):
        appmod.buy_lottery_tickets(db, dave, 1)
    db.close()


def test_loan_ratio_is_5x_and_cannot_spend_borrowed_money_on_lottery(env):
    assert appmod.LOAN_CREDIT_RATIO == 5.0
    assert credit.DEFAULTS["limit_ratio"] == 5.0
    lender = make_user("lender", 1000.0)
    borrower = make_user("borrower", 50.0)
    db = appmod.connect()
    lid = appmod.offer_loan(db, lender, "borrower", 200.0, 0.0, 7)
    appmod.accept_loan(db, lid, borrower)
    # Borrower now has Ⓜ250 cash, owes Ⓜ200 -> only Ⓜ50 own cash -> cannot buy Ⓜ100 ticket.
    with pytest.raises(appmod.TradeError, match="borrowed money"):
        appmod.buy_lottery_tickets(db, borrower, 1)
    db.close()


def test_uncollected_late_fees_feed_the_pot_but_leftover_pots_go_to_winners(env):
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    db = appmod.connect()
    pot0 = appmod.ensure_open_lottery_draw(db)["pot"]

    # Market with no creator closing in 10 minutes -> the late trading fee has nobody to go to: lottery pot
    soon = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    mid = appmod.create_market(db, "Quick?", "Resolves YES if quick test passes.", "Other",
                               soon, ["Yes", "No"], appmod.market_b(2), None)
    yes_id, no_id = [o["id"] for o in appmod.get_outcomes(db, mid)]
    appmod.execute_trade(db, alice, mid, yes_id, "buy", 100.0)
    appmod.execute_trade(db, bob, mid, no_id, "buy", 100.0)
    pot1 = appmod.ensure_open_lottery_draw(db)["pot"]
    assert pot1 > pot0

    # The market's leftover pot still goes to its winners, not the lottery
    leftover, _ = appmod.leftover_and_weights(db, mid, yes_id)
    assert leftover > 0
    appmod.resolve_market(db, mid, yes_id)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(pot1)
    assert db.execute("SELECT leftover_paid FROM markets WHERE id = ?", (mid,)).fetchone()[0] > 0
    db.close()

def test_draw_rollover_and_jackpot_banner_and_last_week_ui(env):
    alice = make_user("alice", 5000.0)
    bob = make_user("bob", 5000.0)
    db = appmod.connect()
    assert appmod.ensure_open_lottery_draw(db)["pot"] == 0.0   # no money from nowhere
    codes_a = appmod.buy_lottery_tickets(db, alice, 5)
    draw1 = appmod.ensure_open_lottery_draw(db)
    assert draw1["pot"] == pytest.approx(500.0)

    # A winning code nobody holds: every prize rolls over in full, no banner
    miss = next(c for c in appmod.LOTTERY_ALL_CODES if c not in codes_a
                and all(appmod.score_lottery_ticket(a, c)[0] == "none" for a in codes_a))
    res1 = appmod.settle_due_lottery(db, force_draw_id=draw1["id"], winning_code=miss)
    assert res1["winners"] == [] and res1["other_paid"] == 0 and res1["next_pot"] == pytest.approx(500.0)
    assert appmod.get_setting(db, "lottery_banner") == ""
    draw2 = appmod.ensure_open_lottery_draw(db)
    assert draw2["pot"] == pytest.approx(500.0)

    # Now Bob buys tickets and hits the exact Jackpot: 60% of the 800 pot (less any share paid to smaller wins)
    codes_b = appmod.buy_lottery_tickets(db, bob, 3)
    hit = codes_b[0]
    bob_before = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    res2 = appmod.settle_due_lottery(db, force_draw_id=draw2["id"], winning_code=hit)
    assert res2["winners"] == ["bob"]
    assert res2["jackpot_paid"] == pytest.approx(0.60 * 800)
    bob_after = db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()[0]
    assert bob_after >= bob_before + 480.0
    assert "bob" in appmod.get_setting(db, "lottery_banner")
    # whatever wasn't paid out rolls over; nothing is added
    draw3 = appmod.ensure_open_lottery_draw(db)
    assert draw3["pot"] == pytest.approx(800 - res2["jackpot_paid"] - res2["other_paid"])
    # Activity log has lottery entries for Bob
    act = db.execute("SELECT COUNT(*) FROM activity WHERE user_id = ? AND kind = 'lottery'", (bob,)).fetchone()[0]
    assert act >= 2
    db.close()

    # Check UI: sitewide banner shows on home, and /lottery shows last week's winning number & Bob's results
    login(env, "bob")
    home = env.get("/")
    assert b"weekly lottery jackpot" in home.data
    page = env.get("/lottery")
    assert page.status_code == 200
    assert b"Last week" in page.data
    assert b"JACKPOT" in page.data


def test_admin_pot_adjust_and_cancel_ticket(env):
    admin = make_user("admin", 1000.0, is_admin=1)
    alice = make_user("alice", 1000.0)
    db = appmod.connect()
    codes = appmod.buy_lottery_tickets(db, alice, 1)
    tid = db.execute("SELECT id FROM lottery_tickets WHERE user_id = ?", (alice,)).fetchone()[0]
    db.close()

    login(env, "admin")
    tok = csrf(env.get("/lottery"))

    # Boost the pot by 500 (100 from the ticket -> 600)
    r = env.post("/admin/lottery/adjust", data={"csrf_token": tok, "amount": "500", "reason": "boost"},
                 follow_redirects=True)
    assert r.status_code == 200
    db = appmod.connect()
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(600.0)
    db.close()

    # Cancel Alice's open ticket -> refunds Ⓜ100 and subtracts Ⓜ100 from pot (600 -> 500)
    tok = csrf(env.get("/lottery"))
    r2 = env.post(f"/admin/lottery/tickets/{tid}/cancel", data={"csrf_token": tok}, follow_redirects=True)
    assert r2.status_code == 200
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(1000.0)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(500.0)
    assert db.execute("SELECT status FROM lottery_tickets WHERE id = ?", (tid,)).fetchone()[0] == "cancelled"
    db.close()


def test_sell_ticket_for_50_and_admin_early_draw_and_prize_order(env):
    admin = make_user("admin", 5000.0, is_admin=1)
    alice = make_user("alice", 1000.0)
    bob = make_user("bob", 1000.0)
    db = appmod.connect()

    # Alice buys 1 ticket (Ⓜ100), net worth drops by Ⓜ50; selling it back for Ⓜ50 keeps net worth flat and leaves Ⓜ50 in pot.
    codes = appmod.buy_lottery_tickets(db, alice, 1)
    tid = db.execute("SELECT id FROM lottery_tickets WHERE user_id = ?", (alice,)).fetchone()[0]
    nw_holding = appmod.net_worths(db)[alice]
    db.close()

    login(env, "alice")
    tok = csrf(env.get("/lottery"))
    r = env.post(f"/lottery/tickets/{tid}/sell", data={"csrf_token": tok}, follow_redirects=True)
    assert r.status_code == 200
    assert b"50.00" in r.data

    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(950.0)
    assert appmod.net_worths(db)[alice] == pytest.approx(nw_holding)
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(50.0)

    # Each tier gets its share of the pot, split among its tickets, and never more than the pot in total.
    draw = appmod.ensure_open_lottery_draw(db)
    db.execute("UPDATE lottery_draws SET pot = 5000.0 WHERE id = ?", (draw["id"],))
    # Jackpot ('472'), all 3 wrong order ('742', '247'), 2-match / 1 exact ('471')
    now = appmod.now_str()
    for code, who in (("472", bob), ("742", alice), ("247", alice), ("471", alice)):
        db.execute("INSERT INTO lottery_tickets (draw_id, user_id, code, price, status, created_at) "
                   "VALUES (?, ?, ?, 100, 'open', ?)", (draw["id"], who, code, now))
    db.commit()
    res = appmod.settle_due_lottery(db, force_draw_id=draw["id"], winning_code="472")
    assert res["jackpot_paid"] == pytest.approx(3000.0)                 # 60%
    assert res["other_paid"] == pytest.approx(1250.0 + 750.0)            # 25% split by two, 15% to one
    payouts = dict(db.execute("SELECT code, payout FROM lottery_tickets WHERE draw_id = ?", (draw["id"],)).fetchall())
    assert payouts["742"] == payouts["247"] == pytest.approx(625.0) and payouts["471"] == pytest.approx(750.0)
    assert res["next_pot"] == pytest.approx(0.0)
    db.close()

    # Admin early draw via POST /admin/lottery/draw
    login(env, "admin")
    tok = csrf(env.get("/lottery"))
    r2 = env.post("/admin/lottery/draw", data={"csrf_token": tok}, follow_redirects=True)
    assert r2.status_code == 200
    assert b"Draw complete!" in r2.data


def test_bulk_sell_selected_and_sell_all_lottery_tickets(env):
    alice = make_user("alice", 2000.0)
    db = appmod.connect()
    appmod.buy_lottery_tickets(db, alice, 5)
    tids = [r["id"] for r in db.execute("SELECT id FROM lottery_tickets WHERE user_id = ? ORDER BY id", (alice,)).fetchall()]
    db.close()

    login(env, "alice")
    tok = csrf(env.get("/lottery"))
    # Bulk sell 2 selected tickets -> +Ⓜ100, 3 remain open
    r1 = env.post("/lottery/tickets/sell-bulk", data={"csrf_token": tok, "ticket_ids": [tids[0], tids[1]]},
                  follow_redirects=True)
    assert r1.status_code == 200
    assert b"Sold 2 lottery tickets" in r1.data
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(1600.0)
    assert db.execute("SELECT COUNT(*) FROM lottery_tickets WHERE user_id = ? AND status = 'open'", (alice,)).fetchone()[0] == 3
    db.close()

    # Sell all remaining 3 tickets -> +Ⓜ150, 0 remain open
    tok = csrf(env.get("/lottery"))
    r2 = env.post("/lottery/tickets/sell-bulk", data={"csrf_token": tok, "mode": "all"}, follow_redirects=True)
    assert r2.status_code == 200
    assert b"Sold 3 lottery tickets" in r2.data
    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0] == pytest.approx(1750.0)
    assert db.execute("SELECT COUNT(*) FROM lottery_tickets WHERE user_id = ? AND status = 'open'", (alice,)).fetchone()[0] == 0
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(250.0)  # 500 in, 250 sold back
    db.close()


def test_weekly_lottery_jackpot_prediction_market_auto_creates_and_resolves(env):
    alice = make_user("alice", 5000.0)
    bob = make_user("bob", 5000.0)
    db = appmod.connect()
    draw1 = appmod.ensure_open_lottery_draw(db)
    mid1 = draw1["market_id"]
    assert mid1 is not None
    outs1 = appmod.get_outcomes(db, mid1)
    yes1, no1 = outs1[0]["id"], outs1[1]["id"]
    p0 = appmod.lmsr.prices([o["shares"] for o in outs1], appmod.market_b(2))
    assert p0[0] == pytest.approx(0.20, abs=1e-3)

    # Alice bets YES on the jackpot market, Bob buys 10 tickets
    appmod.execute_trade(db, alice, mid1, yes1, "buy", 100.0)
    codes_b = appmod.buy_lottery_tickets(db, bob, 10)
    db.close()

    # Neither the market page nor the lottery page shows players how many tickets are sold (that's the answer)
    page = env.get(f"/market/{mid1}")
    assert page.status_code == 200
    assert b"/ 336" not in page.data and b"Weekly Lottery" in page.data
    login(env, "bob")  # a regular player (alice signed up first, so she's the owner)
    lottery_page = env.get("/lottery").get_data(as_text=True)
    assert "tickets left" not in lottery_page and "Tickets sold" not in lottery_page
    admin = appmod.app.test_client()
    login(admin, "alice")
    assert "326</b> of 336 tickets left" in admin.get("/lottery").get_data(as_text=True)

    # Draw hits Bob's ticket -> market 1 auto-resolves YES, and draw 2 gets a brand-new open market!
    db = appmod.connect()
    alice_before = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    appmod.settle_due_lottery(db, force_draw_id=draw1["id"], winning_code=codes_b[0])
    m1 = db.execute("SELECT status, resolved_outcome_id FROM markets WHERE id = ?", (mid1,)).fetchone()
    assert m1["status"] == "resolved"
    assert m1["resolved_outcome_id"] == yes1
    alice_after = db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()[0]
    assert alice_after > alice_before

    draw2 = appmod.ensure_open_lottery_draw(db)
    assert draw2["market_id"] is not None and draw2["market_id"] != mid1
    db.close()


def test_the_jackpot_market_charges_an_entry_fee_into_the_pot(env):
    alice = make_user("alice", 1000.0)
    db = appmod.connect()
    draw = appmod.ensure_open_lottery_draw(db)
    yes = appmod.get_outcomes(db, draw["market_id"])[0]["id"]
    msg = appmod.execute_trade(db, alice, draw["market_id"], yes, "buy", 50.0)
    assert "entry fee to the weekly lottery pot" in msg
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(10.0)
    appmod.execute_trade(db, alice, draw["market_id"], yes, "buy", 50.0)   # only the first bet pays it
    assert appmod.ensure_open_lottery_draw(db)["pot"] == pytest.approx(10.0)
    db.close()
