# eviqo_client.py
# Long-running connection to the EVIQO cloud: keeps a live copy of the charger's
# values and lets other code set the current or start/stop charging.
#
# Protocol details come from the community reverse-engineering in
# github.com/tsightler/eviqo (unofficial; EVIQO could change it at any time).

import base64
import hashlib
import json
import threading
import time

import certifi
import requests
import websocket

WS_URL = "wss://app.eviqo.io/dashws"
LOGIN_PAGE = "https://app.eviqo.io/dashboard/login"
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
CLIENT_INFO = {"clientType": "web", "version": "0.98.2", "locale": "en_US"}

PIN_CURRENT = "3"       # current limit setting (the app's slider)
PIN_STATUS = "10"       # 0 unplugged, 1 plugged in, 2 charging, 3 stopped
PIN_CHARGE_CTRL = "15"  # start/stop control
STATUS_NAMES = {"0": "unplugged", "1": "plugged in", "2": "charging", "3": "stopped"}

WIDGET_UPDATE = 0x14    # value update (also the type we send commands with)
APP_UPDATE = 0x19       # value changed by a person in the EVIQO app
KEEPALIVE_SECONDS = 15


class EviqoClient:
    def __init__(self, email, password, log=print):
        self.email = email
        self.password = password
        self.log = log

        self.ws = None
        self.send_lock = threading.Lock()
        self.counter = 0
        self.last_keepalive = 0.0

        self.connected = False
        self.device_id = None
        self.device_name = None
        self.pin_names = {}     # "3" -> "Current"
        self.values = {}        # "Current" -> "12"
        self.last_update = None  # time.time() of the last value received
        self.last_app_change = None  # (time, name, value) of the last change made in the EVIQO app

    # ---------- public API ----------

    def start(self):
        threading.Thread(target=self._run_forever, daemon=True, name="eviqo").start()

    def snapshot(self):
        v = dict(self.values)
        status = v.get("Status")
        return {
            "connected": self.connected,
            "device_name": self.device_name,
            "status_code": status,
            "status": STATUS_NAMES.get(status, "unknown"),
            "set_current_a": _num(v.get("Current")),
            "current_max_a": _num(v.get("Current max")),
            "amps": _num(v.get("Amperage")),
            "power_kw": _num(v.get("Power")),
            "voltage": _num(v.get("Voltage")),
            "session_kwh": _num(v.get("Session power")),
            "session_duration": v.get("Session duration"),
            "last_update": self.last_update,
            "last_app_change": self.last_app_change,
        }

    def set_current(self, amps):
        amps = int(amps)
        self._command(PIN_CURRENT, str(amps))
        self.values["Current"] = str(amps)

    def start_charging(self):
        status = self.values.get("Status")
        if status == "1":
            self._command(PIN_CHARGE_CTRL, "1", "0")
        elif status == "3":
            self._command(PIN_CHARGE_CTRL, "3", "0", "1", "0")
        else:
            raise RuntimeError(f"Can't start: charger is {STATUS_NAMES.get(status, 'in an unknown state')}")

    def stop_charging(self):
        status = self.values.get("Status")
        if status != "2":
            raise RuntimeError(f"Can't stop: charger is {STATUS_NAMES.get(status, 'in an unknown state')}, not charging")
        self._command(PIN_CHARGE_CTRL, "2", "0")

    # ---------- connection loop ----------

    def _run_forever(self):
        backoff = 10
        while True:
            try:
                self._connect()
                backoff = 10
                while True:
                    self._keepalive()
                    got = self._recv(1.0)
                    if got:
                        self._handle(*got)
            except Exception as e:
                if self.connected:
                    self.log(f"EVIQO connection lost: {e}")
                else:
                    self.log(f"EVIQO connect failed: {e}")
            self.connected = False
            try:
                if self.ws:
                    self.ws.close()
            except Exception:
                pass
            self.ws = None
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)

    def _connect(self):
        self.counter = 0
        r = requests.get(LOGIN_PAGE, headers={"User-Agent": USER_AGENT}, timeout=15)
        cookie = "; ".join(f"{k}={v}" for k, v in r.cookies.items())
        self.ws = websocket.create_connection(
            WS_URL,
            header=[f"User-Agent: {USER_AGENT}", "Origin: https://app.eviqo.io"],
            cookie=cookie or None,
            timeout=15,
            sslopt={"ca_certs": certifi.where()},
        )
        self.last_keepalive = time.time()

        # Log in
        self._send({"email": self.email, "hash": self._password_hash(), **CLIENT_INFO},
                   0x00, 0x02, 0x00, 0x03)
        if not isinstance(self._wait_response(), dict):
            raise RuntimeError("login rejected (check EVIQO email/password)")

        # Find the charger
        self._send({
            "docType": "DEVICE", "mode": "MATCH_ALL", "viewType": "LIST",
            "filters": [{"type": "SUB_SEGMENT", "filters": [], "mode": "MATCH_ANY", "isCurrent": True}],
            "offset": 0, "limit": 17, "order": "ASC", "sortBy": "Name",
        }, 0x01, 0x1B, 0x00)
        resp = self._wait_response()
        docs = resp.get("docs") if isinstance(resp, dict) else None
        if not docs:
            raise RuntimeError("no charger found on this EVIQO account")
        device = docs[0][1]
        self.device_id = str(device["deviceId"])
        self.device_name = (device.get("name") or "").strip()

        # Load its dashboard: names, pins and starting values
        self._send(self.device_id, 0x00, 0x49, 0x01)
        self._wait_response()
        self._send({"pageId": "17948", "deviceId": self.device_id, "dashboardPageId": None},
                   0x01, 0x04, 0x00)
        page = self._wait_response()
        if not isinstance(page, dict) or "dashboard" not in page:
            raise RuntimeError("couldn't load charger dashboard")
        for widget in page["dashboard"].get("widgets", []):
            for module in widget.get("modules", []):
                for stream in module.get("displayDataStreams", []):
                    pin, name = str(stream.get("pin")), stream.get("name")
                    self.pin_names[pin] = name
                    value = (stream.get("visualization") or {}).get("value")
                    if value is not None:
                        self.values[name] = value
        self.last_update = time.time()
        self.connected = True
        self.log(f"EVIQO connected: '{self.device_name}' is {STATUS_NAMES.get(self.values.get('Status'), 'unknown')}")

    # ---------- low-level ----------

    def _password_hash(self):
        email_hash = hashlib.sha256(self.email.lower().encode("utf-8")).digest()
        return base64.b64encode(hashlib.sha256(self.password.encode("utf-8") + email_hash).digest()).decode()

    def _send(self, payload, b1, b2, b3, b4=None):
        with self.send_lock:
            if self.ws is None:
                raise RuntimeError("not connected to EVIQO")
            if b4 is None:
                b4 = self.counter & 0xFF
                self.counter += 1
            if payload is None:
                body = b""
            elif isinstance(payload, str):
                body = payload.encode("utf-8")
            else:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.ws.send_binary(bytes([b1, b2, b3, b4]) + body)

    def _command(self, pin, *values):
        if not self.connected:
            raise RuntimeError("not connected to EVIQO")
        for v in values:
            self._send(f"{self.device_id}\x00vw\x00{pin}\x00{v}", 0x00, WIDGET_UPDATE, 0x00)
            time.sleep(0.025)

    def _recv(self, timeout):
        self.ws.settimeout(timeout)
        try:
            msg = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            return None
        if isinstance(msg, str) or len(msg) < 4:
            return None
        return msg[:4], msg[4:]

    def _wait_response(self, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = self._recv(max(0.1, deadline - time.time()))
            if got is None:
                continue
            header, payload = got
            if header[1] in (WIDGET_UPDATE, APP_UPDATE) and payload:
                self._handle(header, payload)
                continue
            if not payload:
                return None
            text = payload.decode("utf-8", errors="replace")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
        return None

    def _handle(self, header, payload):
        if header[1] not in (WIDGET_UPDATE, APP_UPDATE) or not payload:
            return
        parts = payload.decode("utf-8", errors="replace").split("\x00")
        if len(parts) < 4:
            return
        pin, value = parts[2], parts[3]
        name = self.pin_names.get(pin, f"pin {pin}")
        old = self.values.get(name)
        self.values[name] = value
        self.last_update = time.time()
        if header[1] == APP_UPDATE:
            self.last_app_change = (time.time(), name, value)
            self.log(f"Changed in EVIQO app: {name} = {value}")
        elif pin == PIN_STATUS and old != value:
            self.log(f"Charger status: {STATUS_NAMES.get(value, value)}")

    def _keepalive(self):
        if time.time() - self.last_keepalive >= KEEPALIVE_SECONDS:
            self._send(None, 0x00, 0x06, 0x00)
            self.last_keepalive = time.time()


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None
