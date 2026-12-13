# Solar EV charging

Charges the Chevy Bolt from solar power that would otherwise be wasted. It runs 24/7 on an Android tablet at home and has a dashboard you can open from any phone or computer on the home Wi-Fi.

## Why

The house has solar panels and a Tesla Powerwall 3. Grid export is turned off, so once the Powerwall is full, any extra solar is thrown away (curtailed). This program watches the solar and the Powerwall and adjusts the car's charging current so the car uses that extra solar, without draining the Powerwall or pulling from the grid.

## Hardware and accounts

- Tesla solar + Powerwall 3, read through Tesla's cloud with the `pypowerwall` library
- EVIQO Level 2 charger, controlled through EVIQO's cloud (the same connection the EVIQO phone app uses)
- Android tablet running Termux (a Linux environment), always plugged in

Neither connection is an official public API. Tesla's is the unofficial Owner API that the Tesla app uses. EVIQO's protocol is undocumented; `eviqo_client.py` is a Python version of the open-source TypeScript client [tsightler/eviqo](https://github.com/tsightler/eviqo). Either company could change things and break this.

## How it works

Every 20 seconds the program reads solar, home use, Powerwall power and charge %, and grid power from Tesla. The charger reports its status, current setting, and actual draw whenever they change.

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
- If Tesla data is more than 3 minutes old, charging stops as a safety measure.

### Manual control (EV override)

Any manual change, from the dashboard's Manual override section or from the EVIQO phone app, pauses auto mode until the car is unplugged or someone taps "Resume auto." The manual current buttons only work while the car is charging; to change the current, start charging first.

## The dashboard

Open `http://<tablet IP>:8080` on the home Wi-Fi (currently http://192.168.1.28:8080). Sections:

- **Auto**: on/off switch and what auto mode is doing right now
- **Home energy**: solar, home use, Powerwall, grid
- **Charger**: status, current, voltage, this session's energy
- **History**: pick a day, then Plot (interactive charts) or Download (CSV)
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
| `run.sh` | Runs `app.py` and restarts it 10 s after any crash |
| `start-solar` | Boot script: keeps the tablet awake, starts SSH, starts `run.sh` in a tmux session |
| `config.example.json` | Template for `config.json` (logins) |
| `requirements.txt` | Python packages |

Not in the repo on purpose: `config.json` (passwords), `.pypowerwall.auth` and `.pypowerwall.site` (Tesla login tokens), `settings.json` (dashboard settings), `logs/`.

## Setup on a new device

1. Install the Termux, Termux:Boot apps (from F-Droid, not the Play Store), then in Termux:
   `pkg install python openssh tmux git`
2. Copy this folder to `~/solar-ev` and run `pip install -r requirements.txt`.
3. Copy `config.example.json` to `config.json` and fill in the Tesla email and EVIQO email/password.
4. Tesla login: generate tokens with [tesla_auth](https://github.com/adriankumpf/tesla_auth), then run `python -m pypowerwall setup -headless` in `~/solar-ev` and paste them in. pypowerwall refreshes them automatically after that. Do the login on the device that will run the program; don't copy `.pypowerwall.auth` from another computer.
5. Boot script: `mkdir -p ~/.termux/boot && cp start-solar ~/.termux/boot/ && chmod +x ~/.termux/boot/start-solar run.sh`
6. In Android settings, set Termux and Termux:Boot battery usage to Unrestricted, then open Termux:Boot once.

**Only run the program on one device at a time.** Two copies would fight over the charger.

## Running it

From another computer: `ssh -p 8022 u0_a246@192.168.1.28`

Shortcuts set up on the tablet:

- `solar-log`: watch the live output (detach with Ctrl+B then D, which leaves it running)
- `solar-stop` / `solar-start`: stop or start the program

To update the code, copy the changed files from a computer, then restart:

```
scp -P 8022 app.py controller.py dashboard.html plot.html u0_a246@192.168.1.28:solar-ev/
```
then `solar-stop` and `solar-start` over SSH.

Don't tap "Exit" on the Termux notification; that kills the program.
