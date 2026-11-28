# Bosch Dishwasher Auto Delay Start

**Turn it on, close the door, walk away.** Your Bosch dishwasher starts later on its own, at whatever time you pick. No app needed.

On many Bosch dishwashers in the US, the only way to delay the start is the Home Connect phone app. That means opening the app and tapping through it every single night, which gets old fast. And when your partner, your parents or the kids load the dishwasher too, they all need the app and have to remember to use it.

This little program fixes that. It runs on a computer at home and watches your dishwasher through Bosch's own Home Connect service. Here's how everyone in the house uses it:

| You do this | The dishwasher does this |
|---|---|
| Turn it on and close the door | Waits and starts at **your start time** |
| Turn it on, press **Start**, close the door | Runs **right away**, like normal |
| Close the door without turning it on | Nothing |

You pick the start time during setup. We use **12:00 AM**, so that's the default, but 10 PM, 2 AM or anything else works. Loads started between your start time and 6 AM run right away instead of waiting a whole day (you can change the 6 AM cutoff in `config.json`).

> We built this for our own house, and it runs our dishwasher every night. It's a free, unofficial side project, not made by or connected to Bosch.

## What you need

- **A Bosch dishwasher connected to Home Connect** (it's on Wi-Fi and shows up in the Home Connect app). We use a Bosch SHP65DC5N. Other Home Connect dishwashers should work too, though we haven't tried them.
- **Remote Start set to "permanently on"** in the dishwasher's settings in the Home Connect app. Without it, Bosch won't let anything start the dishwasher remotely.
- **A computer at home that stays on**: a Mac, a Windows PC, or a Raspberry Pi. It has to stay awake, because the dishwasher turns itself off after 10 minutes and the program needs to catch it before then. Don't have one? See [No always-on computer?](docs/no-always-on-computer.md). (We run it on a Mac. The Windows and Raspberry Pi setup is written but we haven't tried it yet, so you may need to adjust it.)
- **About 15 minutes**, once.

## Easiest setup: ask your AI agent

If you use an AI coding agent (Claude Code, Codex, Cursor and similar), point it at this repo and say:

> Set up the Bosch dishwasher auto delay start on this computer.

It follows [AGENTS.md](AGENTS.md) and walks you through the two parts only you can do: making a free Bosch developer account and signing in.

## Setup by hand

**1. Install uv** (a small tool that runs the program; it also installs Python if needed).

Mac or Linux, in Terminal:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Windows, in PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Then close and reopen the window.

**2. Download this project.** Click the green **Code** button on this page → **Download ZIP**, then unzip it somewhere you'll keep it, like your Documents folder.

**3. Make a free Bosch developer account.** It's what lets the program talk to your dishwasher. Each household makes its own, so nobody else ever has access to your dishwasher.

1. Go to [developer.home-connect.com](https://developer.home-connect.com/), click **Sign up**, and confirm your email.
2. Go to **Applications** → **Register Application** and fill in:
   - **Application ID:** anything, like `dishwasher-delay`
   - **OAuth Flow:** `Device Flow`
   - **Home Connect User Account for Testing:** the email you use in the Home Connect app
   - **Success Redirect:** leave it blank
   - Leave the boxes under Advanced unchecked
3. Click **Save**. Keep the page with your **Client ID** and **Client Secret** open.

**4. Run setup.** Open Terminal (Mac) or PowerShell (Windows) in the project folder and run:

```bash
uv run dishwasher_delay.py setup
```

Paste your Client ID and Client Secret when it asks. It then gives you a Bosch link: open it, sign in with your **Home Connect app** account, and approve. Setup finds your dishwasher, asks what time you'd like it to start (press Enter for 12:00 AM), and offers to start the program automatically whenever the computer turns on. Say yes.

**5. Keep the computer awake.** Set it to never sleep. On a Mac: System Settings → Energy (or Battery → Options on a laptop) → turn on "Prevent automatic sleeping". A laptop also needs to stay plugged in with the lid open. On Windows: Settings → System → Power → set Sleep to "Never".

That's it. Next time someone turns on the dishwasher and closes the door, it'll start at your chosen time.

## Everyday stuff

- **Check it's working:** `uv run dishwasher_delay.py status`
- **Try it right now** (sets the delay without waiting for the door): `uv run dishwasher_delay.py test`
- **Get a phone alert each time it's scheduled:** install the free [ntfy](https://ntfy.sh) app, pick a topic name, and enter it when setup asks. Run setup again anytime to add or change it.
- **Change the start time:** run setup again.
- **Stop it for good:** `uv run dishwasher_delay.py uninstall`

## Good to know

- **It always uses the Auto cycle.** Bosch doesn't let outside programs start Favorites, and some cycles (like Intensive) can't be started remotely at all, so those fall back to Auto. Buttons you pressed on the panel, like Extra Dry, may not carry over.
- **Opening the door during the wait is fine.** The delayed start stays set.
- **If you see a message to sign in again,** run `uv run dishwasher_delay.py setup` again. Bosch's sign-in normally renews itself every day without you doing anything.
- **Your sign-in stays on your computer.** The program only talks to Bosch's Home Connect service (and ntfy, if you turn it on).
- **Bosch limits each account to 1,000 requests a day.** The program uses a few dozen at most.

## Make it yours

We're sharing this as a starting point, not a maintained product, so we won't be fixing bugs or adding features. Copy it, change it, and make it fit your house. If something doesn't work, an AI agent pointed at this repo can usually sort it out with you.

MIT licensed. See [LICENSE](LICENSE).
