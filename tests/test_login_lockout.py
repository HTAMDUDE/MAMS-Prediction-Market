"""Wrong passwords lock out the browser they come from, so nobody can lock other people out of their accounts."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_market import _fresh_db, csrf, signup, appmod  # noqa: E402
from test_security import client_at  # noqa: E402

SCHOOL = "34.120.1.1"


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    monkeypatch.setattr(appmod, "OWNER_EMAIL", "")
    old = appmod.DB_PATH
    db = _fresh_db()
    signup(appmod.app.test_client(), "victim")  # password secret1
    signup(appmod.app.test_client(), "bystander")
    yield db
    db.close()
    appmod.DB_PATH = old
    appmod.clear_rate_limits()


def attempt(c, name, password):
    page = c.post("/login", data={"csrf_token": csrf(c.get("/login")), "username": name, "password": password},
                  follow_redirects=True).get_data(as_text=True)
    with c.session_transaction() as s:
        logged_in = s.get("uid") is not None
    return logged_in, page


def own_browser(ip=SCHOOL):
    """A browser the victim has logged in with before (so its device cookie is known), now logged out."""
    c = client_at(ip)
    assert attempt(c, "victim", "secret1")[0]
    with c.session_transaction() as s:
        s.pop("uid")
    return c


def test_one_person_cannot_lock_the_owner_out(setup):
    mine = own_browser()
    for _ in range(40):  # cookie-less guesses from the same school network and from many others
        attempt(client_at(SCHOOL), "victim", "wrong")
    for i in range(40):
        attempt(client_at(f"10.0.0.{i}"), "victim", "wrong")
    assert attempt(mine, "victim", "secret1")[0]       # the owner's own browser still gets in
    assert attempt(client_at(SCHOOL), "bystander", "secret1")[0]  # other people aren't affected at all


def test_new_browsers_are_still_limited(setup):
    mine = own_browser("98.1.1.9")
    for _ in range(10):
        attempt(client_at(SCHOOL), "victim", "wrong")
    ok, page = attempt(client_at(SCHOOL), "victim", "secret1")
    assert not ok and "from this network" in page    # the guesser can't keep going by dropping cookies
    assert attempt(client_at("98.1.1.1"), "victim", "secret1")[0]  # the owner elsewhere is fine

    for i in range(30):  # a guessing attack spread over many addresses
        attempt(client_at(f"10.0.1.{i}"), "victim", "wrong")
    ok, page = attempt(client_at("98.1.1.2"), "victim", "secret1")
    assert not ok and "Wait 15 minutes" in page        # new browsers anywhere have to wait...
    assert attempt(mine, "victim", "secret1")[0]        # ...but the owner's own browser doesn't


def test_the_owner_mistyping_locks_only_their_own_browser(setup):
    mine = own_browser()
    for _ in range(10):
        attempt(mine, "victim", "typo")
    ok, page = attempt(mine, "victim", "secret1")
    assert not ok and "from this browser" in page
    assert attempt(client_at(SCHOOL), "victim", "secret1")[0]  # their typos didn't lock anyone else out


def test_a_flood_from_one_network_does_not_stop_known_browsers(setup, monkeypatch):
    monkeypatch.setattr(appmod, "LOGIN_IP_LIMIT", (5, 60))
    mine = own_browser()
    for _ in range(10):
        attempt(client_at(SCHOOL), "nobody", "x")
    ok, page = attempt(client_at(SCHOOL), "bystander", "secret1")
    assert not ok and "attempts from this network" in page
    assert attempt(mine, "victim", "secret1")[0]


def test_a_correct_password_or_reset_clears_the_counters(setup):
    for _ in range(9):
        attempt(client_at(SCHOOL), "victim", "wrong")
    assert attempt(client_at(SCHOOL), "victim", "secret1")[0]
    assert not any(k[0] in appmod.LOGIN_FAIL_KINDS for k in appmod.ratelimit.keys(appmod.rate_db_path()))
    for i in range(30):
        attempt(client_at(f"10.0.2.{i}"), "victim", "wrong")
    db = appmod.connect()
    appmod.set_temporary_password(db, db.execute("SELECT id FROM users WHERE username = 'victim'").fetchone()[0])
    db.close()
    assert not any(k[0] in appmod.LOGIN_FAIL_KINDS for k in appmod.ratelimit.keys(appmod.rate_db_path()))
