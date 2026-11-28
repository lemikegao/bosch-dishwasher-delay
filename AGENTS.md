# Setting this up for someone (instructions for AI agents)

You're helping a person set up `dishwasher_delay.py` so their Bosch dishwasher starts at a set time (12:00 AM unless they pick another) whenever someone turns it on and closes the door. The person is probably not technical. Keep each message short, do the typing for them, and tell them exactly what to click.

## What only the person can do

- Create the Bosch developer account and register the application (accounts, emails and terms are theirs).
- Type the Client Secret, and sign in to Home Connect on Bosch's page. Never ask them to paste the secret into chat. `setup` asks for it in their terminal.
- Change settings in the Home Connect app on their phone.

Everything else (installing uv, downloading the repo, running commands, checking status) you can do.

## Steps

1. **Check the dishwasher qualifies.** Ask: is it a Bosch (or other Home Connect) dishwasher that shows up in the Home Connect app? Is Remote Start set to "permanently on" in that app? If Remote Start isn't permanent, walk them through turning it on.
2. **Check this computer can stay on.** It must stay awake around the clock: the dishwasher turns itself off after 10 idle minutes, so the program has to be running when the door closes. If this computer sleeps or travels (like a laptop that leaves the house), say so and point them to [docs/no-always-on-computer.md](docs/no-always-on-computer.md).
3. **Install uv** if `uv --version` fails (commands in [README.md](README.md), step 1).
4. **Walk them through the Bosch developer account** (README step 3). Give them one sub-step at a time and wait for "done". They need the Client ID and Client Secret page open at the end.
5. **Run setup in a terminal they can type in:** `uv run dishwasher_delay.py setup`. If your tool can't hand them an interactive terminal, give them the exact command to run themselves. Setup asks for the Client ID and Secret, prints a Bosch sign-in link (they open it and approve), finds the dishwasher, asks for a start time and an optional ntfy topic, then offers to install the background service. Recommend yes.
6. **Keep the computer awake.** Help them turn off sleep (README step 5).
7. **Confirm it works:** `uv run dishwasher_delay.py status` should say signed in and show a recent stream time. Optionally run `uv run dishwasher_delay.py test --dry-run` to show what it would send.
8. **Tell them how the household uses it** with the three-row table at the top of the README, in your own words.

## If something goes wrong

- **Logs** are in the data folder: macOS `~/Library/Application Support/bosch-dishwasher-delay/`, Windows `%APPDATA%\bosch-dishwasher-delay\`, Linux `~/.config/bosch-dishwasher-delay/`. Read `dishwasher-delay.log`. Never print `tokens.json` or the client secret.
- **"Remote start is off"**: Remote Start isn't permanently on in the app.
- **"Sign-in lost"**: run `setup` again.
- **409 errors** in the log: the program or an option isn't startable remotely. The script already falls back to Auto and drops unsupported options. Check the log line that lists the options the program accepts.
- **Rate limits:** Bosch allows 1,000 requests a day per account and blocks for 10 minutes after 10 errors in a row. Don't loop `test` or `status`.

## Changing the code

`dishwasher_delay.py` is a single file with no dependencies beyond Python's standard library. Recorded dishwasher event streams in `tests/fixtures/` replay with a fake clock: `uv run dishwasher_delay.py replay tests/fixtures/<file>.sse`. Run `python3 -m unittest discover tests` before proposing changes.
