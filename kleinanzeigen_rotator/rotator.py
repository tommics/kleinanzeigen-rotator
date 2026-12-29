"""Kleinanzeigen Rotator: Zeitplan, Preislogik und Oberfläche rund um kleinanzeigen-bot.

Grundregeln:
- Maßgeblich ist immer die Anzeige online. Vor jedem Neu-Einstellen wird sie frisch heruntergeladen,
  Änderungen aus der iOS-App bleiben also erhalten.
- Erst wird die neue Anzeige veröffentlicht, dann die alte gelöscht. Schlägt etwas fehl, bleibt die alte online.
- Captchas und SMS-Codes löst nur der Mensch. Der Rotator meldet sich und wartet.
"""
import base64
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from PIL import Image, ImageChops

DATA = Path(os.environ.get("ROTATOR_DATA", "/mnt/data"))
BOT = os.environ.get("ROTATOR_BOT", "/opt/kleinanzeigen-bot-original")
CHROMIUM = os.environ.get("ROTATOR_CHROMIUM", "chromium")
PORT = int(os.environ.get("ROTATOR_PORT", "8099"))
ALLOWED = set(os.environ.get("ROTATOR_ALLOWED", "172.30.32.2").split(","))
USER_WAIT = int(os.environ.get("ROTATOR_USER_WAIT", "2700"))  # Sekunden Wartezeit auf Captcha/Login
BOT_TIMEOUT = 3600
DEBUG_PORT = int(os.environ.get("ROTATOR_DEBUG_PORT", "9222"))  # nur innerhalb des Containers erreichbar
BROWSER_WAIT = 120  # Sekunden, der erste Start auf einem Raspberry Pi dauert
MAX_FAILS = 3
KEEP_ENDED_DAYS = 30  # so lange bleiben verkaufte Artikel sichtbar, danach werden ihre Bilder gelöscht

ADS, OLD, ORIG = DATA / "ads", DATA / "old", DATA / "originals"
STATE, LOG = DATA / "state.json", DATA / "rotator.log"
PROMPT = re.compile(r"Press (a key|ENTER)|press Enter to continue", re.I)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

lock = threading.RLock()      # schützt state
job_lock = threading.Lock()   # immer nur ein Bot-Lauf
job = {"name": None, "needs_user": False, "fd": None, "proc": None, "cancel": False}


class RotatorError(Exception):
    pass


# ---------------------------------------------------------------- Zustand

def options():
    return json.loads((DATA / "options.json").read_text())


def load_state():
    default = {"live": False, "last_run": None, "items": {}, "old": {}, "published": [], "next_key": 1, "login_needed": True}
    return {**default, **(json.loads(STATE.read_text()) if STATE.exists() else {})}


state = {}


def save():
    with lock:
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        tmp.replace(STATE)


def log(msg):
    line = f"{datetime.now():%d.%m. %H:%M} {msg}"
    print(line, flush=True)
    with lock, LOG.open("a") as f:
        f.write(line + "\n")


def notify(msg):
    log(msg)
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    targets = ["persistent_notification.create"]
    if extra := (options().get("benachrichtigung") or "").strip():
        targets.append(extra if "." in extra else f"notify.{extra}")
    for target in targets:
        try:
            req = urllib.request.Request(
                f"http://supervisor/core/api/services/{target.replace('.', '/', 1)}",
                json.dumps({"title": "Kleinanzeigen", "message": msg}).encode(),
                {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).close()
        except OSError as ex:
            log(f"Benachrichtigung über {target} fehlgeschlagen: {ex}")


# ---------------------------------------------------------------- Bot aufrufen

def bot_config(folder):
    return {
        "ad_files": [f"./{folder}/**/ad_*.yaml"],
        "ad_defaults": {"republication_interval": 365},  # den Zeitplan macht der Rotator
        "download": {"dir": "./ads", "folder_name_template": "ad_{id}", "ad_file_name_template": "ad_{id}"},
        "publishing": {"package_selection": "BASIS", "delete_old_ads": "AFTER_PUBLISH",
                       "delete_old_ads_by_title": False, "local_path_renaming": {"mode": "TEMPLATE_MATCH"}},
        # Den Browser startet der Rotator, der Bot verbindet sich nur (siehe start_browser)
        "browser": {"arguments": [f"--remote-debugging-port={DEBUG_PORT}"], "use_private_window": False,
                    "user_data_dir": str(DATA / "browser-profile")},
        "login": {"username": "${KLEINANZEIGEN_BOT_USERNAME}", "password": "${KLEINANZEIGEN_BOT_PASSWORD}"},
        "captcha": {"auto_restart": False},
        "timeouts": {"multiplier": 2.0},  # der Pi ist langsamer als ein PC
        "update_check": {"enabled": False},
    }


def write_configs():
    for d in (ADS, OLD, ORIG):
        d.mkdir(parents=True, exist_ok=True)
    (DATA / "config.yaml").write_text(yaml.safe_dump(bot_config("ads")))
    (DATA / "config-old.yaml").write_text(yaml.safe_dump(bot_config("old")))


def browser_ready():
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{DEBUG_PORT}/json/version", timeout=5) as resp:
            return resp.status == 200
    except (OSError, ValueError):
        return False


def browser_command(method, params=None):
    """Schickt einen DevTools-Befehl an den Browser und gibt die Antwort zurück (kleiner WebSocket-Client)."""
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{DEBUG_PORT}/json/version", timeout=5) as resp:
        path = urllib.parse.urlparse(json.load(resp)["webSocketDebuggerUrl"]).path
    with socket.create_connection(("127.0.0.1", DEBUG_PORT), timeout=5) as sock, sock.makefile("rb") as stream:
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{DEBUG_PORT}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        while stream.readline().strip():
            pass
        data = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
        mask = os.urandom(4)
        sock.sendall(b"\x81\xfe" + struct.pack(">H", len(data)) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        size = stream.read(2)[1]
        if size > 125:
            size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
        return json.loads(stream.read(size))


def stop_browser(proc):
    # Sauber schließen lassen, ein hartes Ende kann ein gerade erfolgtes Login verlieren.
    try:
        if proc.poll() is None:
            browser_command("Browser.close")
            proc.wait(20)
    except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired):
        pass
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
            proc.wait(wait)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass


def start_browser():
    """Startet Chromium und wartet, bis es bereit ist. Der Bot selbst würde nach knapp 3 Sekunden aufgeben."""
    profile = DATA / "browser-profile"
    profile.mkdir(exist_ok=True)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):  # Reste eines früheren Containers
        (profile / name).unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "SUPERVISOR_TOKEN"}
    log_path = DATA / "chromium.log"
    started = time.time()
    with log_path.open("w") as out:
        proc = subprocess.Popen(
            [CHROMIUM, f"--remote-debugging-port={DEBUG_PORT}", f"--user-data-dir={profile}", "--disable-dev-shm-usage",
             "--disk-cache-size=52428800", "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-search-engine-choice-screen",
             "--window-size=1280,860", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=DATA, env=env, start_new_session=True)
    while time.time() - started < BROWSER_WAIT and proc.poll() is None and not job["cancel"]:
        if browser_ready():
            log(f"Browser bereit nach {time.time() - started:.0f} s.")
            return proc
        time.sleep(0.5)
    code = proc.poll()
    stop_browser(proc)
    if job["cancel"]:
        raise RotatorError("Lauf abgebrochen.")
    print("--- Ausgabe von Chromium ---\n" + "\n".join(log_path.read_text(errors="replace").splitlines()[-40:]), flush=True)
    raise RotatorError("Der Browser startet nicht " + (f"(Exitcode {code})" if code is not None else f"(nach {BROWSER_WAIT} s)")
                       + ". Details stehen im Protokoll des Add-ons.")


def bot(command, *args, config="config.yaml"):
    """Startet Browser und Bot, gibt (Exitcode, Ausgabe) des Bots zurück."""
    if not options().get("benutzername") or not options().get("passwort"):
        raise RotatorError("Bitte zuerst Benutzername und Passwort in der Add-on-Konfiguration eintragen.")
    if state["login_needed"] and command != "login":
        raise RotatorError("Bitte zuerst im Add-on auf „Anmelden“ tippen.")
    job["cancel"] = False
    browser = start_browser()
    try:
        code, out = run_bot(command, *args, config=config)
    finally:
        stop_browser(browser)
    if command == "login":
        state["login_needed"] = code != 0
        save()
    elif code and "Logging in..." in out and "Login confirmed." not in out:
        # Nicht weiter probieren: Wiederholte Fehlversuche lösen bei Kleinanzeigen Sperren aus.
        state["login_needed"] = True
        save()
        raise RotatorError(
            "Kleinanzeigen hat Anmeldungen aus deinem Netz vorübergehend gesperrt. Bitte bis morgen warten und dich dann im Add-on neu "
            "anmelden. Bis dahin ruht die Automatik." if "IP_RANGE_BLOCKED" in out else
            "Die Anmeldung bei Kleinanzeigen ist fehlgeschlagen. Bitte im Add-on neu anmelden. Bis dahin ruht die Automatik.")
    return code, out


def run_bot(command, *args, config):
    """Startet den Bot in einem Pseudo-Terminal und gibt (Exitcode, Ausgabe) zurück."""
    opt = options()
    env = {**os.environ, "KLEINANZEIGEN_BOT_USERNAME": opt["benutzername"], "KLEINANZEIGEN_BOT_PASSWORD": opt["passwort"]}
    env.pop("SUPERVISOR_TOKEN", None)
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [BOT, command, *args, f"--config={DATA / config}", "--workspace-mode=portable", "--lang=en"],
        stdin=slave, stdout=slave, stderr=slave, cwd=DATA, env=env, start_new_session=True)
    os.close(slave)
    job.update(fd=master, proc=proc)
    out, seen, deadline = "", 0, time.time() + BOT_TIMEOUT
    try:
        while True:
            if select.select([master], [], [], 1)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # Terminal geschlossen
                    break
                if not chunk:
                    break
                print(chunk.decode(errors="replace"), end="", flush=True)
                out += ANSI.sub("", chunk.decode(errors="replace")).replace("\r", "")
                if match := PROMPT.search(out, seen):
                    seen = match.end()
                    job["needs_user"] = True
                    deadline = time.time() + USER_WAIT
                    if command != "login":
                        notify("Kleinanzeigen braucht dich (Captcha, SMS-Code oder Rückfrage). Bitte im Add-on „Browser öffnen“, "
                               "erledigen und danach auf „Fertig“ tippen.")
            elif proc.poll() is not None:
                break
            if job["cancel"] or time.time() > deadline:
                raise RotatorError("Lauf abgebrochen." if job["cancel"] else "Zeitüberschreitung, Lauf abgebrochen.")
        return proc.wait(timeout=30), out
    finally:
        job.update(needs_user=False, fd=None, proc=None)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(2)
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        os.close(master)


def parse_list(out):
    """Liest die Ausgabe von `list` in {id: {title, status}} ein."""
    ads = {int(i): {"title": t.strip(), "status": s.strip()}
           for i, t, s in re.findall(r"^ID: (\d+)\n  title: (.*)\n  status: (.*)$", out, re.M)}
    if not ads and "No online ads found." not in out:
        raise RotatorError("Die Liste deiner Anzeigen war nicht lesbar.")
    return ads


def fetch_online():
    code, out = bot("list")
    if code:
        raise RotatorError("Deine Anzeigen konnten nicht abgerufen werden. Details stehen im Protokoll des Add-ons.")
    return parse_list(out)


# ---------------------------------------------------------------- Lokale Anzeigen-Dateien

def find_ad(ad_id, base=None):
    """(Datei, Inhalt) der lokalen Anzeige mit dieser ID oder (None, None)."""
    for path in sorted((base or ADS).glob("*/ad_*.yaml")):
        ad = yaml.safe_load(path.read_text())
        if ad and ad.get("id") == ad_id:
            return path, ad
    return None, None


def local_ids():
    return {(yaml.safe_load(p.read_text()) or {}).get("id") for p in ADS.glob("*/ad_*.yaml")}


def remove_ad(ad_id, base=None):
    path, _ = find_ad(ad_id, base)
    if path:
        shutil.rmtree(path.parent)


def set_price(path, price):
    # Nur diese eine Zeile ändern. Ein erneutes Schreiben des YAML könnte z. B. Postleitzahlen
    # mit führender Null verfälschen.
    text, n = re.subn(r"(?m)^price:.*$", f"price: {price}", path.read_text())
    if n != 1:
        raise RotatorError(f"Preis in {path.name} nicht gefunden.")
    path.write_text(text)


def images_of(path, ad):
    return [path.parent / name for name in ad.get("images") or []]


def same_picture(a, b):
    """Gleiches Motiv trotz anderer Komprimierung und Größe? Im Zweifel nein, dann gilt das Bild von online."""
    with Image.open(a) as x, Image.open(b) as y:
        diff = ImageChops.difference(*(i.convert("RGB").resize((32, 32)) for i in (x, y)))
    return max(high for _, high in diff.getextrema()) <= 24


def keep_original_images(key, path, ad):
    """Setzt die zuerst geladenen Bilder wieder ein, sonst würden sie mit jeder Runde neu komprimiert.
    Wurden Bilder online geändert, gelten die neuen."""
    folder, current = ORIG / key, images_of(path, ad)
    saved = sorted(folder.glob("*"), key=lambda p: int(p.stem)) if folder.exists() else []
    same = len(saved) == len(current) and all(
        s.suffix == c.suffix and same_picture(s, c) for s, c in zip(saved, current))
    if saved and same:
        for s, c in zip(saved, current):
            shutil.copyfile(s, c)
        return
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    for i, c in enumerate(current, 1):
        shutil.copyfile(c, folder / f"{i}{c.suffix}")


def as_datetime(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except ValueError:
        return datetime.now()


# ---------------------------------------------------------------- Preislogik

def next_price(item, opt):
    """Preis für das nächste Neu-Einstellen. None = Anzeige ohne festen Preis."""
    if item.get("new_price"):
        return item["new_price"]
    price = item.get("price")
    if not price:
        return None
    if price <= item["floor"]:
        return price
    # kaufmännisch runden, wie es auch der Bot macht
    return max(item["floor"], int(price * (100 - opt["senkung_prozent"]) / 100 + 0.5))


def due_on(item, opt):
    return datetime.fromisoformat(item["published"]) + timedelta(days=opt["intervall_tage"])


def quota_left(opt, now=None):
    since = ((now or datetime.now()) - timedelta(days=30)).isoformat()
    state["published"] = [p for p in state["published"] if p > since]
    return opt["max_anzeigen_30_tage"] - len(state["published"])


# ---------------------------------------------------------------- Abläufe

def refresh_item(item, ad):
    price = int(ad["price"]) if ad.get("price") else None
    item.update(title=str(ad.get("title")), price=price)
    if item.get("floor") is None and price:
        item["floor"] = max(1, round(price * options()["mindestpreis_prozent"] / 100))
        item["start_price"] = price


def import_ad(ad_id):
    path, ad = find_ad(ad_id)
    if not path:
        log(f"Anzeige {ad_id} konnte nicht importiert werden, nächster Versuch beim nächsten Lauf.")
        return
    # Ein früheres Neu-Einstellen mit unklarem Ausgang hat doch geklappt: Die neue Anzeige ersetzt die alte.
    for item in state["items"].values():
        if item.get("uncertain") and item["title"] == str(ad.get("title")):
            old_id = item["id"]
            stash_old(old_id, move=True)
            state["old"][str(old_id)] = {"key": item["key"], "new_id": ad_id}
            item.update(id=ad_id, status="active", uncertain=False, fails=0, published=datetime.now().isoformat())
            refresh_item(item, ad)
            state["published"].append(item["published"])
            log(f"„{item['title']}“: Neu-Einstellen hatte doch geklappt, alte Anzeige wird entfernt.")
            return
    key = str(state["next_key"])
    state["next_key"] += 1
    published = as_datetime(ad.get("updated_on") or ad.get("created_on")).isoformat()
    item = {"key": key, "id": ad_id, "enabled": True, "status": "active", "published": published, "floor": None,
            "start_price": None, "new_price": None, "rounds": 0, "fails": 0, "uncertain": False}
    refresh_item(item, ad)
    state["items"][key] = item
    state["published"].append(published)
    keep_original_images(key, path, ad)
    log(f"Importiert: „{item['title']}“, {item['price']} €, Mindestpreis {item['floor']} €")


def stash_old(ad_id, move=False):
    path, _ = find_ad(ad_id)
    if path:
        target = OLD / f"ad_{ad_id}"
        shutil.rmtree(target, ignore_errors=True)
        (shutil.move if move else shutil.copytree)(str(path.parent), str(target))


def clean_up_old(online):
    """Entfernt alte Anzeigen, deren Nachfolger online ist. Fehlt der Nachfolger, gilt wieder die alte."""
    delete = []
    for old_id, info in list(state["old"].items()):
        oid, item = int(old_id), state["items"].get(info["key"])
        if oid not in online:
            remove_ad(oid, OLD)
            del state["old"][old_id]
        elif online.get(info["new_id"], {}).get("status") == "active":
            delete.append(old_id)
        elif info["new_id"] not in online and item and item["id"] == info["new_id"]:
            remove_ad(info["new_id"])
            if path := find_ad(oid, OLD)[0]:
                shutil.move(str(path.parent), str(ADS / f"ad_{oid}"))
            item.update(id=oid, status=online[oid]["status"], enabled=False)
            del state["old"][old_id]
            notify(f"„{item['title']}“: Die neue Anzeige ist nicht mehr da (verkauft, gelöscht oder abgelehnt), die alte ist noch "
                   "online. Automatik für diesen Artikel pausiert, bitte prüfen.")
    if delete:
        bot("delete", f"--ads={','.join(delete)}", config="config-old.yaml")


def forget_ended():
    """Löscht Dateien längst verkaufter Artikel, damit die Speicherkarte nicht vollläuft."""
    limit = (datetime.now() - timedelta(days=KEEP_ENDED_DAYS)).isoformat()
    in_use = {info["key"] for info in state["old"].values()}
    for key, item in list(state["items"].items()):
        if item["status"] == "ended" and key not in in_use and (item.get("ended") or limit) < limit:
            remove_ad(item["id"])
            shutil.rmtree(ORIG / key, ignore_errors=True)
            del state["items"][key]


def sync():
    """Gleicht mit dem Konto ab: Verkauftes beenden, Reserviertes merken, Neues importieren."""
    online = fetch_online()
    with lock:
        for item in state["items"].values():
            status = online.get(item["id"], {}).get("status", "ended")
            if status != item["status"]:
                if status == "ended":
                    log(f"„{item['title']}“ ist nicht mehr online (verkauft oder gelöscht) und wird nicht neu eingestellt.")
                item["status"] = status
                item["ended"] = datetime.now().isoformat() if status == "ended" else None
        forget_ended()
    clean_up_old(online)
    known = {item["id"] for item in state["items"].values()}  # erst jetzt, clean_up_old kann IDs zurücksetzen
    new = [i for i, ad in online.items()
           if i not in known and str(i) not in state["old"] and ad["status"] == "active"]
    if new:
        bot("download", f"--ads={','.join(map(str, new))}")
        with lock:
            for ad_id in new:
                import_ad(ad_id)
    save()
    return online


def rotate(item):
    """Stellt einen Artikel neu ein. Gibt True bei Erfolg zurück."""
    opt, old_id = options(), item["id"]
    # Vorher beiseitelegen: So fällt ein fehlgeschlagener Download auf, statt alte Daten zu verwenden.
    stash_old(old_id, move=True)
    try:
        bot("download", f"--ads={old_id}")
    finally:
        path, ad = find_ad(old_id)
        if not path and (saved := find_ad(old_id, OLD)[0]):
            shutil.move(str(saved.parent), str(ADS / f"ad_{old_id}"))
    if not path:
        raise RotatorError("Anzeige konnte nicht gelesen werden.")
    if not ad.get("active"):
        log(f"„{item['title']}“ ist gerade nicht aktiv (z. B. reserviert) und wird übersprungen.")
        return False
    images = images_of(path, ad)
    if (ORIG / item["key"]).exists() and any((ORIG / item["key"]).iterdir()) and not images:
        raise RotatorError("Bilder konnten nicht gelesen werden.")
    with lock:
        refresh_item(item, ad)
        keep_original_images(item["key"], path, ad)
        before, price = item["price"], next_price(item, opt)
        if price:
            set_price(path, price)
    remove_ad(old_id, OLD)
    stash_old(old_id)
    ids = local_ids()
    with lock:
        item["uncertain"] = True  # gilt bis zum Beweis des Gegenteils, auch wenn das Add-on jetzt abstürzt
        save()
    bot("publish", f"--ads={old_id}")
    new = local_ids() - ids
    if len(new) != 1:
        raise RotatorError("Neu-Einstellen wurde nicht bestätigt.")
    now = datetime.now().isoformat()
    with lock:
        item.update(id=new.pop(), price=price or before, new_price=None, published=now, rounds=item["rounds"] + 1,
                    fails=0, uncertain=False, status="active")
        state["old"][str(old_id)] = {"key": item["key"], "new_id": item["id"]}
        state["published"].append(now)
        save()
    log(f"Neu eingestellt: „{item['title']}“" + (f", {before} € → {price} €" if price else ""))
    return True


def run_all():
    """Der tägliche Lauf."""
    online = sync()
    opt = options()
    with lock:
        # Unklares Neu-Einstellen: Taucht keine zweite Anzeige mit dem Titel auf (auch keine in Prüfung),
        # wurde sie nicht veröffentlicht und der Artikel darf es wieder versuchen.
        known = {i["id"] for i in state["items"].values()} | {int(o) for o in state["old"]}
        unknown_titles = {ad["title"] for ad_id, ad in online.items() if ad_id not in known}
        for item in state["items"].values():
            item["uncertain"] = item["uncertain"] and item["title"] in unknown_titles
        due = sorted((i for i in state["items"].values()
                      if i["enabled"] and i["status"] == "active" and not i["uncertain"] and due_on(i, opt) <= datetime.now()
                      and i["id"] not in {o["new_id"] for o in state["old"].values()}),
                     key=lambda i: i["published"])
        left = quota_left(opt)
    if due and left <= 0:
        notify(f"Limit von {opt['max_anzeigen_30_tage']} Anzeigen in 30 Tagen erreicht, heute wird nichts neu eingestellt.")
    due = due[:max(0, min(left, opt["max_pro_lauf"]))]
    if not state["live"]:
        for item in due:
            log(f"[Testmodus] Würde neu einstellen: „{item['title']}“, {item['price']} € → {next_price(item, opt)} €")
        log(f"Testlauf fertig, {len(due)} Artikel fällig.")
        return
    done, failed = [], []
    for item in due:
        if job["cancel"]:
            break
        try:
            if rotate(item):
                done.append(f"{item['title']} ({item['price']} €)" if item["price"] else item["title"])
        except Exception as ex:  # ein Artikel darf die übrigen nicht blockieren
            if state["login_needed"]:
                failed.append(str(ex))
                break
            item["fails"] += 1
            failed.append(f"{item['title']}: {ex}")
            if item["fails"] >= MAX_FAILS:
                item["enabled"] = False
                failed.append(f"{item['title']}: nach {MAX_FAILS} Fehlversuchen pausiert")
        save()
    if (done or state["old"]) and not state["login_needed"]:
        sync()
    if done or failed:
        notify("\n".join(["Neu eingestellt: " + ", ".join(done)] * bool(done) + ["Fehler: " + "; ".join(failed)] * bool(failed)))
    else:
        log("Lauf fertig, nichts fällig.")


def login():
    code, _ = bot("login")
    log("Anmeldung erfolgreich." if code == 0 else "Anmeldung nicht bestätigt, bitte erneut versuchen.")


def start_job(name, func):
    if not job_lock.acquire(blocking=False):
        return False
    job.update(name=name, cancel=False)

    def work():
        try:
            func()
        except RotatorError as ex:
            notify(str(ex))
        except Exception as ex:
            traceback.print_exc()
            notify(f"Unerwarteter Fehler bei „{name}“: {ex}")
        finally:
            save()
            job["name"] = None
            job_lock.release()
    threading.Thread(target=work, daemon=True).start()
    return True


def scheduler():
    while True:
        try:
            now = datetime.now()
            if (not state["login_needed"] and options().get("benutzername") and state["last_run"] != f"{now:%Y-%m-%d}"
                    and f"{now:%H:%M}" >= options()["uhrzeit"] and start_job("Täglicher Lauf", run_all)):
                state["last_run"] = f"{now:%Y-%m-%d}"
                save()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# ---------------------------------------------------------------- Preisvergleich

PRICE = re.compile(r"^((?:\d{1,3}(?:\.\d{3})+)|\d+) ?€(?: ?VB)?$")
SKIP_TITLES = re.compile(r"\b(suche|defekt\w*|kaputt\w*|bastler\w*|tausch\w*|ersatzteil\w*)\b", re.I)


class SearchParser(HTMLParser):
    """Titel (h2/h3) und Preis je <article data-adid>. Durchgestrichene Preise zählen nicht."""

    def __init__(self):
        super().__init__()
        self.offers, self.cur, self.stack = [], None, []  # stack: (Tag, Art) geöffneter Sonderbereiche

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "article" and attrs.get("data-adid"):
            self.cur, self.stack = {"title": "", "price": None}, []
        old = "old-price" in (attrs.get("class") or "")
        if old or tag in ("h2", "h3", "s", "del", "script", "style"):
            self.stack.append((tag, "title" if tag in ("h2", "h3") and not old else "skip"))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()
        if tag == "article" and self.cur:
            self.offers.append(self.cur)
            self.cur = None

    def handle_data(self, data):
        text = " ".join(data.split())
        if not self.cur or not text:
            return
        if self.stack and self.stack[-1][1] == "title":
            self.cur["title"] += text
        elif not self.stack and self.cur["price"] is None and (m := PRICE.match(text)):
            self.cur["price"] = int(m[1].replace(".", ""))


def search_url(query):
    return "https://www.kleinanzeigen.de/s-suchanfrage.html?keywords=" + urllib.parse.quote_plus(query)


def price_stats(html):
    parser = SearchParser()
    parser.feed(html)
    prices = sorted(o["price"] for o in parser.offers if o["price"] and not SKIP_TITLES.search(o["title"]))
    if prices:
        mid = statistics.median(prices)
        prices = [p for p in prices if mid / 4 <= p <= mid * 4]  # Zubehör und Mondpreise
    if len(prices) < 5:
        return None
    low, mid, high = statistics.quantiles(prices, n=4, method="inclusive")
    return {"count": len(prices), "low": round(low), "median": round(mid), "high": round(high),
            "suggest": round(mid), "suggest_floor": max(1, round(low * 0.8))}


def check_price(query):
    url = search_url(query)
    try:
        html = subprocess.run(
            [CHROMIUM, "--headless=new", "--disable-gpu", "--disable-dev-shm-usage", "--user-data-dir=/tmp/preischeck",
             "--timeout=20000", "--dump-dom", url], capture_output=True, text=True, timeout=60).stdout
        stats = price_stats(html)
    except (OSError, subprocess.TimeoutExpired) as ex:
        log(f"Preisvergleich fehlgeschlagen: {ex}")
        stats = None
    return {"url": url, "stats": stats}


# ---------------------------------------------------------------- Oberfläche

def view():
    opt = options()
    with lock:
        items = []
        for item in state["items"].values():
            waiting = item["enabled"] and item["status"] == "active"
            items.append({**item, "next_price": next_price(item, opt),
                          "due": f"{due_on(item, opt):%d.%m.%Y}" if waiting else None})
        items.sort(key=lambda i: (i["status"] == "ended", i["published"]))
        password = DATA / ".vnc-password"
        return {"items": items, "live": state["live"], "job": job["name"], "needs_user": job["needs_user"], "login_needed": state["login_needed"],
                "configured": bool(opt.get("benutzername") and opt.get("passwort")),
                "vnc_password": password.read_text().strip() if password.exists() else "",
                "time": opt["uhrzeit"], "interval": opt["intervall_tage"], "percent": opt["senkung_prozent"],
                "quota_left": quota_left(opt), "quota": opt["max_anzeigen_30_tage"],
                "log": LOG.read_text().splitlines()[-40:] if LOG.exists() else []}


def positive(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("Bitte einen ganzen Eurobetrag ab 1 eingeben.")
    return value


def action(name, body):
    if name == "item":
        with lock:
            item = state["items"][body["key"]]
            if "floor" in body:
                item["floor"] = positive(body["floor"])
            if "new_price" in body:
                item["new_price"] = positive(body["new_price"]) if body["new_price"] is not None else None
            if "enabled" in body:
                item.update(enabled=bool(body["enabled"]), fails=0)
            save()
    elif name == "live":
        state["live"] = bool(body["live"])
        log("Automatik eingeschaltet." if state["live"] else "Testmodus eingeschaltet.")
        save()
    elif name in ("run", "sync", "login"):
        label, func = {"run": ("Lauf", run_all), "sync": ("Abgleich", sync), "login": ("Anmeldung", login)}[name]
        if not start_job(label, func):
            raise ValueError("Es läuft schon etwas, bitte kurz warten.")
    elif name == "continue":
        if job["fd"] is not None and job["needs_user"]:
            job["needs_user"] = False
            os.write(job["fd"], b"\n")
    elif name == "cancel":
        job["cancel"] = True
    elif name == "price":
        return check_price(str(body["query"])[:100])
    else:
        raise KeyError(name)
    return view()


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        # Nur der Home-Assistant-Ingress darf zugreifen, er prüft vorher die Anmeldung.
        if self.client_address[0] in ALLOWED:
            return True
        self.reply(403, {"error": "Nur über Home Assistant erreichbar."})
        return False

    def do_GET(self):
        if not self.allowed():
            return
        path = self.path.split("?")[0].strip("/")
        if path == "":
            self.reply(200, (Path(__file__).parent / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "api/state":
            self.reply(200, view())
        elif match := re.fullmatch(r"img/(\d+)", path):
            files = sorted((ORIG / match[1]).glob("1.*"))
            self.reply(200, files[0].read_bytes(), "image/jpeg") if files else self.reply(404, {})
        else:
            self.reply(404, {})

    def do_POST(self):
        if not self.allowed():
            return
        if self.headers.get("Content-Type") != "application/json":
            self.reply(415, {"error": "JSON erwartet"})
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            self.reply(200, action(self.path.split("?")[0].strip("/").removeprefix("api/"), body))
        except (KeyError, ValueError, TypeError) as ex:
            self.reply(400, {"error": str(ex)})

    def log_message(self, *args):
        pass


def main():
    os.umask(0o077)
    write_configs()
    state.update(load_state())
    save()
    if LOG.exists():  # Protokoll begrenzen
        LOG.write_text("\n".join(LOG.read_text().splitlines()[-1000:]) + "\n")
    threading.Thread(target=scheduler, daemon=True).start()
    log("Kleinanzeigen Rotator gestartet.")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
