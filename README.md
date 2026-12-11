# Kitchen Companion

A fridge dashboard that gives an old tablet a second life. A Raspberry Pi
(or any always-on Linux box on your home network) serves one web page; the
tablet on the fridge is just a display. It shows your lists, calendar,
weather, a photo frame, and optionally your thermostat — and you mostly
talk to it.


![Kitchen Companion dashboard in demo mode](docs/screenshot%20(1).png)

*Screenshot is the built-in demo mode (`?demo=1`) with sample data and
stock photos, so nothing personal is in it.*

> **Setting this up with an AI agent?** Point your agent at
> [AGENTS.md](AGENTS.md) — it is a setup guide written for agents, with an
> interview checklist, exact secret-file handling, and verification steps.

## Features

- **Lists** — grocery and household lists. Tap the mic and say "add milk
  and eggs to groceries"; multi-step commands in one sentence work.
  Destructive actions (delete/clear a list) ask for confirmation on screen.
- **Calendar** — read your calendar from its secret iCal URL. Optional
  Google Calendar write side: add/move/cancel events by voice, always with
  an on-screen confirmation first.
- **Weather** — current conditions and hourly forecast from the US
  National Weather Service (no API key). Fahrenheit/Celsius toggle.
- **Photo frame** — rotates images from `app/photos/`. Ships with a script to download stock
  images; drop in your own.
- **Recipes** — tell it what ingredients you have; it suggests real dishes
  (never invented ones) for your dietary preference (`KC_DIET`), shows the
  full recipe, and can add missing ingredients to a list.
- **Thermostat (optional)** — if you have a HomeKit thermostat, the Pi
  pairs with it locally (no cloud) and the dashboard shows indoor
  temperature and lets you set mode/setpoint by tap or voice.
- **Send lists to WhatsApp (optional, off by default)** — the dashboard
  can queue a list for WhatsApp. Actually sending needs your own agent or
  hook watching the outbox (see AGENTS.md); nothing is sent by this code.
- **Demo mode** — open `https://<pi-address>:8443/?demo=1` for a clean
  showcase version with stock photos and sample data. Handy for
  screenshots. Your real data is untouched.

Voice and recipes use Google's Gemini API (a Flash-Lite model by default):
the tablet records audio, the Pi sends it to Gemini for transcription and
interpretation into a structured action, and the Pi applies it. The core
dashboard (lists, calendar, weather, photos, thermostat) does not depend
on the AI and keeps working if the API is down or unconfigured.

## Hardware

- A Raspberry Pi (a Pi 3 is plenty) or any always-on Linux machine on your
  home network, with Python 3.9+.
- A tablet or old phone for the fridge. The original runs on a 2013 iPad
  Air stuck on iOS 12; anything with a modern-ish browser works better.
  A Meta Portal works too (see below) — the layout is responsive:
  full three-column dashboard at 1024px wide and up (Portal's 1280x800
  included), a compact landscape layout below that, and a stacked,
  scrolling layout in portrait.
- Optional: a HomeKit-compatible thermostat on the same network.
- A free Gemini API key from Google AI Studio (for voice/recipes).
- Internet access from the Pi (Gemini, weather, calendar feed).

## Quick start

```sh
git clone <this-repo> kitchen-companion
cd kitchen-companion
cp config.example.env config.env   # edit: location, timezone, diet
mkdir -p ~/.config/kitchen-companion

# 1. Self-signed TLS cert (the mic requires HTTPS)
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout ~/.config/kitchen-companion/server.key \
  -out    ~/.config/kitchen-companion/server.crt \
  -subj /CN=kitchen-companion

# 2. Gemini key (file, never committed)
printf '%s' 'YOUR_GEMINI_API_KEY' > ~/.config/kitchen-companion/gemini-key
chmod 600 ~/.config/kitchen-companion/gemini-key

# 3. Run
./run.sh
```

Then open `https://<pi-address>:8443/` on the tablet. The browser will
warn about the self-signed certificate — that is expected; tap through it
once. On iOS, use **Safari** (see limitations below).

For a permanent install, run it under systemd, or with cron `@reboot`
plus a watchdog. The server stores everything in SQLite at
`app/data/kitchen.db` (created on first run).

### Calendar (read)

Save your calendar's secret iCal URL to
`~/.config/kitchen-companion/our-calendar-ical.url` and `chmod 600` it.
For Google Calendar: Settings → your calendar → "Secret address in iCal
format". Treat that URL like a password. Without it, the calendar tile
shows "Calendar not connected yet" and everything else works.

### Calendar (write, optional, Google only)

Create an OAuth client (Desktop app) in Google Cloud Console, save its
JSON as `~/.config/kitchen-companion/google-client.json`, then run
`python3 app/google_auth.py` on the Pi and follow the sign-in flow. The
token is saved next to it with mode 600.

### Thermostat (optional, HomeKit)

```sh
python3 -m venv app/hkvenv
app/hkvenv/bin/pip install -r requirements.txt
app/hkvenv/bin/python tools/hk_pair.py   # interactive; see AGENTS.md
```

Do **not** use `aiohomekitctl pair` — in aiohomekit 4.0.1 it prints
success but saves an empty pairing file, orphaning the pairing.
`tools/hk_pair.py` exists because of that bug. The setup code is shown on
the thermostat display and typed at the Pi terminal only.

### Meta Portal as the display

The dashboard is just a web page served by the Pi, so on a Portal it runs
in a browser or a WebView wrapper app pointing at
`https://<pi-address>:8443/`. Portals do not have a general-purpose
browser you can just open, so the usual route is sideloading a small
WebView wrapper APK over ADB (enable USB debugging in the Portal's
settings, connect from a computer with Android SDK Platform-Tools, and
install the APK). The wrapper only needs to load the Pi URL fullscreen
and keep the screen awake.

Two caveats:

- **Microphone permission in the WebView is the main one.** Voice input
  needs the wrapper to grant the web page mic access (Android
  `RECORD_AUDIO` permission plus WebView permission handling). If the
  wrapper does not forward it, everything else still works and only
  voice is dead — test the mic button early.
- **The self-signed certificate warning is expected.** The wrapper must
  either let you tap through it once or be configured to trust the Pi's
  cert. Plain HTTP is not a workaround: browsers only allow microphone
  access on secure origins.

### Photos

Run `scripts/fetch-stock-photos.sh` once to download stock images into
`app/photos/` and `app/demo-photos/`, or replace them with your own (jpg/png/webp).
They rotate every few seconds; tap to advance. `app/demo-photos/` holds
the stock set used by demo mode — leave those alone.

## Configuration

All settings are environment variables; `run.sh` loads `config.env` if
present. See `config.example.env` for the annotated list.

| Variable | Default | What it does |
|---|---|---|
| `KC_PORT` | `8443` | HTTPS port |
| `KC_CONFIG_DIR` | `~/.config/kitchen-companion` | Where secret/config files live |
| `KC_CERT` / `KC_KEY` | `$KC_CONFIG_DIR/server.crt` / `.key` | TLS cert and key |
| `GEMINI_API_KEY` | *(unset)* | Gemini key; if unset, read from `$KC_CONFIG_DIR/gemini-key` |
| `KC_MODEL` | `gemini-3.5-flash-lite` | Gemini model for voice/recipes |
| `KC_DAILY_LIMIT` | `300` | Max AI calls per day (cost guardrail) |
| `KC_DIET` | `vegetarian` | Dietary preference for recipe prompts (vegan, gluten-free, omnivore, …) |
| `KC_LAT` / `KC_LON` | New York | Weather location (US only, see below) |
| `KC_CITY` | `New York` | City label shown on the weather tile |
| `KC_TIMEZONE` | `America/New_York` | IANA timezone for calendar writes |
| `KC_HK_PYTHON` | `app/hkvenv/bin/python` if present | Python with aiohomekit, for thermostat support |

## Privacy notes

- Everything runs on your home network. The dashboard is served by your
  Pi; there is no account and no cloud component of this project.
- The exceptions are the services you configure: voice audio and recipe
  prompts go to Google's Gemini API; weather comes from weather.gov;
  the calendar feed is fetched from your calendar provider.
- Secrets live as files in `~/.config/kitchen-companion/` (mode 600) or
  in the gitignored `config.env`. Nothing secret belongs in the repo.
  The `.gitignore` covers the known secret filenames, but check
  `git status` before your first push anyway — especially if you added
  personal photos to `app/photos/`.
- The server has no login. Anyone on your home network who can reach the
  Pi can open the dashboard and change lists/thermostat. Do not port-
  forward it to the internet.

## Known limitations

- **iOS 12 microphone:** home-screen ("standalone") web apps on iOS 12
  cannot use the microphone at all (WebKit bug, fixed in iOS 13.4). On an
  iOS 12 iPad, run the dashboard in Safari; it keeps one mic stream alive
  per page load so permission is asked once. Newer iPads are fine either
  way.
- **Weather is US-only:** it uses the National Weather Service API, which
  covers the US and territories. Outside the US the weather tile will be
  blank/unavailable; everything else works.
- **Thermostat is optional** and HomeKit-only. Some thermostats expose
  only Off/Heat/Cool over HomeKit (no Auto) and may ignore setpoint
  writes while Off; the dashboard handles both.
- **WhatsApp sending is not built in.** The dashboard queues messages in
  an outbox table; an external agent/hook of yours must pick them up,
  get your approval, send, and ack. Off unless you build that half.
- Recipe suggestions are AI-generated from real-dish prompts; treat
  quantities like any recipe from the internet and sanity-check them.

## Layout

```
app/server.py        stdlib-only server (lists, calendar, weather, AI)
app/static/index.html  the whole dashboard page (incl. ?demo=1 mode)
app/google_auth.py   one-time Google OAuth for calendar writes
app/hk_state.py      one-shot HomeKit thermostat bridge
app/hk_daemon.py     persistent HomeKit session for live thermostat sync
app/photos/          photo frame images (stock; replace with yours)
app/demo-photos/     stock images for demo mode
tools/hk_pair.py     HomeKit pairing that actually saves the pairing
run.sh               start the server (loads config.env)
AGENTS.md            setup guide written for AI agents
```

## License

MIT. See [LICENSE](LICENSE).
