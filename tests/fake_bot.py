#!/usr/bin/env python3
"""Ersatz für kleinanzeigen-bot: gleiche Befehle, Ausgaben und Dateien, aber das "Konto" ist account.json."""
import json, sys, os, shutil
from pathlib import Path
import yaml
from PIL import Image

args = [a for a in sys.argv[2:]]
cmd = sys.argv[1]
opts = dict(a[2:].split("=", 1) for a in args)
cfg = yaml.safe_load(Path(opts["config"]).read_text())
root = Path(opts["config"]).parent
acc_file = root / "account.json"
acc = json.loads(acc_file.read_text())
assert os.environ["KLEINANZEIGEN_BOT_PASSWORD"] and "SUPERVISOR_TOKEN" not in os.environ
ids = [int(i) for i in opts.get("ads", "").split(",") if i]
files = {yaml.safe_load(p.read_text())["id"]: p for p in root.glob(cfg["ad_files"][0])}
fault = acc.get("fault")
acc.setdefault("calls", []).append([cmd, ids])
store = lambda: acc_file.write_text(json.dumps(acc))
store()

if cmd == "list":
    if acc.get("captcha"):
        input("Press a key to continue... ")
    if fault == "login":
        print("[INFO] Logging in...\n[ERROR] STILL_ON_PASSWORD_PAGE + IP_RANGE_BLOCKED"); sys.exit(1)
    print("[INFO] Already logged in.")
    print("\n\n".join(f"ID: {i}\n  title: {a['title']}\n  status: {a['state']}\n  expires: 01.02.2027"
                      for i, a in acc["ads"].items()) or "No online ads found.")
elif cmd == "login":
    assert sys.stdin.isatty(); input("Press ENTER when done... "); sys.exit(1 if fault == "login" else 0)
elif cmd == "download":
    for i in ids:
        a = acc["ads"].get(str(i))
        if not a or fault == "download":
            continue
        d = root / "ads" / f"ad_{i}"
        shutil.rmtree(d, ignore_errors=True); d.mkdir(parents=True)
        img = Image.linear_gradient("L").rotate(a.get("img", 0)).convert("RGB")
        img.save(d / f"ad_{i}__img1.jpg", quality=a.get("quality", 80))
        price = f"price: {a['price']}\n" if a["price"] else "price:\n"
        (d / f"ad_{i}.yaml").write_text(f"# schema\nid: {i}\nactive: {str(a['state'] == 'active').lower()}\n"
            f"title: {json.dumps(a['title'])}\ndescription: |\n  Text\n  price: 5\n{price}contact:\n  zipcode: 08056\n"
            f"images:\n- ad_{i}__img1.jpg\ncreated_on: {a['created']}\n")
elif cmd == "publish":
    for i in ids:
        p = files[i]; text = p.read_text(); ad = yaml.safe_load(text)
        assert "zipcode: 08056" in text
        if fault == "publish":
            sys.exit(1)
        new = acc["next"]; acc["next"] += 1
        acc["ads"][str(new)] = {**acc["ads"][str(i)], "price": ad["price"], "state": "pending" if fault in ("review", "uncertain_review") else "active"}
        if fault in ("uncertain", "uncertain_review"):
            store(); sys.exit(1)
        if fault != "review":
            del acc["ads"][str(i)]
        store()
        p.write_text(text.replace(f"id: {i}\n", f"id: {new}\n"))
        p.rename(p.parent / f"ad_{new}.yaml"); p.parent.rename(p.parent.parent / f"ad_{new}")
elif cmd == "delete":
    for i in ids:
        assert i in files
        acc["ads"].pop(str(i), None)
    store()
