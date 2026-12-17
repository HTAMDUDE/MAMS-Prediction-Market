import os
import re
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_loan_requests.db")

import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "loan_requests.db")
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


def make_user(name, balance=1000.0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, 0, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, appmod.now_str(), f"{name}@example.com"),
    )
    db.commit()
    uid = cur.lastrowid
    db.close()
    return uid


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def test_borrower_request_and_lender_fund_lifecycle(env):
    alice = make_user("alice", balance=1000.0)
    bob = make_user("bob", balance=1000.0)

    # Alice posts a loan request via HTTP without locking anyone's cash
    login(env, "alice")
    r0 = env.get("/loans")
    assert r0.status_code == 200
    r1 = env.post("/loans/request", data={
        "csrf_token": csrf(r0), "amount": "400", "rate": "12", "days": "5", "note": "Need cash for physics market",
    }, follow_redirects=True)
    assert "Loan request posted" in r1.get_data(as_text=True)

    db = appmod.connect()
    req = db.execute("SELECT * FROM loan_requests WHERE borrower_id = ?", (alice,)).fetchone()
    assert req is not None and req["status"] == "open" and req["principal"] == 400.0
    # Neither balance changed yet
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"] == 1000.0
    assert db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()["balance"] == 1000.0

    # Alice cannot fund her own request
    with pytest.raises(appmod.TradeError, match="own loan request"):
        appmod.fund_loan_request(db, req["id"], alice)
    db.close()

    # Bob sees Alice's open request on /loans and funds it
    login(env, "bob")
    rb = env.get("/loans")
    bhtml = rb.get_data(as_text=True)
    assert "alice" in bhtml and "Need cash for physics market" in bhtml
    r2 = env.post(f"/loans/requests/{req['id']}/fund", data={"csrf_token": csrf(rb)}, follow_redirects=True)
    assert "Loan funded!" in r2.get_data(as_text=True)

    db = appmod.connect()
    req2 = db.execute("SELECT * FROM loan_requests WHERE id = ?", (req["id"],)).fetchone()
    assert req2["status"] == "funded" and req2["loan_id"] is not None
    loan = db.execute("SELECT * FROM loans WHERE id = ?", (req2["loan_id"],)).fetchone()
    assert loan["status"] == "active" and loan["lender_id"] == bob and loan["borrower_id"] == alice
    assert loan["owed"] == 448.0
    assert db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()["balance"] == 600.0
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"] == 1400.0

    # Standard repayment works identically on funded requests
    appmod.repay_loan(db, loan["id"], alice)
    assert db.execute("SELECT status FROM loans WHERE id = ?", (loan["id"],)).fetchone()["status"] == "repaid"
    assert db.execute("SELECT balance FROM users WHERE id = ?", (bob,)).fetchone()["balance"] == 1048.0
    assert db.execute("SELECT balance FROM users WHERE id = ?", (alice,)).fetchone()["balance"] == 952.0
    db.close()


def test_loan_request_cancel_and_guards(env):
    alice = make_user("alice", balance=1000.0)
    bob = make_user("bob", balance=100.0)

    db = appmod.connect()
    rid = appmod.request_loan(db, alice, 300.0, 10.0, 7, "short term")
    # Bob doesn't have enough cash to fund Ⓜ300
    with pytest.raises(appmod.TradeError, match="only have"):
        appmod.fund_loan_request(db, rid, bob)
    # Bob can't cancel Alice's request
    with pytest.raises(appmod.TradeError):
        appmod.cancel_loan_request(db, rid, bob)
    db.close()

    # Alice cancels her own request via HTTP
    login(env, "alice")
    r0 = env.get("/loans")
    r1 = env.post(f"/loans/requests/{rid}/cancel", data={"csrf_token": csrf(r0)}, follow_redirects=True)
    assert "Loan request cancelled" in r1.get_data(as_text=True)

    db = appmod.connect()
    assert db.execute("SELECT status FROM loan_requests WHERE id = ?", (rid,)).fetchone()["status"] == "cancelled"
    db.close()


def test_auto_lend_respects_thresholds_and_caps(env):
    lender = make_user("lender", balance=2000.0)
    borrower = make_user("borrower", balance=1000.0)
    c_lender = appmod.app.test_client()
    c_borrower = appmod.app.test_client()

    # Lender enables Auto-Lend: >= 15%, score >= 500, max 400/loan, max 500 total, max 10 days
    login(c_lender, "lender")
    r0 = c_lender.get("/loans")
    r_on = c_lender.post("/loans/auto", data={
        "csrf_token": csrf(r0), "min_rate": "15", "min_score": "500",
        "max_per_loan": "400", "max_total": "500", "max_days": "10",
    }, follow_redirects=True)
    assert "Auto-lend saved and enabled" in r_on.get_data(as_text=True)

    # Borrower posts 10% request (below 15% threshold) -> stays open
    login(c_borrower, "borrower")
    rb = c_borrower.get("/loans")
    r_low = c_borrower.post("/loans/request", data={
        "csrf_token": csrf(rb), "amount": "200", "rate": "10", "days": "5", "note": "low rate",
    }, follow_redirects=True)
    assert "Loan request posted" in r_low.get_data(as_text=True)

    # Borrower posts 18% request for Ⓜ300 -> instantly auto-funded by lender!
    rb2 = c_borrower.get("/loans")
    r_match = c_borrower.post("/loans/request", data={
        "csrf_token": csrf(rb2), "amount": "300", "rate": "18", "days": "7", "note": "matching rate",
    }, follow_redirects=True)
    assert "instantly auto-funded by lender" in r_match.get_data(as_text=True)

    # Borrower posts another 20% request for Ⓜ300 -> exceeds lender's max_total (500) -> stays open
    rb3 = c_borrower.get("/loans")
    r_cap = c_borrower.post("/loans/request", data={
        "csrf_token": csrf(rb3), "amount": "300", "rate": "20", "days": "7", "note": "over cap",
    }, follow_redirects=True)
    assert "Loan request posted" in r_cap.get_data(as_text=True)

    db = appmod.connect()
    assert db.execute("SELECT balance FROM users WHERE id = ?", (lender,)).fetchone()["balance"] == 1700.0
    assert db.execute("SELECT balance FROM users WHERE id = ?", (borrower,)).fetchone()["balance"] == 1300.0
    db.close()

    # Lender turns Auto-Lend off
    rl = c_lender.get("/loans")
    r_off = c_lender.post("/loans/auto", data={"csrf_token": csrf(rl), "disable": "1"}, follow_redirects=True)
    assert "Auto-lend turned off" in r_off.get_data(as_text=True)


def test_weekly_spotlight_and_exclusive_cosmetics(env):
    winner = make_user("winny", balance=1800.0)
    loser = make_user("lossy", balance=600.0)
    degen = make_user("deggy", balance=1000.0)

    db = appmod.connect()
    now = appmod.now_str()
    # Give deggy Ⓜ700 casino bets this week
    db.execute("INSERT INTO casino_games (user_id, game, bet, payout, status, result, state, created_at, finished_at) "
               "VALUES (?, 'slots', 700, 700, 'done', 'win', '{}', ?, ?)", (degen, now, now))
    db.commit()
    db.close()

    # Visiting /leaderboard computes Weekly Spotlight (without advertising cosmetics) and awards the 3 exclusive cosmetics
    lb = env.get("/leaderboard")
    assert lb.status_code == 200
    html = lb.get_data(as_text=True)
    assert "Weekly spotlight" in html and "winny" in html and "lossy" in html and "deggy" in html
    assert "Weekly MVP" not in html and "Biggest Loser" not in html and "High Roller" not in html
    # Hall of Fame must NOT appear before anyone reaches Ⓜ1,000,000
    assert "∞ Rank 0" not in html

    # Winner can equip Weekly MVP title and sees hover stat progress on /profile
    login(env, "winny")
    rp = env.get("/profile")
    assert 'data-progress="' in rp.get_data(as_text=True)
    r_eq1 = env.post("/account/customize", data={
        "csrf_token": csrf(rp), "profile_title": "weekly_winner", "profile_avatar": "", "profile_name_color": "",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_eq1.get_data(as_text=True)

    # Loser can equip Biggest Loser vector PFP
    login(env, "lossy")
    rp2 = env.get("/profile")
    r_eq2 = env.post("/account/customize", data={
        "csrf_token": csrf(rp2), "profile_title": "", "profile_avatar": "weekly_loser", "profile_name_color": "",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_eq2.get_data(as_text=True)

    # Degen can equip High Roller vector PFP
    login(env, "deggy")
    rp3 = env.get("/profile")
    r_eq3 = env.post("/account/customize", data={
        "csrf_token": csrf(rp3), "profile_title": "", "profile_avatar": "weekly_degen", "profile_name_color": "",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_eq3.get_data(as_text=True)


def test_millionaire_rank_zero_auto_trophy_and_cap(env):
    make_user("normal", balance=200000.0)
    # Before anyone hits Ⓜ1M, Hall of Fame and Rank 0 banner do not appear
    lb_pre = env.get("/leaderboard").get_data(as_text=True)
    assert "∞ Rank 0" not in lb_pre and "rank-zero-banner" not in lb_pre

    uid = make_user("tycoon", balance=1050000.0)
    # Visiting /leaderboard automatically mints 1 Rank 0 Trophy (vaults Ⓜ900k -> cash Ⓜ150k) and posts sitewide banner
    lb0 = env.get("/leaderboard").get_data(as_text=True)
    assert "∞ Rank 0" in lb0 and "🏆×1" in lb0 and "rank-zero-banner" in lb0
    # In the main table, tycoon (Ⓜ150k) ranks normally below normal (Ⓜ200k)
    tbl = lb0[lb0.index('<table class="table leaderboard">'):]
    assert tbl.index("normal") < tbl.index("tycoon")
    # Sitewide announcement banner appears on home page too
    assert "rank-zero-banner" in env.get("/").get_data(as_text=True)

    db = appmod.connect()
    u = db.execute("SELECT balance, trophies FROM users WHERE id = ?", (uid,)).fetchone()
    assert u["balance"] == 150000.0 and u["trophies"] == 1
    assert "nw_1m" in appmod.unlocked_achievements(db, uid)
    db.close()

    # Tycoon can equip the Millionaire PFP
    login(env, "tycoon")
    rp = env.get("/profile")
    r_pfp = env.post("/account/customize", data={
        "csrf_token": csrf(rp), "profile_title": "", "profile_avatar": "av_millionaire", "profile_name_color": "",
    }, follow_redirects=True)
    assert "Profile appearance updated!" in r_pfp.get_data(as_text=True)
