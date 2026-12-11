# Kitchen Companion — setup guide for AI agents

You are an AI agent. Your human gave you this repo and wants the Kitchen
Companion fridge dashboard running in their home. This file tells you how
to set it up for them. The human-facing overview is in
[README.md](README.md); read it first for what the thing is.

Work in this order: interview, place secrets safely, configure, install,
run, verify tile by tile, then hand over. Do not skip the interview —
half the configuration comes from it, and guessing wrong (timezone,
location, diet) produces a dashboard that looks broken.

## 1. Interview the human first

Ask these before touching anything. One round of questions is fine; do
not interrogate.

1. **Display device:** What tablet/phone will show the dashboard, and what
   OS version? (This decides the microphone story: iOS 12 home-screen web
   apps cannot use the mic at all — on iOS 12 the dashboard must run in
   Safari. iOS 13.4+ and Android are fine either way. A Meta Portal also
   works: the layout is responsive — full dashboard at >=1024px wide
   including Portal's 1280x800, compact landscape below that, stacked
   scrolling layout in portrait — but see the Portal section below for
   the WebView microphone caveat before promising voice.)
2. **Server:** What will host it — Raspberry Pi (which model?), another
   Linux box, a NAS? Is it on the same home network as the display? Can
   you SSH into it, or are you running on it?
3. **Weather location:** City (and ideally lat/lon). Weather uses the US
   National Weather Service, so it only works for US locations. If they
   are outside the US, tell them the weather tile will stay blank and
   everything else still works; do not fake a location.
4. **Dietary preference:** vegetarian, vegan, gluten-free, omnivore,
   something else? This goes into the recipe prompts (`KC_DIET`).
5. **Calendar:** Do they want the calendar tile? Which provider? Read
   access needs a secret iCal URL (Google, iCloud, Outlook all offer
   one). Voice add/move/cancel additionally needs Google Calendar +
   OAuth. Read-only is a perfectly good v1.
6. **Thermostat:** Do they have a HomeKit-compatible thermostat they want
   on the dashboard? If not, skip all HomeKit steps — the tile simply
   shows unavailable and the rest is unaffected.
7. **WhatsApp:** Do they want "send list to WhatsApp"? That needs *you*
   (or another agent/hook of theirs) to watch the outbox, get approval,
   send, and ack. It is optional and off by default; only set it up if
   they ask and you actually have a WhatsApp sending route.
8. **Gemini API key:** Do they have one (free from Google AI Studio)?
   Voice and recipes need it. Without it the dashboard still runs —
   lists, calendar, weather, photos, thermostat all work; the mic and
   recipes will error politely.

Also confirm: the display and server are on the same LAN, and the human
knows the server's LAN address (or can reserve one in their router — a
DHCP reservation makes life much easier).

## 2. Secrets: never in chat, never in the repo

**Never ask the human to paste a secret into chat** — no API keys, no
iCal URLs, no OAuth tokens, no HomeKit setup codes. Instead, tell them
exactly which file to create on the server and let them place the secret
themselves (SSH, file manager, whatever they use). Then verify only that
the file exists, is non-empty, and has mode 600 — never print its
contents back, not even partially.

All secrets live in one directory, default
`~/.config/kitchen-companion/` (override with `KC_CONFIG_DIR`):

| File | What | How the human creates it |
|---|---|---|
| `gemini-key` | Gemini API key, one line | Paste key from Google AI Studio into the file |
| `our-calendar-ical.url` | Secret iCal URL, one line | Copy from calendar provider settings (e.g. Google Calendar → Settings → "Secret address in iCal format") |
| `google-client.json` | Google OAuth client (Desktop app) | Download from Google Cloud Console (only for calendar writes) |
| `google-token.json` | Created by `app/google_auth.py` | The human runs the sign-in; do not create by hand |
| `homekit.json` | HomeKit pairing keys | Created by `tools/hk_pair.py`; never edit by hand |
| `server.crt` / `server.key` | Self-signed TLS pair | You generate these (step 4); not secret from the human, but keep the key out of git |

After the human places each file:

```sh
chmod 600 ~/.config/kitchen-companion/gemini-key \
          ~/.config/kitchen-companion/our-calendar-ical.url
ls -l ~/.config/kitchen-companion/   # check names, sizes, modes only
```

`config.env` (step 3) is gitignored and may hold `GEMINI_API_KEY`, but
the key file is preferred. The repo's `.gitignore` covers the known
secret filenames; still, before any `git add`/push, run `git status` and
eyeball it. If the human added personal photos to `app/photos/`, warn
them those would be committed too unless they uncomment the
`app/photos/` line in `.gitignore`.

## 3. Configure

```sh
cp config.example.env config.env
```

Edit `config.env` from the interview answers:

- `KC_LAT`, `KC_LON`, `KC_CITY` — weather location.
- `KC_TIMEZONE` — IANA name, e.g. `America/Chicago`. Calendar writes use
  it; getting it wrong shifts voice-added events.
- `KC_DIET` — their dietary preference, one word or short phrase.
- `KC_PORT` — only if 8443 clashes with something.
- Leave `GEMINI_API_KEY` unset if using the key file (preferred).

## 4. TLS certificate

The microphone requires HTTPS, so the server needs a cert. If
`~/.config/kitchen-companion/server.crt` and `server.key` do not exist,
generate a self-signed pair:

```sh
mkdir -p ~/.config/kitchen-companion
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout ~/.config/kitchen-companion/server.key \
  -out    ~/.config/kitchen-companion/server.crt \
  -subj /CN=kitchen-companion
chmod 600 ~/.config/kitchen-companion/server.key
```

Tell the human the browser's certificate warning on first visit is
expected (self-signed) and to tap through it once. Do not try to get a
public CA cert for a LAN address, and do not suggest plain HTTP — the
mic will not work.

## 5. Install and run

The server is Python 3 standard library only. No pip install needed for
the core dashboard.

```sh
./run.sh
```

First run `scripts/fetch-stock-photos.sh` to download stock photos
(the repo is text-only; no image binaries are committed).
`run.sh` loads `config.env`, creates `app/data/` and `app/photos/`, and
starts `app/server.py`. It prints the listen address when up. If the TLS
files are missing it exits with the exact openssl command to run.

For an always-on install, set up whichever the human prefers:

- systemd service running `run.sh` with `Restart=on-failure`, or
- cron `@reboot` plus a periodic watchdog that restarts it if the port
  stops answering.

Either way, verify it survives a reboot if they care about that (they
will, the first time the Pi loses power).

## 6. Verify tile by tile

From the server itself (self-signed cert, hence `-k`):

```sh
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:8443/
curl -sk -o /dev/null -w '%{http_code}\n' 'https://127.0.0.1:8443/?demo=1'
curl -sk https://127.0.0.1:8443/api/state        # lists JSON, seeded "Groceries"
curl -sk https://127.0.0.1:8443/api/photos       # photo frame file list
curl -sk https://127.0.0.1:8443/api/weather      # ok:true + forecast (US only)
curl -sk https://127.0.0.1:8443/api/calendar     # configured:true/false
curl -sk https://127.0.0.1:8443/api/thermostat   # ok:true only if paired
curl -sk https://127.0.0.1:8443/api/health       # ok:true + model name
```

Expected states that are **not** failures:

- `/api/calendar` → `{"ok": true, "configured": false}` when no iCal URL
  file exists yet. The tile shows "Calendar not connected yet."
- `/api/thermostat` not ok when no thermostat is paired.
- Weather not ok outside the US.

Then have the human open `https://<server-lan-address>:8443/` on the
display device and check with their own eyes: lists, photo frame,
calendar, weather, clock. Test the mic with one real command ("add test
item to groceries"), then remove the test item. If they want a clean
screenshot to share, `?demo=1` is the showcase mode with stock photos
and sample data.

## 6b. Meta Portal as the display (if they chose one)

The dashboard is a web page served by the Pi; on a Portal it runs in a
browser/WebView wrapper app pointing at `https://<pi-address>:8443/`.
There is no general-purpose browser to just open, so expect to sideload
a small WebView wrapper APK over ADB: enable USB debugging in the
Portal's settings, connect from a computer with Android SDK
Platform-Tools, install the APK, and point it at the Pi URL fullscreen
with the screen kept awake.

- **Microphone permission in the WebView is the main caveat.** The
  wrapper must hold Android's `RECORD_AUDIO` permission and forward
  WebView permission requests to the page. If it does not, the
  dashboard still works and only voice is dead. Test the mic button as
  soon as the page loads; do not declare success on looks alone.
- **Self-signed cert warning is expected.** The wrapper must let the
  human tap through it once or trust the Pi's cert. Do not fall back to
  plain HTTP: mic access requires a secure origin.
- Layout needs no work: 1280x800 gets the full three-column dashboard,
  narrower landscape gets the compact layout, portrait stacks and
  scrolls.

## 7. Calendar write side (optional, Google only)

Only if they asked for voice add/move/cancel:

1. Human creates an OAuth client (Desktop app) in Google Cloud Console
   and saves the JSON as
   `~/.config/kitchen-companion/google-client.json` (chmod 600).
2. Human runs `python3 app/google_auth.py` on the server and completes
   the browser sign-in. It listens on `127.0.0.1:8765` for the redirect,
   so the browser must be on the server itself (or tunnel the port).
3. Token lands in `google-token.json` (mode 600). Voice calendar
   commands now return a proposal; nothing is written until the human
   confirms on the dashboard's confirmation card.

## 8. Thermostat (optional, HomeKit only)

Only if they have a HomeKit thermostat and want it on the dashboard:

```sh
python3 -m venv app/hkvenv
app/hkvenv/bin/pip install -r requirements.txt
app/hkvenv/bin/python tools/hk_pair.py
```

Rules that matter:

- **Never use `aiohomekitctl pair`.** In aiohomekit 4.0.1 it prints
  "Pairing was established" but saves an empty `{}` file, because
  `finish_pairing()` registers the pairing in `controller.pairings`
  while `save_data()` only serializes `controller.aliases`. The keys die
  with the process and the thermostat is left with an orphaned pairing.
  `tools/hk_pair.py` writes the pairing file itself and verifies the
  round trip. This is the single easiest way to waste an afternoon on
  this project; do not rediscover it.
- The setup code is generated fresh per pairing attempt and appears on
  the thermostat display only after pairing starts (a sticker/guide code
  may not work). The human types it at the server terminal only — never
  in chat, never through you.
- Each HomeKit reset regenerates the accessory's device ID;
  `hk_pair.py` discovers it fresh, so just re-run it after a reset.
- Pairing to the Pi does not disturb Google Home / the vendor app; those
  go through the vendor cloud, not the HomeKit slot.
- Some thermostats expose only Off/Heat/Cool over HomeKit (no Auto) and
  silently ignore setpoint writes while Off. The dashboard already
  handles both; do not "fix" it by adding an Auto chip.
- After pairing, restart the server and check `/api/thermostat`. The
  server supervises `app/hk_daemon.py` for live sync and falls back to
  the one-shot `app/hk_state.py` bridge.

If `app/hkvenv` does not exist, the server falls back to its own Python
for the HomeKit bridge (set `KC_HK_PYTHON` to override). Without
aiohomekit anywhere, the thermostat tile just shows unavailable.

## 9. WhatsApp (optional, off by default)

The dashboard's Send button composes the selected lists and queues them
in the `whatsapp_outbox` table. **This code never sends anything.** To
make the feature real, you (the agent) or a hook must:

1. Poll `GET /api/whatsapp/outbox` for pending items.
2. Show the exact text to the human and get their approval to send —
   every time, unless they have explicitly set a standing rule with you.
3. Send it via whatever WhatsApp route you have, to the human's own
   number (ask them; never guess or hardcode a number).
4. Ack with `POST /api/whatsapp/ack` `{"id": <id>, "status": "sent"}`
   (or `"cancelled"` if they decline).

If you have no WhatsApp sending route, say so plainly and leave the
feature off; the button queuing into the void helps no one.

## 10. Final verification checklist

Do not declare success until all of these are true:

- [ ] `curl -sk https://127.0.0.1:8443/` returns 200 on the server.
- [ ] Dashboard loads on the actual display device over the LAN.
- [ ] Lists tile shows the seeded Groceries list; adding an item by tap
      works.
- [ ] Photo frame is rotating (stock images until they add their own).
- [ ] Weather shows their city (or they accepted blank outside the US).
- [ ] Calendar shows their events, or "not connected" by their choice.
- [ ] One real voice command worked end to end (if Gemini key set up).
- [ ] Thermostat tile live (only if paired).
- [ ] Server restarts on boot (if they wanted always-on).
- [ ] `git status` in the repo shows no secrets, no personal photos, no
      `config.env`, no database.
- [ ] Human knows: the cert warning is expected, demo mode is
      `?demo=1`, and where their secret files live.

## Troubleshooting

- **Mic does nothing on a Meta Portal:** the WebView wrapper is not
  forwarding microphone permission (Android `RECORD_AUDIO` + WebView
  permission handling). Fix or replace the wrapper; the dashboard itself
  cannot grant itself mic access. Everything except voice keeps working.
- **Mic does nothing on an old iPad:** iOS 12 home-screen web apps cannot
  use the microphone (WebKit bug, fixed in iOS 13.4). Use Safari, not a
  home-screen icon. The page keeps one mic stream alive per load, so
  permission is asked once per page load — that part is normal.
- **Certificate warning:** expected with a self-signed cert. Tap through
  once per device. If it reappears constantly, the cert was regenerated;
  stop regenerating it.
- **Page loads but voice errors:** check the Gemini key file exists and
  is non-empty (size only, never contents), check `KC_MODEL` is a model
  their key can use, and check the daily limit (`KC_DAILY_LIMIT`).
- **Weather blank:** outside the US this is expected (NWS coverage).
  Inside the US, check `KC_LAT`/`KC_LON` are decimal degrees and the
  server has internet access.
- **Calendar "not connected":** the iCal URL file is missing or empty.
  If events are stale, the provider may have rotated the secret URL —
  have the human re-copy it into the file.
- **Calendar times shifted:** `KC_TIMEZONE` is wrong, or the server's
  own timezone is wrong. Fix both; the dashboard uses server-local time
  for display.
- **Thermostat unavailable after pairing:** check
  `~/.config/kitchen-companion/homekit.json` is non-empty (an empty `{}`
  means someone used `aiohomekitctl pair` — reset HomeKit on the
  thermostat and re-pair with `tools/hk_pair.py`), check
  `app/data/hk_daemon.log`, and confirm the thermostat and server are on
  the same LAN/VLAN (mDNS does not cross subnets).
- **Dashboard unreachable from the tablet but fine on the server:**
  same-network check first, then the server's LAN address (DHCP may have
  moved it — suggest a router reservation), then firewall rules on the
  server.
- **Photos not showing:** files must be in `app/photos/` with
  jpg/jpeg/png/webp/gif extensions; check `/api/photos` lists them.
