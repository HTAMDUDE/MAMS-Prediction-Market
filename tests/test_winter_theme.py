import os
import re
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MAMS_DB"] = os.path.join(tempfile.mkdtemp(), "test_winter.db")

import app as appmod  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    old_db = appmod.DB_PATH
    appmod.DB_PATH = str(tmp_path / "winter.db")
    monkeypatch.setattr(appmod, "OWNER_USERNAME", "")
    monkeypatch.delenv("MAMS_WINTER_THEME", raising=False)
    appmod.init_db()
    appmod.app.config["TESTING"] = True
    appmod.clear_rate_limits()
    try:
        yield appmod.app.test_client()
    finally:
        appmod.DB_PATH = old_db


def csrf(resp):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', resp.get_data(as_text=True)).group(1)


def make_user(name, is_admin=0):
    db = appmod.connect()
    db.execute(
        "INSERT INTO users (username, password_hash, balance, is_admin, created_at, email, email_verified) "
        "VALUES (?, ?, 1000, ?, ?, ?, 1)",
        (name, appmod.generate_password_hash("secret1"), is_admin, appmod.now_str(), f"{name}@example.com"),
    )
    db.commit()
    db.close()


def login(client, username):
    r = client.get("/login")
    return client.post("/login", data={"username": username, "password": "secret1", "csrf_token": csrf(r)},
                       follow_redirects=True)


def test_winter_theme_default_and_admin_toggle(env):
    make_user("admin", is_admin=1)
    make_user("alice", is_admin=0)

    # Enabled by default for visitors
    r = env.get("/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "winter.css" in html
    assert "winter.js" in html
    assert "data-winter-toggle" in html

    # Non-admin cannot toggle site-wide setting
    login(env, "alice")
    r_al = env.get("/")
    r_forbid = env.post("/admin/winter-theme", data={"csrf_token": csrf(r_al)})
    assert r_forbid.status_code == 403

    # Admin turns winter theme off site-wide
    login(env, "admin")
    r_adm = env.get("/admin")
    assert "Turn winter theme off site-wide" in r_adm.get_data(as_text=True)
    r_off = env.post("/admin/winter-theme", data={"csrf_token": csrf(r_adm)}, follow_redirects=True)
    assert r_off.status_code == 200
    assert "Turn winter theme on site-wide" in r_off.get_data(as_text=True)

    r_home = env.get("/")
    home_html = r_home.get_data(as_text=True)
    assert "winter.css" not in home_html
    assert "winter.js" not in home_html
    assert "data-winter-toggle" not in home_html

    # Admin turns winter theme back on
    r_on = env.post("/admin/winter-theme", data={"csrf_token": csrf(r_off)}, follow_redirects=True)
    assert "winter.css" in r_on.get_data(as_text=True)


def test_winter_theme_env_override(env, monkeypatch):
    monkeypatch.setenv("MAMS_WINTER_THEME", "0")
    r = env.get("/")
    assert "winter.css" not in r.get_data(as_text=True)
