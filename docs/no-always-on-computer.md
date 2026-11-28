# No always-on computer?

The program needs to be running when someone closes the dishwasher door. That's because the dishwasher turns itself off after 10 minutes of no button presses (Bosch doesn't let you turn this off). So something has to notice within a few minutes.

Here are other ways to do that, from easiest to most hands-on.

## 1. A small Raspberry Pi (recommended)

A Raspberry Pi is a tiny, cheap computer that uses about as much power as a phone charger. Plug it in somewhere near your Wi-Fi router, and it runs this program exactly like a Mac or PC would (the Linux steps in the README). Once set up, you can forget about it.

An old laptop that never leaves the house works too. Keep it plugged in with the lid open, and turn off sleep.

## 2. Home Assistant

If you already run [Home Assistant](https://www.home-assistant.io/), its Home Connect integration can see your dishwasher's door and power state. You may be able to build the same rule as an automation there. We haven't tried this ourselves.

## 3. A free cloud service (not tested)

> **Heads up:** we haven't run this one. We use the home version. If you build it, please share how it went in an [issue](../../../issues).

Cloud services like Cloudflare Workers can run a small job every few minutes on a free plan, so nothing at home has to stay on. Check the current free-plan limits before you start.

It works a little differently from the home version. A cloud job can't keep a live connection to Bosch open, so it checks in every 2 to 3 minutes instead of hearing about the door instantly. That's still fast enough to beat the 10-minute auto-off. Checking every 3 minutes uses about 480 of Bosch's 1,000 daily requests.

If you'd like an AI agent to build it, give it this repo and these rules:

- **Every 2-3 minutes,** read the dishwasher's status (`GET /api/homeappliances/{haId}/status` and `/settings`).
- **If it's on, the door is closed, it's Ready (not running or already delayed), and Remote Start is allowed on two checks in a row,** send the delayed start: `PUT /api/homeappliances/{haId}/programs/active` with the program and `BSH.Common.Option.StartInRelative` set to the seconds until midnight (or 0 between midnight and 6 AM). Two checks in a row gives someone time to press Start themselves.
- **Reuse the program rules in `dishwasher_delay.py`:** Favorites can't be started (use their base program), fall back to Auto (`Dishcare.Dishwasher.Program.Auto2`) when a program isn't remotely startable, and drop options the program doesn't accept.
- **Store the Home Connect tokens** in the service's storage (like Cloudflare KV), and refresh the access token before it expires (it lasts 24 hours).
- **Sign in once** with Bosch's device flow, the same way `setup` does.
