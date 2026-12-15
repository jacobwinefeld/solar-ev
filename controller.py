# controller.py
# Auto mode: charge the car from solar the house doesn't need.
# The full logic is written out step by step in README.md ("How auto mode works").
#
# Per fresh Tesla reading (~20 s):
#   1. Gate: pw < pw_min - 2 -> car off; pw >= pw_min -> allowed.
#   2. spare = car draw - Powerwall out - grid in (= solar - house without car).
#      spare_med = median of spare over the response window (5 min).
#   3. Car off: start if spare_med >= 6 A worth, or run the full-current test
#      when the Powerwall is full (solar may be throttled).
#   4. Test: start at max current; pass only if solar rose >= 6 A worth.
#   5. Car on: target = (spare_med + draw-down) / volts, alternate whole amps;
#      stop after 5 min below 6 A, or right away if solar reads 0 (dark).
#   6. Car full (charging ends or fades on its own): off until replugged.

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
DRAIN_START_PCT = 2       # only start that draw-down once the Powerwall is this far above the hold level
PW_MIN_MAX = 100 - ROOM_PCT  # highest allowed pw_min setting (above this there'd be no room for late sun)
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
BLIND_FLOW_W = 400        # Powerwall full and supplying more than this = solar already maxed, nothing hidden
STALE_STOP_S = 180        # stop charging if Tesla data is older than this
START_STOP_GAP_S = 60     # minimum time between any two start/stop commands
OWN_ECHO_S = 10           # ignore "changed in EVIQO app" messages this soon after our own command
DITHER_LIMIT = 60         # amp-seconds; keeps the whole-amp alternation from winding up
CAR_FULL_NO_DRAW_S = 60   # charger on but the car drawing under NO_DRAW_A this long = car is full
CAR_FULL_AFTER_START_S = 120  # ...but only this long after a start (the car ramps up from 0 at first)
NO_DRAW_A = 5.0           # lowest setting is 6 A (car draws 5.8 A there), so under 5 A = car refusing power; a full Bolt idles at ~1.2 A
START_REFUSED_S = 120     # after our start command, charger still not charging this long = car refused
UNASKED_STOP_WAIT_S = 8   # charger left "charging" by itself: wait this long for an app-change message first
OWN_STOP_GRACE_S = 30     # charging ending this soon after our own stop command is ours, not the car's
SOLAR_ZERO_W = 10         # solar below this counts as zero
DARK_S = 300              # solar zero this long (car off) = night: no full-current test
DARK_READINGS = 3         # solar zero this many readings in a row while charging = dark: stop now
TEST_TIMEOUT_S = 90       # no valid full-current test reading by then = stop
TEST_DRAW_FRACTION = 0.9  # a test reading counts only if the car draws at least this share of the set current
STARTUP_GRACE_S = 180     # after the program starts, wait this long for Tesla data before treating it as stale
DEFAULT_VOLTS = 240
WINDOW_CHOICES = [3, 5, 10]   # response window options, minutes

DEFAULT_SETTINGS = {"enabled": False, "paused": False, "pw_min": 80, "max_amps": 32, "window_min": 5,
                    "car_full": False}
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
        self.allowed = None   # gate state; None until the first reading after startup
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
        self.no_draw_since = None
        self.unasked_stop_at = None  # when the charger left "charging" without anyone asking
        self.started_at = time.time()
        self.solar_hist = deque()   # (time, solar W) from fresh readings, for the test's "before" value
        self.solar_zero_since = None
        self.solar_zero_count = 0
        self.test_started = 0.0
        self.solar_before = None
        self.start_pending_since = None  # first start command the charger hasn't acted on yet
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
        self.settings["pw_min"] = max(0, min(int(self.settings["pw_min"]), PW_MIN_MAX))

    def _save_settings(self):
        try:
            with open(self.settings_path, "w") as f:
                json.dump(self.settings, f, indent=2)
        except OSError as e:
            self.log(f"Couldn't save settings: {e}")

    @property
    def paused(self):
        return self.settings["paused"]

    @property
    def car_full(self):
        return self.settings.get("car_full", False)

    def _set_car_full(self, value):
        if self.settings.get("car_full", False) != value:
            self.settings["car_full"] = value
            self._save_settings()

    def _set_paused(self, value):
        if self.settings["paused"] != value:
            self.settings["paused"] = value
            self._save_settings()

    def update_settings(self, enabled=None, pw_min=None, max_amps=None, window_min=None):
        if pw_min is not None:
            pw_min = int(pw_min)
            if not 0 <= pw_min <= PW_MIN_MAX:
                raise ValueError(f"pw_min must be 0 to {PW_MIN_MAX}")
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
                self.settings["car_full"] = False   # turning auto on (or Resume auto) also clears a "car is full" stop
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
            "pw_min_max": PW_MIN_MAX,
            "min_amps": MIN_AMPS,
            "target_a": self.target,
            "car_full": self.car_full,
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
        if status == "0":
            if self.car_full:
                self.log("Car unplugged: auto will charge again next time it's plugged in")
            self._set_car_full(False)
            self.no_draw_since = None
            self.unasked_stop_at = None
        # Charger left "charging" by itself (not unplugged, not our command): likely the car finished
        if (self.last_status == "2" and status in ("1", "3")
                and now - self.last_stop > OWN_STOP_GRACE_S):
            self.unasked_stop_at = now
        elif status == "2":
            self.unasked_stop_at = None
        self.last_status = status
        auto_active = self.settings["enabled"] and not self.paused
        if not auto_active:
            self.unasked_stop_at = None   # someone else is in charge; their stops aren't the car finishing

        # Car full: the charger is on but the car takes (almost) nothing, or it refused our start
        amps = c["amps"] or 0.0
        if status in ("0", "2"):
            self.start_pending_since = None
        if status == "2" and amps < NO_DRAW_A:
            self.no_draw_since = self.no_draw_since or now
        else:
            self.no_draw_since = None
        if auto_active and not self.car_full and c["connected"]:
            no_draw = (self.no_draw_since is not None and now - self.no_draw_since >= CAR_FULL_NO_DRAW_S
                       and now - self.last_start >= CAR_FULL_AFTER_START_S)
            refused = (self.start_pending_since is not None and status in ("1", "3")
                       and now - self.start_pending_since >= START_REFUSED_S)
            unasked = (self.unasked_stop_at is not None and now - self.unasked_stop_at >= UNASKED_STOP_WAIT_S)
            if no_draw or refused or unasked:
                why = ("charging ended on its own" if unasked else
                       "car stopped drawing power" if no_draw else "car didn't accept a start")
                self._mark_car_full(why, status)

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
                self._track_solar(now)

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
            elif self.car_full:
                self.state_text = ("The car stopped taking power, so it's probably full. Auto will charge again "
                                   "after the car is unplugged and plugged back in (or turn auto off and on).")
            elif self.blind_pending and status == "2" and now - self.test_started > TEST_TIMEOUT_S:
                self._stop("test: no valid reading in time")
                self.last_no_sun_stop = now
                self._reset()
                info["action"] = "stop (test timed out)"
            elif not T["last_update"] and now - self.started_at <= STARTUP_GRACE_S:
                self.state_text = "Starting up: waiting for Tesla data."   # never stop the car just for restarting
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

    def _track_solar(self, now):
        solar = self.tesla["solar_w"]
        if solar is None:
            return
        self.solar_hist.append((now, solar))
        while self.solar_hist and now - self.solar_hist[0][0] > DARK_S:
            self.solar_hist.popleft()
        if solar < SOLAR_ZERO_W:
            self.solar_zero_since = self.solar_zero_since or now
            self.solar_zero_count += 1
        else:
            self.solar_zero_since = None
            self.solar_zero_count = 0

    def _dark(self, now):
        return self.solar_zero_since is not None and now - self.solar_zero_since >= DARK_S

    def _mark_car_full(self, why, status):
        self._set_car_full(True)
        self.start_pending_since = None
        self.unasked_stop_at = None
        self._reset()
        self.log(f"Car looks full ({why}): auto won't charge again until it's unplugged and plugged back in")
        if status == "2":
            self._stop("car full")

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
        if self.allowed is None:
            # Just started: if the car is already charging inside the hysteresis band
            # (e.g. after a restart), keep it going instead of stopping it.
            self.allowed = level >= pw_min or (charging and level >= pw_min - PW_HYSTERESIS_PCT)
        if level >= pw_min:
            self.allowed = True
        elif level < pw_min - PW_HYSTERESIS_PCT:
            self.allowed = False
        if not self.allowed:
            self.state_text = f"Powerwall {level:.1f}% is below {pw_min}%, so it charges first."
            self._reset()
            if charging and now - max(self.last_start, self.last_stop) > START_STOP_GAP_S:
                self._stop(f"Powerwall below {pw_min}%")
                info["action"] = f"stop (below pw_min)"
            return

        # 2. Powerwall goal: drain toward the hold level while above it
        hold = min(max(pw_min, 100 - ROOM_PCT), FULL_PCT)
        if level >= hold + DRAIN_START_PCT:   # clearly above (e.g. plugged in at 100%), not just a small overshoot
            self.draining = True
        elif level <= hold:
            self.draining = False
        min_w = MIN_AMPS * volts

        # Full-current test result (see _decide_start): did solar rise when the car asked for more?
        if charging and self.blind_pending:
            self._test_result(now, c, set_a, volts, max_a, min_w, batt, grid, info)
            return

        # Dark while charging (solar can't be held back while the car charges): stop now
        if charging and self.solar_zero_count >= DARK_READINGS and now - self.last_start > START_STOP_GAP_S:
            self._stop("dark: solar is zero")
            self.last_no_sun_stop = now
            self._reset()
            info["action"] = "stop (dark)"
            return

        # 3. Filtered available power
        if len(self.history) < MIN_SAMPLES:
            self.state_text = f"Collecting readings ({len(self.history)}/{MIN_SAMPLES})..."
            return
        med = statistics.median(v for _, v in self.history)
        info["avail_w"] = med
        # Draw-down only on top of real sun: never to keep the car going as the sun fades
        goal = DRAIN_W if (self.draining and med >= min_w) else 0
        info["goal_w"] = goal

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
        if self.unasked_stop_at is not None:        # charging just ended by itself: never restart before deciding why
            self.state_text = "Charging ended on its own. Checking whether the car is full..."
            return
        off_left = MIN_OFF_S - (now - self.last_stop)
        # Starting needs real spare solar for the minimum current. The Powerwall
        # allowance (goal) only sets how high to start, never whether to start, so
        # weak late sun goes into refilling the Powerwall instead.
        clear = med >= MIN_AMPS * volts
        # Powerwall full and nothing flowing: solar may be held back, so test blind
        blind = (level >= FULL_PCT and not clear and abs(flow) <= BLIND_FLOW_W
                 and not self._dark(now) and now - self.last_no_sun_stop > BLIND_RETRY_S)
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
            amps = max_a   # ask for far more than the sun can give: solar rises by exactly what was hidden
            sol = [v for _, v in self.solar_hist]
            self.solar_before = statistics.median(sol) if sol else (self.tesla["solar_w"] or 0.0)
            self._set_current(amps, set_a, "full-current test")
            self._start("full-current test, Powerwall full")
            self.blind_pending = True
            self.test_started = now
        self.dither = 0.0
        info["action"] = f"start at {amps} A"

    def _test_result(self, now, c, set_a, volts, max_a, min_w, batt, grid, info):
        T = self.tesla
        elapsed = now - self.test_started
        car_a = c["amps"] or 0.0
        settled = T["last_update"] - self.last_change >= SETTLE_S
        valid = settled and car_a >= TEST_DRAW_FRACTION * set_a
        if settled and car_a < NO_DRAW_A:
            self._mark_car_full("car took no power in the test", "2")
            info["action"] = "stop (car full)"
            return
        if not valid:
            if elapsed > TEST_TIMEOUT_S:
                self._stop("test: no valid reading")
                self.last_no_sun_stop = now
                self._reset()
                info["action"] = "stop (test, no valid reading)"
            else:
                self.state_text = f"Testing at {set_a:.0f} A to measure hidden solar..."
            return
        self.blind_pending = False
        rise = (T["solar_w"] or 0.0) - self.solar_before
        avail = (c["power_kw"] or 0.0) * 1000 - (batt + grid)
        info["avail_w"] = avail
        if rise < min_w:
            # Not enough hidden sun for the minimum current: stop now (no minimum run for a test)
            self._stop(f"test: solar rose {rise / 1000:.1f} kW, need {min_w / 1000:.1f}")
            self.last_no_sun_stop = now
            self._reset()
            info["action"] = f"stop (test failed, solar +{rise:.0f} W)"
            return
        goal = DRAIN_W if (self.draining and avail >= min_w) else 0
        info["goal_w"] = goal
        self.history.clear()
        self.history.append((now, avail))
        self.target = max(MIN_AMPS, min(max_a, (avail + goal) / volts))
        new_a = int(self.target)
        self.log(f"Auto: test passed, solar rose {rise / 1000:.1f} kW")
        if new_a != int(set_a):
            self._set_current(new_a, set_a, f"measured {avail / 1000:.1f} kW available")
        info["action"] = f"set {new_a} A (test passed, solar +{rise:.0f} W)"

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
        if self.start_pending_since is None:
            self.start_pending_since = time.time()
        try:
            self.charger.start_charging()
            self.log(f"Auto: started charging ({why})")
        except RuntimeError as e:
            self.log(f"Auto: couldn't start ({e})")
        self.last_start = self.last_change = time.time()

    def _stop(self, why):
        self.note_own_command()
        self.start_pending_since = None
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
