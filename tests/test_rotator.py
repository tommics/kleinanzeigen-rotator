import importlib, json, sys, threading, time
from datetime import datetime, timedelta
from pathlib import Path
import pytest, yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "kleinanzeigen_rotator"))


@pytest.fixture
def r(tmp_path, monkeypatch):
    monkeypatch.setenv("ROTATOR_DATA", str(tmp_path))
    monkeypatch.setenv("ROTATOR_BOT", str(HERE / "fake_bot.py"))
    monkeypatch.setenv("ROTATOR_CHROMIUM", str(HERE / "fake_chromium.py"))
    monkeypatch.setenv("ROTATOR_USER_WAIT", "20")
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    import rotator
    importlib.reload(rotator)
    (tmp_path / "options.json").write_text(json.dumps(dict(benutzername="a@b.c", passwort="x", uhrzeit="18:30",
        intervall_tage=14, senkung_prozent=10, mindestpreis_prozent=60, max_pro_lauf=4, max_anzeigen_30_tage=45)))
    rotator.write_configs()
    rotator.state.update(rotator.load_state(), live=True, login_needed=False)
    return rotator


def days(n):
    return (datetime.now() - timedelta(days=n)).isoformat(timespec="seconds")


def account(r, *ads, **kw):
    acc = {"next": 900, "ads": {str(i): {"title": t, "price": p, "created": days(d), "state": "active"} for i, t, p, d in ads}, **kw}
    (r.DATA / "account.json").write_text(json.dumps(acc))


def acc(r):
    return json.loads((r.DATA / "account.json").read_text())


def change(r, **kw):
    a = acc(r); a.update(kw); (r.DATA / "account.json").write_text(json.dumps(a))


def item(r, key="1"):
    return r.state["items"][key]


def age(r, n=15):
    for i in r.state["items"].values():
        i["published"] = days(n)


def test_due_ad_is_replaced_cheaper_and_others_stay(r):
    account(r, (1, "Lampe", 100, 20), (2, "Stuhl", 50, 3))
    r.run_all()
    assert {i: a["price"] for i, a in acc(r)["ads"].items()} == {"900": 90, "2": 50}
    assert item(r)["id"] == 900 and item(r)["price"] == 90 and item(r)["floor"] == 60
    assert r.state["old"] == {} and not list(r.OLD.iterdir())
    r.run_all()
    assert set(acc(r)["ads"]) == {"900", "2"}


def test_price_stops_at_floor_and_keeps_rotating(r):
    account(r, (1, "Lampe", 100, 20))
    prices = []
    for _ in range(8):
        r.run_all(); prices += [a["price"] for a in acc(r)["ads"].values()]; age(r)
    assert prices == [90, 81, 73, 66, 60, 60, 60, 60]


def test_testmode_changes_nothing_online(r):
    r.state["live"] = False
    account(r, (1, "Lampe", 100, 20)); before = acc(r)["ads"]
    r.run_all()
    assert acc(r)["ads"] == before and "Würde neu einstellen" in r.LOG.read_text()


def test_sold_and_reserved_are_not_reposted(r):
    account(r, (1, "Lampe", 100, 2), (2, "Stuhl", 50, 2)); r.run_all(); age(r)
    a = acc(r); del a["ads"]["1"]; a["ads"]["2"]["state"] = "reserved"; change(r, ads=a["ads"])
    r.run_all()
    assert set(acc(r)["ads"]) == {"2"} and item(r)["status"] == "ended" and item(r, "2")["status"] == "reserved"


def test_edits_made_in_the_app_win(r):
    account(r, (1, "Lampe", 100, 2)); r.run_all(); age(r)
    a = acc(r)["ads"]; a["1"].update(title="Lampe rot", price=80); change(r, ads=a)
    r.run_all()
    assert acc(r)["ads"]["900"]["price"] == 72 and item(r)["title"] == "Lampe rot"


def test_manual_price_below_floor_is_not_raised(r):
    account(r, (1, "Lampe", 100, 2)); r.run_all(); age(r)
    a = acc(r)["ads"]; a["1"]["price"] = 40; change(r, ads=a); r.run_all()
    assert acc(r)["ads"]["900"]["price"] == 40


def test_failed_publish_keeps_old_ad_and_pauses_after_three(r):
    account(r, (1, "Lampe", 100, 20), fault="publish")
    for n in (1, 2, 3):
        r.run_all(); assert set(acc(r)["ads"]) == {"1"} and item(r)["fails"] == n
    assert item(r)["enabled"] is False
    assert r.find_ad(1)[0]


def test_failed_download_keeps_local_file_and_does_not_publish(r):
    account(r, (1, "Lampe", 100, 2)); r.run_all(); age(r); change(r, fault="download"); r.run_all()
    assert set(acc(r)["ads"]) == {"1"} and r.find_ad(1)[0] and item(r)["fails"] == 1


@pytest.mark.parametrize("fault", ["uncertain", "uncertain_review"])
def test_uncertain_publish_is_adopted_not_duplicated(r, fault):
    account(r, (1, "Lampe", 100, 20), fault=fault); r.run_all()
    change(r, fault=None)
    if fault == "uncertain_review":
        r.run_all(); assert set(acc(r)["ads"]) == {"1", "900"}  # abwarten
        a = acc(r)["ads"]; a["900"]["state"] = "active"; change(r, ads=a)
    r.run_all(); r.run_all()
    assert set(acc(r)["ads"]) == {"900"} and len(r.state["items"]) == 1 and item(r)["id"] == 900


def test_old_ad_is_removed_once_review_is_done(r):
    account(r, (1, "Lampe", 100, 20), fault="review"); r.run_all()
    assert set(acc(r)["ads"]) == {"1", "900"}; age(r)
    r.run_all(); assert set(acc(r)["ads"]) == {"1", "900"} and len(r.state["items"]) == 1
    a = acc(r)["ads"]; a["900"]["state"] = "active"; change(r, ads=a, fault=None); r.state["items"]["1"]["published"] = days(1)
    r.run_all(); assert set(acc(r)["ads"]) == {"900"} and r.state["old"] == {}


def test_rejected_replacement_restores_old_and_pauses(r):
    account(r, (1, "Lampe", 100, 20), fault="review"); r.run_all()
    a = acc(r)["ads"]; del a["900"]; change(r, ads=a, fault=None); r.run_all()
    assert item(r)["id"] == 1 and not item(r)["enabled"] and r.find_ad(1)[0] and set(acc(r)["ads"]) == {"1"}


def test_limits(r):
    account(r, *[(i, f"Ding {i}", 100, 20) for i in range(1, 7)]); r.run_all()
    assert sum(int(i) >= 900 for i in acc(r)["ads"]) == 4
    age(r); o = json.loads((r.DATA / "options.json").read_text()); o["max_anzeigen_30_tage"] = 11
    (r.DATA / "options.json").write_text(json.dumps(o)); r.run_all()
    assert acc(r)["next"] == 905  # 6 importierte + 4 neue zählen, also ist nur noch 1 frei


def test_images_are_not_recompressed_but_changes_are_taken(r):
    account(r, (1, "Lampe", 100, 2)); r.run_all(); age(r); first = (r.ORIG / "1/1.jpg").read_bytes()
    a = acc(r)["ads"]; a["1"]["quality"] = 40; change(r, ads=a); r.run_all()
    path, ad = r.find_ad(900)
    assert r.images_of(path.parent / "x", {"images": [next(path.parent.glob("*.jpg")).name]})[0].read_bytes() == first
    age(r); a = acc(r)["ads"]; a["900"]["img"] = 180; change(r, ads=a); r.run_all()
    assert (r.ORIG / "1/1.jpg").read_bytes() != first


def test_ad_without_price(r):
    account(r, (1, "Geschenk", None, 20)); r.run_all(); assert set(acc(r)["ads"]) == {"900"}


def test_blocked_login_is_tried_once_until_user_logs_in(r):
    account(r, (1, "Lampe", 100, 20), fault="login")
    with pytest.raises(r.RotatorError, match="vorübergehend gesperrt"): r.run_all()
    for _ in range(2):
        with pytest.raises(r.RotatorError, match="Anmelden"): r.run_all()
    assert acc(r)["calls"] == [["list", []]]
    def finish():
        while not r.job["needs_user"]: time.sleep(.1)
        r.action("continue", {})
    for fault, needed in (("login", True), (None, False)):
        change(r, fault=fault); t = threading.Thread(target=finish); t.start(); r.login(); t.join()
        assert r.state["login_needed"] is needed
    r.run_all(); assert set(acc(r)["ads"]) == {"900"}


def test_fresh_install_waits_for_login(r):
    assert r.load_state()["login_needed"] is True


def test_unreadable_list_never_counts_as_sold(r):
    with pytest.raises(r.RotatorError): r.parse_list("[INFO] irgendwas")


def test_captcha_waits_for_user_and_can_be_cancelled(r):
    account(r, (1, "Lampe", 100, 2), captcha=True)
    def when_asked(what):
        for _ in range(100):
            if r.job["needs_user"]: break
            time.sleep(.1)
        r.action(what, {})
    t = threading.Thread(target=when_asked, args=("continue",)); t.start(); r.sync(); t.join()
    assert item(r)["title"] == "Lampe"
    t = threading.Thread(target=when_asked, args=("cancel",)); t.start()
    with pytest.raises(r.RotatorError): r.sync()
    t.join()


def test_config_matches_real_bot_schema(r):
    schema = HERE / "config.schema.json"
    import jsonschema
    jsonschema.validate(yaml.safe_load((r.DATA / "config.yaml").read_text()), json.loads(schema.read_text()))


def test_price_stats(r):
    row = '<article data-adid="{0}"><h2><a>{1}</a></h2><p class="old-price">999 €</p><p>{2}</p></article>'
    offers = [("Lampe", f"{p} € VB") for p in (80, 90, 100, 110, 1200)] + [("Suche Lampe", "10 €"), ("Lampe defekt", "5 €"), ("Lampe", "120 €"), ("Lampe", "VB")]
    s = r.price_stats("".join(row.format(i, t, p) for i, (t, p) in enumerate(offers)))
    assert s["count"] == 5 and s["median"] == 100 and s["low"] == 90
    assert r.price_stats("<html>blocked</html>") is None


def test_invalid_input(r):
    account(r, (1, "Lampe", 100, 2)); r.sync()
    for bad in (0, -1, 1.5, None, "5", True):
        with pytest.raises(ValueError): r.action("item", {"key": "1", "floor": bad})


def test_slow_browser_is_awaited(r, monkeypatch):
    monkeypatch.setenv("FAKE_DELAY", "5")
    account(r, (1, "Lampe", 100, 2)); r.sync()
    assert item(r)["title"] == "Lampe" and not r.browser_ready()


def test_browser_crash_is_reported(r, monkeypatch, capfd):
    monkeypatch.setenv("FAKE_CRASH", "1")
    account(r)
    with pytest.raises(r.RotatorError, match="Exitcode 7"): r.sync()
    assert "kaputt" in capfd.readouterr().out and "calls" not in acc(r)


@pytest.mark.skipif(not Path("/opt/pw-browsers/chromium").exists(), reason="kein Chromium")
def test_real_chromium_keeps_login_and_ignores_stale_lock(r, tmp_path):
    wrapper = tmp_path / "chromium"
    wrapper.write_text('#!/bin/sh\nexec /opt/pw-browsers/chromium --no-sandbox --headless=new --password-store=basic "$@"\n'); wrapper.chmod(0o755)
    r.CHROMIUM = str(wrapper)
    proc = r.start_browser()
    r.browser_command("Storage.setCookies", {"cookies": [dict(name="login", value="ja", domain="example.com", path="/", expires=time.time() + 9999)]})
    r.stop_browser(proc)
    assert proc.returncode == 0 and not r.browser_ready()  # sauber beendet, nicht abgeschossen
    lock = tmp_path / "browser-profile/SingletonLock"
    lock.unlink(missing_ok=True); lock.symlink_to("anderer-container-123")
    proc = r.start_browser()
    cookies = r.browser_command("Storage.getCookies")["result"]["cookies"]
    r.stop_browser(proc)
    assert [c["value"] for c in cookies if c["name"] == "login"] == ["ja"]


def test_files_of_sold_items_are_removed_after_30_days(r):
    account(r, (1, "Lampe", 100, 2), (2, "Stuhl", 50, 2)); r.sync()
    a = acc(r)["ads"]; del a["1"]; change(r, ads=a); r.sync()
    assert item(r)["status"] == "ended" and (r.ORIG / "1").exists()
    item(r)["ended"] = days(31); r.sync()
    assert set(r.state["items"]) == {"2"} and not (r.ORIG / "1").exists() and not r.find_ad(1)[0] and (r.ORIG / "2").exists()
