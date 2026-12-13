# controller.py
# Auto mode: charge the car from solar the house doesn't need.
#
# Every fresh Tesla reading (about every 20 s):
#   1. Gate: below pw_min the car stays off and the Powerwall charges first.
#   2. Available power: from each reading, work out how much power the car could
#      take right now (solar minus everything in the house except the car). This
#      number doesn't depend on what the car is currently drawing.
#   3. Filter: take the MEDIAN of the available power over the last few minutes
#      (the response window, 5 min by default). Anything shorter than about half
#      the window, like a microwave or blender run or a passing cloud, never
#      becomes the median, so it's ignored completely.
#   4. Target current = (median available power + Powerwall goal) / volts.
#      Powerwall goal: if the Powerwall is above the hold level (95%, or pw_min if
#      higher), the car may also draw DRAIN_W from it ("room for late sun").
#   5. Whole amps: when the target falls between two settings (e.g. 14.4 A), the
#      charger alternates between them so the average matches.
#
# Guards against rapid on/off: the median, plus a minimum run time and minimum
# off time around every start and stop.

import json
import math
import statistics
import threading
import time
from collections import deque

# ---------- tuning values ----------
MIN_AMPS = 6              # J1772 minimum charging current
ROOM_PCT = 5              # room for late sun: hold the Powerwall at 100 - this while the car charges
DRAIN_W = 800             # how fast the car may draw the Powerwall down to that hold level
PW_HYSTERESIS_PCT = 2     # car stops once the Powerwall falls this far below pw_min
FULL_PCT = 99             # at or above this the Powerwall counts as full
SETTLE_S = 45             # after changing the current, ignore readings this long (car ramping + Tesla lag)
CHANGE_EVERY_S = 60       # at most one current change per this many seconds
MIN_SAMPLES = 4           # readings needed in the window before deciding anything
MIN_RUN_S = 300           # once started, keep charging at least this long (unless Powerwall/safety stop)
MIN_OFF_S = 300           # once stopped, stay off at least this long
STOP_AFTER_S = 300        # filtered available power must stay below the minimum this long before stopping
                          # (so a cloud or appliance lasting a few minutes never stops the car)
BLIND_RETRY_S = 600       # after stopping for lack of sun, wait this long before another blind start
BLIND_FLOW_W = 400        # Powerwall/grid flow smaller than this at 100% = solar may be held back
STALE_STOP_S = 180        # stop charging if Tesla data is older than this
START_STOP_GAP_S = 60     # minimum time between any two start/stop commands
OWN_ECHO_S = 10           # ignore "changed in EVIQO app" messages this soon after our own command
DITHER_LIMIT = 60         # amp-seconds; keeps the whole-amp alternation from winding up
DEFAULT_VOLTS = 240
WINDOW_CHOICES = [3, 5, 10]   # response window options, minutes

DEFAULT_SETTINGS = {"enabled": False, "paused": False, "pw_min": 80, "max_amps": 32, "window_min": 5}
# "paused" = EV override: someone changed the charger by hand, so auto steps aside
# until the car is unplugged or Resume auto is tapped.


class AutoController:
    def __init__(self, tesla, charger, settings_path, log=print, record=None):
        self.tesla = tesla          # dict kept fresh by app.py's Tesla loop
        self.charger = charger      # EviqoClient
        self.settings_path = settings_path
        self.log = log              # short messages for the Activity list
        self.record = record        # called with one dict per Tesla reading (CSV log)

        self.settings = dict(DEFAULT_SETTINGS)
        self._load_settings()

        self.history = deque()      # (time, raw available W) from settled, non-duplicate readings
        self.allowed = False
        self.draining = False
        self.target = None          # target current, decimal amps
        self.dither = 0.0           # amp-seconds the charger has been below (+) or above (-) target
        self.blind_pending = False  # started blind at max current; next settled reading sets the level
        self.state_text = "Starting up."
        self.last_tesla_seen = None
        self.last_values = None
        self.last_decide = None
        self.last_change = 0.0
        self.last_own_command = 0.0
        self.last_start = 0.0
        self.last_stop = 0.0
        self.last_no_sun_stop = 0.0
        self.low_since = None
        self.last_status = None
        self.last_app_change_seen = None

    # ---------- settings ----------

    def _load_settings(self):
        try:
            with open(self.settings_path) as f:
                self.settings.update(json.load(f))
        except (OSError, ValueError):
            pass

    def _save_settings(self):
        try:
            with open(self.settings_path, "w") as f:
                json.dump(self.settings, f, indent=2)
        except OSError as e:
            self.log(f"Couldn't save settings: {e}")

    @property
    def paused(self):
        return self.settings["paused"]

    def _set_paused(self, value):
        if self.settings["paused"] != value:
            self.settings["paused"] = value
            self._save_settings()

    def update_settings(self, enabled=None, pw_min=None, max_amps=None, window_min=None):
        if pw_min is not None:
            pw_min = int(pw_min)
            if not 0 <= pw_min <= 100:
                raise ValueError("pw_min must be 0 to 100")
            if pw_min != self.settings["pw_min"]:
                self.settings["pw_min"] = pw_min
                self.log(f"Powerwall minimum set to {pw_min}%")
        if max_amps is not None:
            max_amps = int(max_amps)
            if not MIN_AMPS <= max_amps <= 48:
                raise ValueError(f"max current must be {MIN_AMPS} to 48 A")
            if max_amps != self.settings["max_amps"]:
                self.settings["max_amps"] = max_amps
                self.log(f"Max charging current set to {max_amps} A")
        if window_min is not None:
            window_min = int(window_min)
            if window_min not in WINDOW_CHOICES:
                raise ValueError(f"response window must be one of {WINDOW_CHOICES} minutes")
            if window_min != self.settings["window_min"]:
                self.settings["window_min"] = window_min
                self.log(f"Response window set to {window_min} min")
        if enabled is not None:
            enabled = bool(enabled)
            if enabled and (self.settings["paused"] or not self.settings["enabled"]):
                self.log("Auto mode on")
                self._reset()
            elif not enabled and self.settings["enabled"]:
                self.log("Auto mode off")
            self.settings["enabled"] = enabled
            self.settings["paused"] = False
        self._save_settings()

    def manual_override(self, what):
        """A person changed the charger (dashboard or EVIQO app): start an EV override."""
        if self.settings["enabled"] and not self.paused:
            self._set_paused(True)
            self.log(f"EV override ({what}): auto returns when the car is unplugged, or tap Resume auto")

    def note_own_command(self):
        self.last_own_command = time.time()

    def snapshot(self):
        return {
            "enabled": self.settings["enabled"],
            "paused": self.paused,
            "pw_min": self.settings["pw_min"],
            "max_amps": self.settings["max_amps"],
            "window_min": self.settings["window_min"],
            "window_choices": WINDOW_CHOICES,
            "state_text": self.state_text,
            "room_pct": ROOM_PCT,
            "min_amps": MIN_AMPS,
            "target_a": self.target,
        }

    # ---------- main loop ----------

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="auto").start()

    def _run(self):
        while True:
            try:
                self._tick()
            except Exception as e:
                self.log(f"Auto mode error: {e}")
            time.sleep(2)

    def _reset(self):
        self.target = None
        self.dither = 0.0
        self.low_since = None
        self.blind_pending = False

    def _tick(self):
        now = time.time()
        c = self.charger.snapshot()
        status = c["status_code"]

        # Unplugging the car ends a manual override
        if self.last_status not in (None, "0") and status == "0" and self.paused:
            self._set_paused(False)
            self.log("Car unplugged: EV override ended, auto is back")
        self.last_status = status

        # A change made in the EVIQO app counts as a manual override
        app_change = c["last_app_change"]
        if app_change and app_change != self.last_app_change_seen:
            self.last_app_change_seen = app_change
            if app_change[0] - self.last_own_command > OWN_ECHO_S:
                self.manual_override(f"EVIQO app: {app_change[1]} = {app_change[2]}")

        # A new Tesla poll arrived?
        T = self.tesla
        fresh = T["last_update"] is not None and T["last_update"] != self.last_tesla_seen
        dup = False
        if fresh:
            self.last_tesla_seen = T["last_update"]
            values = (T["solar_w"], T["home_w"], T["battery_w"], T["grid_w"], T["level_pct"])
            dup = values == self.last_values          # Tesla's cloud hadn't refreshed yet
            self.last_values = values
            if not dup:
                self._add_history(now, c)

        info = {"goal_w": None, "avail_w": None, "action": "repeat reading" if dup else ""}
        try:
            if not self.settings["enabled"]:
                self.state_text = "Auto is off. Use Manual override to control the charger."
                self._reset()
            elif self.paused:
                self.state_text = "EV override: the charger was changed by hand. Auto returns when the car is unplugged, or tap Resume auto."
                self._reset()
            elif not c["connected"]:
                self.state_text = "Waiting for the charger connection."
            elif status == "0":
                self.state_text = "Waiting for the car to be plugged in."
                self._reset()
            elif not T["last_update"] or now - T["last_update"] > STALE_STOP_S:
                self.state_text = "No recent Tesla data, so charging is held off."
                if status == "2" and now - max(self.last_start, self.last_stop) > START_STOP_GAP_S:
                    self._stop("no recent Tesla data")
                    info["action"] = "stop (no Tesla data)"
            elif fresh and not dup:
                self._decide(now, c, status, info)
        finally:
            if fresh and self.record:
                self._record_row(c, info)

    def _add_history(self, now, c):
        """Store this reading's available power: what the car could take, regardless of what it's drawing."""
        T = self.tesla
        if T["battery_w"] is None or T["grid_w"] is None:
            return
        if now - self.last_change < SETTLE_S:
            return                                     # the car is still ramping, or Tesla hasn't caught up
        car_w = (c["power_kw"] or 0.0) * 1000 if c["status_code"] == "2" else 0.0
        raw = car_w - (T["battery_w"] + T["grid_w"])   # = solar minus the house without the car
        self.history.append((now, raw))
        window = self.settings["window_min"] * 60
        while self.history and now - self.history[0][0] > window:
            self.history.popleft()

    # ---------- the decision ----------

    def _decide(self, now, c, status, info):
        T = self.tesla
        level, batt, grid = T["level_pct"], T["battery_w"], T["grid_w"]
        if level is None or batt is None or grid is None:
            return
        pw_min = self.settings["pw_min"]
        max_a = min(self.settings["max_amps"], c["current_max_a"] or 48)
        volts = c["voltage"] or DEFAULT_VOLTS
        charging = status == "2"
        set_a = c["set_current_a"] or MIN_AMPS
        dt = now - self.last_decide if self.last_decide else 20.0
        self.last_decide = now

        # 1. Gate (hysteresis so it doesn't flicker at the line)
        if level >= pw_min:
            self.allowed = True
        elif level < pw_min - PW_HYSTERESIS_PCT:
            self.allowed = False
        if not self.allowed:
            self.state_text = f"Powerwall {level:.0f}% is below {pw_min}%, so it charges first."
            self._reset()
            if charging and now - max(self.last_start, self.last_stop) > START_STOP_GAP_S:
                self._stop(f"Powerwall below {pw_min}%")
                info["action"] = f"stop (below pw_min)"
            return

        # 2. Powerwall goal: drain toward the hold level while above it
        hold = min(max(pw_min, 100 - ROOM_PCT), FULL_PCT)
        if level > hold + 0.5:
            self.draining = True
        elif level <= hold:
            self.draining = False
        goal = DRAIN_W if self.draining else 0
        info["goal_w"] = goal

        # Blind start: the first settled reading measures the overshoot directly
        if charging and self.blind_pending:
            if T["last_update"] - self.last_change < SETTLE_S:
                self.state_text = f"Testing at {set_a:.0f} A to measure hidden solar..."
                return
            self.blind_pending = False
            avail = (c["power_kw"] or 0.0) * 1000 - (batt + grid)
            self.history.clear()
            self.history.append((now, avail))
            self.target = max(MIN_AMPS, min(max_a, (avail + goal) / volts))
            new_a = int(self.target)
            info["avail_w"] = avail
            if new_a != int(set_a):
                self._set_current(new_a, set_a, f"measured {avail / 1000:.1f} kW available")
                info["action"] = f"set {new_a} A (blind test result)"
            return

        # 3. Filtered available power
        if len(self.history) < MIN_SAMPLES:
            self.state_text = f"Collecting readings ({len(self.history)}/{MIN_SAMPLES})..."
            return
        med = statistics.median(v for _, v in self.history)
        info["avail_w"] = med

        if not charging:
            self._decide_start(now, status, level, batt + grid, med, goal, volts, max_a, set_a, info)
            return

        # 4. Target current
        self.target = max(MIN_AMPS - 1, min(max_a, (med + goal) / volts))

        # Too little sun even at the minimum: stop, but never sooner than MIN_RUN_S after starting
        if self.target < MIN_AMPS:
            self.low_since = self.low_since or now
            wait = max(STOP_AFTER_S - (now - self.low_since), MIN_RUN_S - (now - self.last_start))
            self.state_text = f"Not enough sun even at {MIN_AMPS} A. Stopping in {max(0, wait):.0f} s if it stays this way."
            if wait <= 0 and now - max(self.last_start, self.last_stop) > START_STOP_GAP_S:
                self._stop("not enough sun")
                self.last_no_sun_stop = now
                self._reset()
                info["action"] = "stop (not enough sun)"
                return
            new_a = MIN_AMPS
        else:
            self.low_since = None
            # 5. Whole amps: alternate between the two settings around the target
            base = math.floor(self.target)
            self.dither += (self.target - set_a) * dt
            self.dither = max(-DITHER_LIMIT, min(DITHER_LIMIT, self.dither))
            new_a = base + 1 if (self.dither > 0 and base + 1 <= max_a and self.target > base) else base
            new_a = max(MIN_AMPS, min(max_a, new_a))
            why = f"Powerwall {level:.0f}%, drawing it toward {hold}%" if self.draining else "spare solar only"
            self.state_text = f"Charging at {set_a:.0f} A, target {self.target:.1f} A ({why})."

        if new_a != int(set_a) and now - self.last_change >= CHANGE_EVERY_S:
            self._set_current(new_a, set_a, f"target {self.target:.1f} A")
            info["action"] = f"set {new_a} A"

    def _decide_start(self, now, status, level, flow, med, goal, volts, max_a, set_a, info):
        if status not in ("1", "3"):                # not plugged in / not stopped
            return
        off_left = MIN_OFF_S - (now - self.last_stop)
        # Starting needs real spare solar for the minimum current. The Powerwall
        # allowance (goal) only sets how high to start, never whether to start, so
        # weak late sun goes into refilling the Powerwall instead.
        clear = med >= MIN_AMPS * volts
        # Powerwall full and nothing flowing: solar may be held back, so test blind
        blind = (level >= FULL_PCT and not clear and abs(flow) <= BLIND_FLOW_W
                 and now - self.last_no_sun_stop > BLIND_RETRY_S)
        if not (clear or blind):
            if level >= FULL_PCT and now - self.last_no_sun_stop <= BLIND_RETRY_S:
                wait = BLIND_RETRY_S - (now - self.last_no_sun_stop)
                self.state_text = f"Powerwall full. Will test for hidden sun again in {wait / 60:.0f} min."
            else:
                self.state_text = (f"Not enough spare solar to charge "
                                   f"({max(0.0, med) / 1000:.1f} kW spare, {MIN_AMPS * volts / 1000:.1f} kW needed).")
            return
        if off_left > 0:
            self.state_text = f"Spare solar found. Waiting {off_left:.0f} s since the last stop before restarting."
            return
        if now - max(self.last_start, self.last_stop) <= START_STOP_GAP_S:
            return
        if clear:
            amps = max(MIN_AMPS, min(max_a, int((med + goal) // volts)))
            self._set_current(amps, set_a, "start level")
            self._start("spare solar")
            self.target = float(amps)
        else:
            amps = max_a   # start at the max on purpose: the Powerwall discharge shows exactly how far to come down
            self._set_current(amps, set_a, "blind test")
            self._start("blind test, Powerwall full")
            self.blind_pending = True
        self.dither = 0.0
        info["action"] = f"start at {amps} A"

    # ---------- actions ----------

    def _set_current(self, amps, old, reason=""):
        if int(amps) == int(old or 0):
            return
        self.note_own_command()
        self.charger.set_current(amps)
        self.last_change = time.time()
        self.log(f"Auto: {old:.0f} A -> {amps} A" + (f" ({reason})" if reason else ""))

    def _start(self, why):
        self.note_own_command()
        try:
            self.charger.start_charging()
            self.log(f"Auto: started charging ({why})")
        except RuntimeError as e:
            self.log(f"Auto: couldn't start ({e})")
        self.last_start = self.last_change = time.time()

    def _stop(self, why):
        self.note_own_command()
        try:
            self.charger.stop_charging()
            self.log(f"Auto: stopped charging ({why})")
        except RuntimeError as e:
            self.log(f"Auto: couldn't stop ({e})")
        self.last_stop = self.last_change = time.time()

    # ---------- CSV log ----------

    def _record_row(self, c, info):
        T = self.tesla
        mode = "off" if not self.settings["enabled"] else ("override" if self.paused else "auto")
        self.record({
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T["last_update"])),
            "solar_w": _r(T["solar_w"]), "home_w": _r(T["home_w"]),
            "battery_w": _r(T["battery_w"]), "grid_w": _r(T["grid_w"]),
            "pw_pct": _r(T["level_pct"], 1),
            "charger": c["status"], "set_a": _r(c["set_current_a"]), "draw_a": _r(c["amps"], 1),
            "car_kw": _r(c["power_kw"], 2), "volts": _r(c["voltage"]),
            "mode": mode, "pw_goal_w": _r(info["goal_w"]), "avail_w": _r(info["avail_w"]),
            "ideal_a": _r(self.target, 2), "action": info["action"],
        })


def _r(x, nd=0):
    if x is None:
        return ""
    return round(x, nd) if nd else int(round(x))
