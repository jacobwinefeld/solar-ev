# Solar EV charging

Charges the Chevy Bolt from solar power that would otherwise be wasted. It runs 24/7 on a Raspberry Pi next to the router and has a dashboard you can open from any phone or computer on the home Wi-Fi.

## Quick reference

**Dashboard** (home Wi-Fi only)
- `http://solarpi.local:8080` on most devices
- `http://192.168.1.15:8080` if the first one doesn't load

**Connect to the Pi** from a Mac terminal: `ssh jacob@solarpi.local` (or `ssh jacob@192.168.1.15`). Type `exit` to disconnect; the program keeps running.

**Once connected:**

| Command | What it does |
|---|---|
| `solar-status` | Is it running? Look for `active (running)`. Press q to exit |
| `solar-log` | Live output. Ctrl+C exits without stopping the program |
| `solar-stop` / `solar-start` | Stop or start the program |
| `solar-restart` | Restart it, e.g. after updating code |
| `journalctl -u solar-ev --since today` | Everything it printed today. Press q to exit |
| `sudo reboot` | Restart the Pi. Wait about a minute before reconnecting |
| `sudo shutdown now` | Shut down safely before unplugging. Pulling the plug while it runs can corrupt the SD card |
| `sudo apt update && sudo apt full-upgrade -y` | System updates. Every month or two is plenty |
| `vcgencmd get_throttled` | Power check. `0x0` means the power supply is fine |
| `iw wlan0 get power_save` | Wi-Fi check. Should say `off` |

The `solar-` commands are shortcuts set up in the Pi's `~/.bashrc` (see setup step 11). The program starts by itself when the Pi powers on and restarts by itself within 10 seconds if it crashes.

**Update the code** from a Mac, in this folder:
```
scp app.py controller.py dashboard.html plot.html jacob@solarpi.local:solar-ev/
ssh jacob@solarpi.local
solar-restart
```
(List only the files that changed.)

**Rules**
- Only run the program on one device at a time. Two copies would fight over the charger.
- Never upload `config.json` or the `.pypowerwall` files anywhere. They hold passwords and login tokens.

## Why

The house has solar panels and a Tesla Powerwall 3. Grid export is turned off, so once the Powerwall is full, any extra solar is thrown away (curtailed). This program watches the solar and the Powerwall and adjusts the car's charging current so the car uses that extra solar, without draining the Powerwall or pulling from the grid.

## Hardware and accounts

- Tesla solar + Powerwall 3, read through Tesla's cloud with the `pypowerwall` library
- EVIQO Level 2 charger, controlled through EVIQO's cloud (the same connection the EVIQO phone app uses)
- Raspberry Pi 3 Model B running Raspberry Pi OS Lite (64-bit), on Wi-Fi next to the router

Neither connection is an official public API. Tesla's is the unofficial Owner API that the Tesla app uses. EVIQO's protocol is undocumented; `eviqo_client.py` is a Python client based on the open-source TypeScript client [tsightler/eviqo](https://github.com/tsightler/eviqo) (MIT license). Either company could change things and break this.

## How auto mode works

### Inputs
Every ~20 s from Tesla:
```
solar      W
house      W, including the car
pw_flow    W   + = Powerwall supplying, − = Powerwall charging
grid       W   + = importing
pw         %   Powerwall charge (Tesla updates it only every ~5 min)
```
From the charger: status (unplugged / plugged in / charging / stopped), set current, actual draw, voltage.

A Tesla reading is thrown out if:
```
any value missing  OR  house = 0  OR  |house − (solar + pw_flow + grid)| > 150 W
```

### Derived values
```
spare      = car_draw − pw_flow − grid          (= solar − house without the car)
spare_med  = median(spare over the last 5 min)  ("Response time": 3, 5 or 10 min)
             skips readings < 45 s after any start or current change (car ramping, Tesla lag)
             skips exact repeats of the previous reading
             needs ≥ 4 readings before deciding anything
min_w      = 6 A × voltage ≈ 1.5 kW              (lowest current the car accepts)
target_A   = (spare_med + drawdown_w) ÷ voltage, capped at max current (32 A)
```
A median ignores anything shorter than about half the window (microwave, kettle, short cloud).

### 1. Gate
```
pw ≥ pw_min            → allowed
pw < pw_min − 2        → not allowed: stop the car if charging, do nothing else
in between             → unchanged (stops on/off flicker at the line)
pw_min max = 95
```

### 2. Draw-down (room for late sun)
A full Powerwall throttles solar and hides it; at 95% it can absorb, so readings show the real surplus.
```
pw ≥ 97                → draw-down on
pw ≤ 95                → draw-down off
drawdown_w = 800 W  only if draw-down on AND spare_med ≥ min_w  (never on top of fading sun)
```

### 3. Car off: start?
```
A. normal start:
   spare_med ≥ min_w  AND  ≥ 5 min since the last stop
   → start at floor(target_A)

B. full-current test (Powerwall full, solar may be throttled):
   pw ≥ 99
   AND spare_med < min_w
   AND |pw_flow + grid| ≤ 400 W        (more = solar already maxed, nothing hidden)
   AND solar hasn't read 0 for 5 min    (night)
   AND ≥ 10 min since the last stop for lack of sun
   → solar_before = median(solar over the last 5 min)
   → start at max current (32 A ≈ 7.7 kW, more than the panels can give)

otherwise → stay off
```

### 4. Test result
Uses the first reading ≥ 45 s after the start where the car draws ≥ 90% of the set current.
```
car draws < 5 A                      → car full (see 6)
no valid reading within 90 s         → stop, retry in 10 min
rise = solar − solar_before
rise < min_w                         → stop now (no minimum run), retry in 10 min
rise ≥ min_w                         → spare_test = car_draw − pw_flow − grid
                                       current = (spare_test + drawdown_w) ÷ voltage, min 6 A
                                       → normal control (5)
```
The rise check measures solar, so an appliance running during the test can't fool it.

### 5. Car charging: normal control
```
target_A < 6:
   hold 6 A (Powerwall covers the shortfall)
   stop when target_A < 6 for 5 min straight  AND  ≥ 5 min since the start
target_A ≥ 6:
   sum += (target_A − set_A) × seconds since the last reading
   sum > 0 → ceil(target_A),  else → floor(target_A)
   at most one change per minute
solar < 10 W for 3 readings in a row → stop now  (while charging, solar can't be throttled, so 0 = dark)
```
Example: target 14.4 A → about 1.5 min at 14 A, 1 min at 15 A, repeat.

### 6. Car full
```
charging ends on its own (status → stopped / plugged in, no stop command from auto, no app change)
OR car draws < 5 A for 60 s while charging (lowest setting 6 A draws 5.8 A) (≥ 2 min after a start)
   (the car dropped its current on its own; a full Bolt idles at ~1.2 A with status still "charging")
OR car doesn't start charging within 2 min of a start command
→ car_full: stop, and never start again until the car is unplugged
```
`car_full` is saved, so it survives a restart. Turning auto off and on clears it.

### Always on
```
no good Tesla reading for 3 min             → stop
after any stop                              → off ≥ 5 min
two start/stop commands                     → ≥ 60 s apart
manual change (dashboard or EVIQO app)      → EV override: auto pauses until unplugged or "Resume auto"
program restart                             → no start/stop just for restarting:
                                              waits up to 3 min for the first Tesla reading,
                                              keeps charging if pw ≥ pw_min − 2
```
Manual current buttons only work while the car is charging.

### Night
`spare` is negative (house runs off the Powerwall) → no normal start. Solar 0 for 5 min → no test. By morning pw < 99 → normal rules.

### Known gap
The Powerwall slows its own charging near full (~92% at 4 kW, ~96% at 1.5 kW). In that stretch solar is throttled but pw < 99, so neither start fires (~0.1 kWh/day lost). pw_min ≈ 90 starts the car before it.

## The dashboard

- **Auto**: on/off switch and what auto mode is doing right now
- **Home energy**: solar, home use, Powerwall, grid
- **Charger**: status, current, voltage, this session's energy
- **History**: pick a day, then Plot (interactive charts, smoothing slider, Download data) or Download (CSV)
- **Manual override**: current −/+ and presets, start/stop
- **Settings**: Powerwall threshold, max current, response time
- **Activity**: recent events

Each day's readings are saved to `logs/YYYY-MM-DD.csv` and kept for 30 days.

## Files

| File | What it does |
|---|---|
| `app.py` | Main program: reads Tesla, talks to the charger, runs the controller, logs, serves the dashboard |
| `controller.py` | Auto-mode logic described above. All the numbers are at the top of the file |
| `eviqo_client.py` | Connection to the EVIQO charger |
| `dashboard.html`, `plot.html` | Web pages for the dashboard and the day plot |
| `solar-ev.service` | Tells the Pi's systemd to start the program at boot and restart it after a crash |
| `config.example.json` | Template for `config.json` (logins) |
| `requirements.txt` | Python packages |

Not in the repo on purpose: `config.json` (passwords), `.pypowerwall.auth` and `.pypowerwall.site` (Tesla login tokens), `settings.json` (dashboard settings), `logs/`, `venv/`.

## Setup on a new Pi

No monitor needed. These steps use username `jacob` and hostname `solarpi`; if you pick others, change them in `solar-ev.service` too.

1. **Write the SD card.** On a computer, install Raspberry Pi Imager. Choose Raspberry Pi 3, then Raspberry Pi OS (other) → Raspberry Pi OS Lite (64-bit), then the SD card. In Edit Settings, set hostname `solarpi`, username and password, the home Wi-Fi (main router's network, 2.4 GHz; country US), time zone America/Los_Angeles, and under Services turn on SSH with password login. Leave Raspberry Pi Connect off.
2. **Boot it.** Put the card in the Pi, place it near the router, and power it with a micro-USB supply (2 A or more). Wait about 3 minutes.
3. **Connect:** `ssh jacob@solarpi.local`. If it says "Connection refused" after 5+ minutes, SSH didn't get turned on: put the card back in the computer, run `touch /Volumes/bootfs/ssh`, and boot again.
4. **Install updates and tools:**
   ```
   sudo apt update && sudo apt full-upgrade -y
   sudo apt install -y python3-venv python3-pip
   mkdir ~/solar-ev
   ```
5. **Turn off Wi-Fi power saving** (it causes slow, erratic responses). Find the Wi-Fi connection name with `nmcli connection show` (the one on `wlan0`, e.g. `netplan-wlan0-<network>`), then:
   ```
   sudo nmcli connection modify <name> 802-11-wireless.powersave 2
   sudo nmcli connection up <name>
   ```
   Check with `iw wlan0 get power_save` (should say `off`).
6. **Copy the files** from a computer, in this folder:
   ```
   scp app.py controller.py eviqo_client.py dashboard.html plot.html requirements.txt config.json solar-ev.service jacob@solarpi.local:solar-ev/
   ```
   (Make `config.json` first: copy `config.example.json` and fill in the Tesla email and EVIQO email/password.)
7. **Install the Python packages** on the Pi:
   ```
   cd ~/solar-ev
   python3 -m venv venv
   venv/bin/pip install -r requirements.txt
   ```
8. **Tesla login.** On a computer, generate tokens with [tesla_auth](https://github.com/adriankumpf/tesla_auth). On the Pi, in `~/solar-ev`, run `venv/bin/python -m pypowerwall setup -headless` and paste them in. pypowerwall refreshes them automatically after that. Don't copy `.pypowerwall.auth` from another device.
9. **Test:** `venv/bin/python app.py`, open `http://solarpi.local:8080`, check that both dots are green, then Ctrl+C.
10. **Start it as a service:**
    ```
    sudo cp solar-ev.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now solar-ev
    ```
11. **Add the shortcuts:**
    ```
    cat >> ~/.bashrc <<'EOF'
    alias solar-start='sudo systemctl start solar-ev'
    alias solar-stop='sudo systemctl stop solar-ev'
    alias solar-restart='sudo systemctl restart solar-ev'
    alias solar-status='systemctl status solar-ev'
    alias solar-log='journalctl -u solar-ev -f'
    EOF
    source ~/.bashrc
    ```
12. **Reserve the Pi's address** in the router's settings ("DHCP reservation" or "static lease"), so `http://192.168.1.15:8080` keeps working on devices that don't understand `solarpi.local`.

## If the Tesla login expires

The dashboard's Tesla dot turns red and `solar-log` shows login errors. Redo step 8, then `solar-restart`.
