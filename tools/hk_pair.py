"""Pair the Pi with the T6 Pro over HomeKit and SAVE the pairing correctly.

Two aiohomekit 4.0.1 traps this script works around:
1. `aiohomekitctl pair` prints "Pairing ... was established" but writes an
   empty {} file: finish_pairing() registers the pairing in
   controller.pairings while Controller.save_data() only serializes
   controller.aliases. The keys die with the process and the thermostat is
   left with an orphaned pairing. This script writes the pairing file
   itself, in load_data()'s format, and verifies the round trip.
2. Controller.async_discover() yields nothing on a fresh controller (it
   only surfaces already-known devices). So the thermostat's current
   HomeKit device ID is found with a plain zeroconf browse first (the ID
   changes on every HomeKit reset), then controller.async_find(id) does
   the real search, which does work.

Run interactively on the Pi. The code shown on the thermostat display is
typed at the Pi terminal only; it never leaves the Pi.
"""
import asyncio
import json
import os
import pathlib
import re
import sys
import time

from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

from aiohomekit import hkjson
from aiohomekit.characteristic_cache import CharacteristicCacheFile
from aiohomekit.controller import Controller
from aiohomekit.zeroconf import ZeroconfServiceListener

ALIAS = "thermostat"
PAIRING_FILE = pathlib.Path.home() / ".config" / "kitchen-companion" / "homekit.json"


def scan_for_tstat(seconds: int = 12):
    """Plain zeroconf browse for an unpaired Tstat. Returns (name, device_id)."""
    found = {}

    class Listener(ServiceListener):
        def add_service(self, zc, type_, name):
            if not name.startswith("Tstat"):
                return
            info = zc.get_service_info(type_, name, timeout=3000)
            if not info:
                return
            props = {}
            for k, v in info.properties.items():
                key = k.decode() if isinstance(k, bytes) else k
                val = v.decode(errors="replace") if isinstance(v, bytes) else v
                props[key] = val
            sf = props.get("sf")
            if sf is not None and int(sf) % 2 == 1 and props.get("id"):
                found["name"] = name
                found["id"] = props["id"]

        def update_service(self, zc, type_, name):
            pass

        def remove_service(self, zc, type_, name):
            pass

    zc = Zeroconf()
    ServiceBrowser(zc, "_hap._tcp.local.", Listener())
    deadline = time.time() + seconds
    while time.time() < deadline and "id" not in found:
        time.sleep(0.25)
    zc.close()
    if "id" in found:
        return found["name"], found["id"]
    return None, None


def read_pin() -> str:
    while True:
        raw = input("Enter the code shown on the thermostat (XXX-XX-XXX): ").strip()
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 8:
            return f"{digits[0:3]}-{digits[3:5]}-{digits[5:8]}"
        print("That is not 8 digits. The thermostat shows 8 digits; try again.")


async def pair_flow(device_id: str) -> int:
    charmap_path = PAIRING_FILE.parent / "charmap.json"
    zeroconf = AsyncZeroconf()
    controller = Controller(
        async_zeroconf_instance=zeroconf,
        char_cache=CharacteristicCacheFile(charmap_path),
    )
    async with zeroconf:
        listener = ZeroconfServiceListener()
        browser = AsyncServiceBrowser(
            zeroconf.zeroconf,
            ["_hap._tcp.local.", "_hap._udp.local."],
            listener=listener,
        )
        async with controller:
            print(f"Finding device {device_id} ...")
            discovery = await controller.async_find(device_id, timeout=30)
            print("Starting pairing. Look at the thermostat display now: it will show a code.")
            finish_pairing = await discovery.async_start_pairing(ALIAS)
            pin = read_pin()
            pairing = await finish_pairing(pin)

            data = {ALIAS: dict(pairing.pairing_data)}
            PAIRING_FILE.write_text(hkjson.dumps(data))
            os.chmod(PAIRING_FILE, 0o600)
            print(f"Saved pairing to {PAIRING_FILE} ({PAIRING_FILE.stat().st_size} bytes).")
        await browser.async_cancel()

    check = Controller(
        async_zeroconf_instance=AsyncZeroconf(),
        char_cache=CharacteristicCacheFile(charmap_path),
    )
    check.load_data(str(PAIRING_FILE))
    if ALIAS in check.aliases:
        print(f'Verified: "{ALIAS}" loads back from the saved file. Pairing complete.')
        return 0
    print("Verification FAILED: the saved file did not load back. Tell Charlie.")
    return 1


def main() -> int:
    PAIRING_FILE.parent.mkdir(parents=True, exist_ok=True)
    if PAIRING_FILE.exists():
        try:
            existing = json.loads(PAIRING_FILE.read_text())
        except Exception:
            existing = {}
        if ALIAS in existing:
            print(f'"{ALIAS}" is already paired and saved in {PAIRING_FILE}. Nothing to do.')
            return 0

    print("Scanning for the thermostat (up to 12 seconds)...")
    name, device_id = scan_for_tstat()
    if not device_id:
        print(
            "Thermostat not found advertising as unpaired. "
            "Do Menu > Reset > HomeKit on the thermostat, then run this again right away."
        )
        return 1
    print(f"Found: {name} (device id {device_id})")
    return asyncio.run(pair_flow(device_id))


if __name__ == "__main__":
    sys.exit(main())
