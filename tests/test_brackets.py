import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_brackets.db")

import app as appmod  # noqa: E402
import brackets  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "brackets.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def make_user(name, balance=1000.0, is_admin=0):
    db = appmod.connect()
    cur = db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, ?, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), balance, is_admin, appmod.now_str(), f"{name}@example.com"))
    db.commit()
    db.close()
    return cur.lastrowid


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def balance(db, uid):
    return db.execute("SELECT balance FROM users WHERE id = ?", (uid,)).fetchone()["balance"]


def new_bracket(db, admin, teams=("A", "B", "C", "D"), fee=0.0, reward=10.0, prizes=(300.0, 150.0, 75.0)):
    bid = appmod.create_bracket(db, admin, "Playoffs", "", list(teams), datetime.now() + timedelta(days=1),
                                fee, reward, prizes)
    db.commit()
    return bid


def lock(db, bid):
    db.execute("UPDATE brackets SET locks_at = ? WHERE id = ?",
               ((datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"), bid))
    db.commit()


# ---------------------------------------------------------------- pure logic

def test_seeding_byes_and_game_counts():
    assert brackets.seed_order(8) == [1, 8, 4, 5, 2, 7, 3, 6]
    for n in range(2, 65):
        games = brackets.build_games(n)
        assert len(brackets.playable(games)) == n - 1  # one game eliminates one team
        assert games[-1]["feed"] is not None or n == 2
    six = brackets.build_games(6)
    byes = sorted(g["bye"] for g in six if g["bye"] is not None)
    assert byes == [0, 1]  # seeds 1 and 2 skip the first round
    # with byes, seed 1's second-round game is already half known
    assert brackets.participants(six, 4, {})[0] == 0


def test_clean_picks_drops_impossible_and_dependent_picks():
    games = brackets.build_games(4)  # games 0: 1v4, 1: 2v3, 2: final
    assert brackets.clean_picks(games, {0: 0, 1: 1, 2: 1}) == {0: 0, 1: 1, 2: 1}
    assert brackets.clean_picks(games, {0: 1, 1: 1, 2: 1}) == {1: 1, 2: 1}  # seed 2 isn't in game 0
    assert brackets.clean_picks(games, {0: 0, 1: 2, 2: 1}) == {0: 0, 1: 2}  # final pick relied on seed 2 winning
    correct, points = brackets.score(games, {0: 0, 1: 1, 2: 0}, {0: 0, 1: 2, 2: 0})
    assert (correct, points) == (2, 1 + 2)


# ---------------------------------------------------------------- money and flow

def test_full_bracket_pays_per_pick_and_top_three(env):
    admin = make_user("boss", is_admin=1)
    alice, bob, carol, dan = (make_user(n) for n in ("alice", "bob", "carol", "dan"))
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=5.0)
    pot0 = db.execute("SELECT pot FROM lottery_draws WHERE status = 'open'").fetchone()
    pot0 = pot0["pot"] if pot0 else 0.0
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})   # all right
    appmod.save_bracket_picks(db, bob, bid, {0: 0, 1: 2, 2: 0})     # misses game 1
    appmod.save_bracket_picks(db, carol, bid, {0: 3, 1: 1, 2: 1})   # misses game 0 and the final
    appmod.save_bracket_picks(db, dan, bid, {0: 3})                 # partial bracket
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})   # editing again isn't charged twice
    assert balance(db, alice) == 995.0
    assert db.execute("SELECT pot FROM lottery_draws WHERE status = 'open'").fetchone()["pot"] == pot0 + 20.0
    lock(db, bid)
    with pytest.raises(appmod.TradeError, match="locked"):
        appmod.save_bracket_picks(db, alice, bid, {0: 3})

    assert appmod.set_bracket_result(db, bid, 0, 0) == (2, False)  # alice and bob
    assert appmod.set_bracket_result(db, bid, 1, 1) == (2, False)  # alice and carol
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 2)  # seed 3 isn't in the final
    assert appmod.set_bracket_result(db, bid, 2, 0) == (2, True)   # alice and bob

    assert balance(db, alice) == 995.0 + 30.0 + 300.0
    assert balance(db, bob) == 995.0 + 20.0 + 150.0
    assert balance(db, carol) == 995.0 + 10.0 + 75.0
    assert balance(db, dan) == 995.0
    br = db.execute("SELECT * FROM brackets WHERE id = ?", (bid,)).fetchone()
    assert br["status"] == "finished"
    places = {r["user_id"]: (r["place"], r["correct"]) for r in db.execute("SELECT * FROM bracket_entries")}
    assert places[alice] == (1, 3) and places[bob] == (2, 2) and places[carol] == (3, 1) and places[dan] == (None, 0)
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 1)
    kinds = {r[0] for r in db.execute("SELECT kind FROM activity WHERE user_id = ?", (alice,))}
    assert "bracket" in kinds
    db.close()


def test_ranking_most_correct_then_earlier_entry(env):
    admin = make_user("boss", is_admin=1)
    early, late, pointy = make_user("early"), make_user("late"), make_user("pointy")
    db = appmod.connect()
    bid = new_bracket(db, admin, reward=0.0, prizes=(100.0, 50.0, 0.0))
    appmod.save_bracket_picks(db, early, bid, {0: 0, 1: 2, 2: 3})   # final pick impossible, dropped; 1 correct
    appmod.save_bracket_picks(db, late, bid, {0: 0, 1: 2, 2: 3})    # same, entered later
    appmod.save_bracket_picks(db, pointy, bid, {0: 3, 1: 1, 2: 1})  # game 1 and the final right
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 1)
    appmod.set_bracket_result(db, bid, 2, 1)
    order = [r["username"] for r in appmod.bracket_standings(db, bid)]
    assert order == ["pointy", "early", "late"]
    assert balance(db, pointy) == 1100.0 and balance(db, early) == 1050.0 and balance(db, late) == 1000.0
    db.close()


def test_undo_takes_back_rewards_and_cancel_refunds_fees(env):
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=20.0, reward=10.0)
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 1)
    assert balance(db, alice) == 1000.0
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 0, 3)  # already has a result
    appmod.undo_bracket_result(db, bid, 1)
    assert balance(db, alice) == 990.0
    assert db.execute("SELECT correct, earned FROM bracket_entries").fetchone()[:] == (1, 10.0)
    appmod.set_bracket_result(db, bid, 1, 2)   # the corrected result: alice had it wrong
    assert balance(db, alice) == 990.0
    appmod.cancel_bracket(db, bid)
    assert balance(db, alice) == 1010.0  # fee back, the reward she earned is kept
    with pytest.raises(appmod.TradeError):
        appmod.set_bracket_result(db, bid, 2, 0)
    db.close()


def test_undo_only_the_latest_result_in_a_path(env):
    admin = make_user("boss", is_admin=1)
    db = appmod.connect()
    bid = new_bracket(db, admin, teams="ABCDEFGH")  # games 0-3, then 4 (0 v 1), 5 (2 v 3), final 6
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    appmod.set_bracket_result(db, bid, 1, 3)
    appmod.set_bracket_result(db, bid, 4, 0)
    with pytest.raises(appmod.TradeError, match="later game"):
        appmod.undo_bracket_result(db, bid, 0)
    appmod.undo_bracket_result(db, bid, 4)
    appmod.undo_bracket_result(db, bid, 0)
    assert appmod.bracket_results(db.execute("SELECT * FROM brackets").fetchone()) == {1: 3}
    db.close()


def test_entry_needs_the_fee_and_no_trade_ban(env):
    admin = make_user("boss", is_admin=1)
    poor, banned = make_user("poor", balance=3.0), make_user("banned")
    db = appmod.connect()
    bid = new_bracket(db, admin, fee=5.0)
    with pytest.raises(appmod.TradeError, match="entry fee"):
        appmod.save_bracket_picks(db, poor, bid, {0: 0})
    db.execute("INSERT INTO trade_bans (user_id, created_at) VALUES (?, ?)", (banned, appmod.now_str()))
    db.commit()
    with pytest.raises(appmod.TradeError, match="turned off"):
        appmod.save_bracket_picks(db, banned, bid, {0: 0})
    with pytest.raises(appmod.TradeError, match="at least one"):
        appmod.save_bracket_picks(db, admin, bid, {0: 2})  # impossible pick is dropped, leaving nothing
    db.close()


def test_create_validation(env):
    admin = make_user("boss", is_admin=1)
    db = appmod.connect()
    soon = datetime.now() + timedelta(days=1)
    for teams, when, prizes, msg in [
        (["A"], soon, (0, 0, 0), "between 2 and 64"),
        (["A", "a"], soon, (0, 0, 0), "only be listed once"),
        (["A", "B"], datetime.now() - timedelta(hours=1), (0, 0, 0), "future"),
        (["A", "B"], soon, (10, 20, 5), "1st ≥ 2nd"),
    ]:
        with pytest.raises(appmod.TradeError, match=msg):
            appmod.create_bracket(db, admin, "Title", "", teams, when, 0, 0, prizes)
    db.close()


# ---------------------------------------------------------------- pages and permissions

def test_pages_permissions_and_hidden_picks(env):
    admin = make_user("boss", is_admin=1)
    make_user("alice")
    make_user("bob")
    login(env, "boss")
    page = env.get("/brackets")
    assert page.status_code == 200 and 'id="new"' in page.get_data(as_text=True)
    r = env.post("/brackets", data={
        "csrf_token": csrf(page), "title": "Fantasy Playoffs", "description": "Week 15-17",
        "teams": "Kaushik\nLucca\nPranav\nAva\nBen\nCal", "locks_at": (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
        "entry_fee": "0", "pick_reward": "10", "prize1": "300", "prize2": "150", "prize3": "75"}, follow_redirects=True)
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "Fantasy Playoffs" in body and "bye" in body
    db = appmod.connect()
    bid = db.execute("SELECT id FROM brackets").fetchone()["id"]
    db.close()
    assert "Brackets</a>" in env.get("/").get_data(as_text=True)  # in the nav while one is running

    env.get("/logout")
    login(env, "alice")
    page = env.get(f"/brackets/{bid}")
    assert page.status_code == 200 and "data-bracket-form" in page.get_data(as_text=True)
    assert env.post("/brackets", data={"csrf_token": csrf(page), "title": "x"}).status_code == 403
    assert env.post(f"/brackets/{bid}/result", data={"csrf_token": csrf(page), "game": "2", "team": "2"}).status_code == 403
    # 6 teams: games 0 and 2 are byes for seeds 1 and 2; game 1 is seed 4 v 5, game 3 seed 3 v 6
    r = env.post(f"/brackets/{bid}/picks", data={"csrf_token": csrf(page), "g1": "3", "g3": "2", "g4": "0", "g5": "1",
                                                 "g6": "0"}, follow_redirects=True)
    assert "5 of 5 games picked" in r.get_data(as_text=True)
    db = appmod.connect()
    alice_entry = db.execute("SELECT id FROM bracket_entries").fetchone()["id"]
    db.close()

    env.get("/logout")
    login(env, "bob")
    peek = env.get(f"/brackets/{bid}?entry={alice_entry}").get_data(as_text=True)
    assert "Showing <b>alice</b>" not in peek  # nobody sees picks before the lock
    db = appmod.connect()
    lock(db, bid)
    db.close()
    peek = env.get(f"/brackets/{bid}?entry={alice_entry}").get_data(as_text=True)
    assert "Showing <b>alice</b>" in peek and "data-bracket-form" not in peek

    env.get("/logout")
    login(env, "boss")
    admin_page = env.get(f"/brackets/{bid}")
    assert ">Won</button>" in admin_page.get_data(as_text=True)
    r = env.post(f"/brackets/{bid}/result", data={"csrf_token": csrf(admin_page), "game": "1", "team": "3"},
                 follow_redirects=True)
    assert "1 bracket picked it" in r.get_data(as_text=True)
    env.get("/logout")
    login(env, "alice")
    mine = env.get("/activity/mine").get_data(as_text=True)
    assert "kind-bracket" in mine and "picked Ava correctly" in mine  # (Ava is seed 4)
    assert env.get("/u/alice").status_code == 200
    env.get("/logout")
    assert env.get(f"/brackets/{bid}").status_code == 200 and env.get("/brackets").status_code == 200


def test_deleting_an_account_with_a_bracket(env):
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    db = appmod.connect()
    bid = new_bracket(db, admin)
    appmod.save_bracket_picks(db, alice, bid, {0: 0})
    appmod.delete_account(db, alice)
    appmod.delete_account(db, admin)
    assert db.execute("SELECT COUNT(*) FROM bracket_entries").fetchone()[0] == 0
    assert db.execute("SELECT created_by FROM brackets").fetchone()[0] is None
    db.close()


def test_markets_page_features_the_running_bracket(env):
    admin = make_user("boss", is_admin=1)
    alice = make_user("alice")
    assert "bracket-feature" not in env.get("/").get_data(as_text=True)
    db = appmod.connect()
    bid = new_bracket(db, admin)
    db.close()
    home = env.get("/").get_data(as_text=True)
    assert "bracket-feature" in home and "Playoffs" in home and "Fill out your bracket" in home
    login(env, "alice")
    db = appmod.connect()
    appmod.save_bracket_picks(db, alice, bid, {0: 0, 1: 1, 2: 0})
    lock(db, bid)
    appmod.set_bracket_result(db, bid, 0, 0)
    db.close()
    home = env.get("/").get_data(as_text=True)
    assert "You're in" in home and "1 right" in home and "leader: <b>alice</b>" in home
    db = appmod.connect()
    appmod.cancel_bracket(db, bid)
    db.close()
    assert "bracket-feature" not in env.get("/").get_data(as_text=True)
