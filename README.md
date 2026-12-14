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

## How it works

Every 20 seconds the program reads solar, home use, Powerwall power and charge %, and grid power from Tesla. A reading is thrown out if any value is missing or the numbers don't add up (home use must equal solar + Powerwall + grid within 150 W), which happens when the internet connection is flaky. The charger reports its status, current setting, and actual draw whenever they change.

### When the car is allowed to charge

- Auto mode must be on (switch at the top of the dashboard).
- The Powerwall must be at or above the threshold set on the dashboard (default 80%). Below that, solar goes to the Powerwall first, since the house needs it at night.
- The car stops if the Powerwall drops 2% below the threshold.
- While the car charges, the Powerwall is held at 95%, not 100%. That leaves room so late-day sun can still be stored. If it is above 95%, the car is allowed to draw it down slowly (up to 800 W).

### Choosing the current

From each Tesla reading, the program works out how much power the car could use: what the car is drawing now, plus whatever is going into the Powerwall (or minus whatever is coming out of it or from the grid).

Readings jump around when appliances turn on and off or clouds pass, so the program does not react to single readings. It takes the **median** of the last few minutes of readings (the "Response time" setting: 3, 5, or 10 minutes, default 5). A median ignores anything that lasts less than about half that window, like a microwave, a kettle, or a short cloud. It also:

- skips Tesla readings that are exact repeats of the last one (Tesla's cloud sometimes returns the same data twice)
- ignores readings for 45 seconds after each change, since the car takes time to ramp and Tesla's numbers lag behind

The ideal current is that median power divided by the line voltage, limited to the max current setting (default 32 A). The charger only takes whole amps, so if the ideal is 14.4 A, the program switches between 14 and 15 A so the average comes out to about 14.4 A. It changes the current at most once a minute.

### Starting and stopping

- **Starting when the Powerwall is still charging:** the car starts once the median shows at least 6 A worth of spare power (6 A is the lowest current the car accepts).
- **Starting when the Powerwall is full:** extra solar is being thrown away and no sensor shows how much. So the program starts the car at the max current. The solar inverter then produces as much as it can, the Powerwall covers the rest, and the size of that Powerwall discharge shows how much spare solar there really is. About a minute after starting, the current is set to match in one step.
- **Stopping:** only after the median has been below 6 A worth of spare power for 5 minutes in a row. A cloud or appliance lasting a few minutes will not stop the car; the Powerwall covers the gap.
- After starting, the car keeps charging at least 5 minutes. After stopping, it stays off at least 5 minutes. This protects the charger's relay from clicking on and off.
- If there has been no good Tesla reading for 3 minutes, charging stops as a safety measure.

### Manual control (EV override)

Any manual change, from the dashboard's Manual override section or from the EVIQO phone app, pauses auto mode until the car is unplugged or someone taps "Resume auto." The manual current buttons only work while the car is charging; to change the current, start charging first.

## The dashboard

- **Auto**: on/off switch and what auto mode is doing right now
- **Home energy**: solar, home use, Powerwall, grid
- **Charger**: status, current, voltage, this session's energy
- **History**: pick a day, then Plot (interactive charts, with a smoothing slider) or Download (CSV)
- **Manual override**: current −/+ and presets, start/stop
- **Settings**: Powerwall threshold, max current, response time
- **Activity**: recent events

Each day's readings are saved to `logs/YYYY-MM-DD.csv` and kept for 30 days.

## Files

| File | What it does |
|---|---|
| `app.py` | Main program: reads Tesla, talks to the charger, runs the controller, logs, serves the dashboard |
| `controller.py` | Auto-mode logic described above. The tuning numbers are at the top of the file |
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
