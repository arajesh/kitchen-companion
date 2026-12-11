#!/usr/bin/env python3
"""HomeKit thermostat bridge for the Kitchen Companion server.

Runs under the hkvenv python (aiohomekit lives there; the main server is
stdlib-only and shells out to this script).

Usage:
  hk_state.py get
  hk_state.py set [--target-c 22.0] [--mode off|heat|cool|auto]

Prints ONE JSON object on the last stdout line:
  {"ok": true, "current_c": 22.0, "target_c": 22.0,
   "mode": "off|heat|cool|auto", "active": "off|heat|cool",
   "display_units": "F"|"C"}
or {"ok": false, "error": "..."}.

Reads the pairing saved by hk_pair.py at
~/.config/kitchen-companion/homekit.json (alias "thermostat").
Characteristic iids are discovered from the accessory each run, never
hardcoded.
"""
import argparse
import asyncio
import json
import pathlib
import sys

from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

from aiohomekit.characteristic_cache import CharacteristicCacheFile
from aiohomekit.controller import Controller
from aiohomekit.zeroconf import ZeroconfServiceListener

ALIAS = "thermostat"
PAIRING_FILE = pathlib.Path.home() / ".config" / "kitchen-companion" / "homekit.json"

# HomeKit characteristic type prefixes
T_CURRENT_STATE = "0000000F"   # CurrentHeatingCoolingState
T_TARGET_STATE = "00000033"    # TargetHeatingCoolingState
T_CURRENT_TEMP = "00000011"    # CurrentTemperature
T_TARGET_TEMP = "00000035"     # TargetTemperature
T_UNITS = "00000036"           # TemperatureDisplayUnits
T_THERMOSTAT_SERVICE = "0000004A"

MODES = {0: "off", 1: "heat", 2: "cool", 3: "auto"}
MODE_IDS = {v: k for k, v in MODES.items()}
ACTIVE = {0: "off", 1: "heat", 2: "cool"}


def find_thermostat(accessories):
    """Return {type_prefix: (aid, iid)} for the thermostat service."""
    for acc in accessories:
        for svc in acc["services"]:
            if not svc["type"].startswith(T_THERMOSTAT_SERVICE):
                continue
            chars = {}
            for ch in svc["characteristics"]:
                prefix = ch["type"].split("-")[0]
                chars[prefix] = (acc["aid"], ch["iid"])
            if T_CURRENT_TEMP in chars and T_TARGET_TEMP in chars:
                return chars
    return None


async def run(args):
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
            controller.load_data(str(PAIRING_FILE))
            if ALIAS not in controller.aliases:
                await browser.async_cancel()
                return {"ok": False, "error": "Thermostat pairing not found."}
            pairing = controller.aliases[ALIAS]
            try:
                accessories = await pairing.list_accessories_and_characteristics()
                chars = find_thermostat(accessories)
                if not chars:
                    return {"ok": False, "error": "Thermostat service not found."}

                if args.cmd == "set":
                    writes = []
                    if args.target_c is not None:
                        writes.append((*chars[T_TARGET_TEMP], float(args.target_c)))
                    if args.mode is not None:
                        writes.append((*chars[T_TARGET_STATE], MODE_IDS[args.mode]))
                    if writes:
                        res = await pairing.put_characteristics(writes)
                        for key, st in res.items():
                            if st.get("status") != 0:
                                return {"ok": False,
                                        "error": f"Write rejected for {key}: {st}"}

                want = [chars[t] for t in (T_CURRENT_TEMP, T_TARGET_TEMP,
                                           T_CURRENT_STATE, T_TARGET_STATE)
                        if t in chars]
                values = await pairing.get_characteristics(want)

                def val(prefix):
                    return values[chars[prefix]]["value"]

                units = "F"
                if T_UNITS in chars:
                    u = await pairing.get_characteristics([chars[T_UNITS]])
                    units = "F" if u[chars[T_UNITS]]["value"] == 1 else "C"
                return {
                    "ok": True,
                    "current_c": float(val(T_CURRENT_TEMP)),
                    "target_c": float(val(T_TARGET_TEMP)),
                    "mode": MODES.get(int(val(T_TARGET_STATE)), "off"),
                    "active": ACTIVE.get(int(val(T_CURRENT_STATE)), "off"),
                    "display_units": units,
                }
            finally:
                try:
                    await pairing.disconnect()
                except Exception:
                    pass
        await browser.async_cancel()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("get")
    sp = sub.add_parser("set")
    sp.add_argument("--target-c", type=float, default=None)
    sp.add_argument("--mode", choices=list(MODE_IDS), default=None)
    args = ap.parse_args()
    try:
        result = asyncio.run(asyncio.wait_for(run(args), timeout=45))
    except Exception as e:  # connection failures, timeouts, pairing errors
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
