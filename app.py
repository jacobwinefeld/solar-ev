# app.py
# Solar EV charging dashboard: live Tesla Powerwall numbers, EVIQO charger
# controls, and auto mode (charge the car from spare solar) on one web page.
#
# Run from the solar-ev folder:   python3 app.py
# Then open the address it prints on your phone or laptop (same Wi-Fi).

import csv
import glob
import json
import logging
import os
import re
import socket
import threading
import time
from collections import deque

import pypowerwall
from flask import Flask, abort, jsonify, request, send_file

from controller import AutoController
from eviqo_client import EviqoClient

HERE = os.path.dirname(os.path.abspath(__file__))
TESLA_POLL_SECONDS = 20  # raise to 30-60 if Tesla starts returning 429 / "too many requests"
EXPORT_SETTING_POLL_SECONDS = 1800
LOG_DIR = os.path.join(HERE, "logs")
LOG_KEEP_DAYS = 30

# ---------- config ----------

with open(os.path.join(HERE, "config.json")) as f:
    CONFIG = json.load(f)

# ---------- event log ----------

events = deque(maxlen=100)


def log(msg):
    stamp = time.strftime("%H:%M:%S")
    events.appendleft({"t": stamp, "msg": msg})
    print(f"{stamp}  {msg}", flush=True)


# ---------- CSV log: one file per day in logs/, one row per Tesla reading ----------

LOG_FIELDS = ["time", "solar_w", "home_w", "battery_w", "grid_w", "pw_pct", "charger", "set_a",
              "draw_a", "car_kw", "volts", "mode", "pw_goal_w", "avail_w", "ideal_a", "action"]
log_lock = threading.Lock()
checked_headers = set()


def ensure_header(path):
    """If a day's file was started by an older version with different columns, rewrite it
    once with the current columns (old rows get blanks in new columns), so the file stays valid."""
    if path in checked_headers or not os.path.exists(path):
        checked_headers.add(path)
        return
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames == LOG_FIELDS:
            checked_headers.add(path)
            return
        old_rows = list(reader)
    tmp = path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(old_rows)
    os.replace(tmp, path)
    checked_headers.add(path)


def record_row(row):
    day = row["time"][:10]
    path = os.path.join(LOG_DIR, f"{day}.csv")
    with log_lock:
        os.makedirs(LOG_DIR, exist_ok=True)
        ensure_header(path)
        new = not os.path.exists(path)
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
                prune_logs()
            w.writerow(row)


def prune_logs():
    files = sorted(glob.glob(os.path.join(LOG_DIR, "????-??-??.csv")))
    for old in files[:-LOG_KEEP_DAYS]:
        try:
            os.remove(old)
        except OSError:
            pass


# ---------- Tesla ----------

tesla = {
    "solar_w": None, "home_w": None, "battery_w": None, "grid_w": None,
    "level_pct": None, "grid_export": None, "last_update": None, "error": None,
}


BALANCE_TOLERANCE_W = 150  # home use must equal solar + Powerwall + grid within this


def check_reading(r):
    """Return None if a Tesla reading looks complete and consistent, else a short reason.
    On a bad connection pypowerwall can return some fields as None or 0; those must not reach
    the controller (a false 0 for Powerwall and grid looks like spare solar)."""
    missing = [k for k, v in r.items() if v is None]
    if missing:
        return "missing " + ", ".join(missing)
    if r["home_w"] <= 0:
        return "home use is 0"   # a house always draws something; all-zero readings are failures
    gap = r["home_w"] - (r["solar_w"] + r["battery_w"] + r["grid_w"])
    if abs(gap) > BALANCE_TOLERANCE_W:
        return f"numbers don't add up by {gap:.0f} W"
    return None


def tesla_loop():
    os.chdir(HERE)  # pypowerwall looks for its login files in the current folder
    pw = None
    last_export_check = 0.0
    while True:
        try:
            if pw is None:
                pw = pypowerwall.Powerwall(host="", email=CONFIG["tesla_email"], cloudmode=True)
                log("Tesla connected")
            readings = {
                "solar_w": pw.solar(),
                "home_w": pw.home(),
                "battery_w": pw.battery(),  # + discharging, - charging
                "grid_w": pw.grid(),        # + importing, - exporting
                "level_pct": pw.level(scale=True),
            }
            if time.time() - last_export_check > EXPORT_SETTING_POLL_SECONDS:
                tesla["grid_export"] = pw.get_grid_export()
                last_export_check = time.time()
            problem = check_reading(readings)
            if problem:
                raise RuntimeError(f"bad reading ({problem})")
            tesla.update(readings)
            tesla["last_update"] = time.time()
            if tesla["error"]:
                log("Tesla data back")
            tesla["error"] = None
        except Exception as e:
            if tesla["error"] is None:
                log(f"Tesla read failed: {e}")
            tesla["error"] = str(e)
        time.sleep(TESLA_POLL_SECONDS)


# ---------- EVIQO ----------

charger = EviqoClient(CONFIG["eviqo_email"], CONFIG["eviqo_password"], log=log)
auto = AutoController(tesla, charger, os.path.join(HERE, "settings.json"), log=log, record=record_row)

# ---------- web server ----------

app = Flask(__name__)


@app.get("/")
def index():
    return send_file(os.path.join(HERE, "dashboard.html"), max_age=0)  # never show a stale cached page


@app.get("/plot")
def plot():
    return send_file(os.path.join(HERE, "plot.html"), max_age=0)


@app.get("/api/status")
def status():
    return jsonify({
        "now": time.time(),
        "tesla": tesla,
        "charger": charger.snapshot(),
        "auto": auto.snapshot(),
        "events": list(events)[:30],
    })


@app.post("/api/charger")
def charger_command():
    body = request.get_json(force=True, silent=True) or {}
    action = body.get("action")
    try:
        if action == "current":
            amps = int(body.get("amps"))
            max_a = charger.snapshot()["current_max_a"] or 40
            if not 1 <= amps <= max_a:
                raise ValueError(f"current must be 1 to {max_a:g} A")
            auto.manual_override(f"set {amps} A")
            auto.note_own_command()
            charger.set_current(amps)
            log(f"Manual: set current to {amps} A")
        elif action == "start":
            auto.manual_override("start")
            auto.note_own_command()
            charger.start_charging()
            log("Manual: start charging")
        elif action == "stop":
            auto.manual_override("stop")
            auto.note_own_command()
            charger.stop_charging()
            log("Manual: stop charging")
        else:
            raise ValueError("unknown action")
        return jsonify({"ok": True})
    except Exception as e:
        log(f"Command failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/settings")
def settings():
    body = request.get_json(force=True, silent=True) or {}
    try:
        auto.update_settings(
            enabled=body.get("enabled"),
            pw_min=body.get("pw_min"),
            max_amps=body.get("max_amps"),
            window_min=body.get("window_min"),
        )
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/logs")
def list_logs():
    days = []
    for path in sorted(glob.glob(os.path.join(LOG_DIR, "????-??-??.csv")), reverse=True):
        with open(path) as f:
            rows = max(0, sum(1 for _ in f) - 1)
        days.append({"date": os.path.basename(path)[:10], "rows": rows,
                     "kb": round(os.path.getsize(path) / 1024)})
    return jsonify(days)


@app.get("/logs/<name>")
def get_log(name):
    # View in the browser, or download with ?download=1. Works for today's file while it's still growing.
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.csv", name):
        abort(404)
    path = os.path.join(LOG_DIR, name)
    if not os.path.exists(path):
        abort(404)
    download = request.args.get("download") == "1"
    return send_file(path, mimetype="text/csv" if download else "text/plain",
                     as_attachment=download, download_name=name, max_age=0)


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # no data is sent; this just picks the Wi-Fi interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # hide a log line for every page refresh
    port = int(CONFIG.get("port", 8080))
    threading.Thread(target=tesla_loop, daemon=True, name="tesla").start()
    charger.start()
    auto.start()
    print(f"\nDashboard running. Open on this computer:  http://localhost:{port}")
    print(f"Open on your phone (same Wi-Fi):          http://{local_ip()}:{port}\n")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
