# read_powerwall.py
# Step 1 of the solar EV charging project: print live Powerwall numbers every 30 s.
#
# Before running this, do the one-time Tesla login in this same folder:
#   python3 -m pypowerwall setup
#
# Stop the script with Ctrl+C.

import time
import pypowerwall

EMAIL = "benny.winefeld@gmail.com"   # <-- change to your Tesla account email
POLL_SECONDS = 30           # don't go much faster; Tesla rate-limits the cloud API

pw = pypowerwall.Powerwall(host="", email=EMAIL, cloudmode=True)


def fmt(value, unit, width=6, decimals=0):
    """Format a number, or show '--' if the read failed (None)."""
    if value is None:
        return "--".rjust(width) + " " + unit
    return f"{value:{width}.{decimals}f} {unit}"


print("Reading Powerwall every", POLL_SECONDS, "seconds. Ctrl+C to stop.\n")
print("Signs: batt + = discharging, - = charging | grid + = importing, - = exporting\n")

while True:
    try:
        solar = pw.solar()           # W, solar production
        home = pw.home()             # W, whole-house load (includes the EV charger)
        batt = pw.battery()          # W, + discharging / - charging
        grid = pw.grid()             # W, + importing / - exporting
        level = pw.level(scale=True) # %, matches the number in the Tesla app

        print(
            time.strftime("%H:%M:%S"),
            "| solar", fmt(solar, "W"),
            "| home", fmt(home, "W"),
            "| batt", fmt(batt, "W"),
            "| grid", fmt(grid, "W"),
            "| level", fmt(level, "%", width=5, decimals=1),
        )
    except Exception as e:
        # Network blips happen; print the error and keep going
        print(time.strftime("%H:%M:%S"), "| read failed:", e)

    time.sleep(POLL_SECONDS)
