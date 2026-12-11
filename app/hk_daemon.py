#!/usr/bin/env python3
"""Long-lived HomeKit thermostat daemon for Kitchen Companion.

The one-shot hk_state.py bridge takes ~3s per call (zeroconf + connect),
which makes the dashboard's thermostat controls feel dead and keeps the
display up to a minute stale. This daemon instead holds ONE persistent
encrypted session to the T6 Pro:

- subscribes to the thermostat's characteristics, so changes made on the
  device itself (or in Google Home) land here the moment they happen;
- polls every 5s as a backstop in case an event is missed;
- mirrors the state into data/thermostat_state.json (atomic replace);
- applies commands that server.py writes to data/thermostat_cmd.json
  and reports the outcome in the state file's cmd_result.

server.py supervises this process (restarts it if its heartbeat in the
state file goes stale) and falls back to hk_state.py while it is down.

Run under the hkvenv python:  hkvenv/bin/python hk_daemon.py
"""
import asyncio
import json
import os
import pathlib
import sys
import time

from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

from aiohomekit.characteristic_cache import CharacteristicCacheFile
from aiohomekit.controller import Controller
from aiohomekit.zeroconf import ZeroconfServiceListener

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import hk_state as hk  # constants + find_thermostat

DATA = BASE / "data"
STATE_FILE = DATA / "thermostat_state.json"
CMD_FILE = DATA / "thermostat_cmd.json"
PAIRING_FILE = hk.PAIRING_FILE
ALIAS = hk.ALIAS

POLL_S = 5.0
CMD_CHECK_S = 0.25
HEARTBEAT_S = 2.0
FAIL_LIMIT_S = 90.0  # exit and let the supervisor restart us fresh


def atomic_write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


class Thermo:
    def __init__(self):
        self.state = {"ok": False, "error": "starting"}
        self.chars = None          # type prefix -> (aid, iid)
        self.by_iid = {}           # (aid, iid) -> field name
        self.pairing = None
        self.last_cmd_id = None
        self.last_ok_at = time.time()
        self.dirty = True

    # -- state handling -------------------------------------------------
    def _apply_values(self, values):
        """values: {(aid, iid): value} for any subset of our chars."""
        s = self.state
        for key, v in values.items():
            field = self.by_iid.get(key)
            if field == "current_c":
                s["current_c"] = float(v)
            elif field == "target_c":
                s["target_c"] = float(v)
            elif field == "mode":
                s["mode"] = hk.MODES.get(int(v), "off")
            elif field == "active":
                s["active"] = hk.ACTIVE.get(int(v), "off")
            elif field == "units":
                s["display_units"] = "F" if int(v) == 1 else "C"
        if "current_c" in s and "target_c" in s:
            s["ok"] = True
            s.pop("error", None)
        s["device_at"] = time.time()
        self.last_ok_at = time.time()
        self.dirty = True

    def write_state(self):
        self.state["daemon_at"] = time.time()
        atomic_write(STATE_FILE, self.state)
        self.dirty = False

    def on_event(self, events):
        """aiohomekit dispatcher callback: {(aid, iid): {'value': v}}."""
        values = {}
        for key, payload in (events or {}).items():
            if isinstance(payload, dict) and "value" in payload:
                values[key] = payload["value"]
        if values:
            self._apply_values(values)

    # -- device io --------------------------------------------------------
    async def read_all(self):
        want = list(self.by_iid.keys())
        res = await self.pairing.get_characteristics(want)
        self._apply_values({k: v["value"] for k, v in res.items()})

    async def apply_cmd(self, cmd):
        writes = []
        if cmd.get("target_c") is not None:
            writes.append((*self.chars[hk.T_TARGET_TEMP], float(cmd["target_c"])))
        if cmd.get("mode") is not None:
            writes.append((*self.chars[hk.T_TARGET_STATE], hk.MODE_IDS[cmd["mode"]]))
        result = {"id": cmd.get("id"), "ok": True}
        try:
            if writes:
                res = await self.pairing.put_characteristics(writes)
                for key, st in res.items():
                    if st.get("status") != 0:
                        raise ValueError(f"write rejected for {key}: {st}")
            await self.read_all()
        except Exception as e:
            result = {"id": cmd.get("id"), "ok": False,
                      "error": f"{type(e).__name__}: {e}"[:160]}
        self.state["cmd_result"] = result
        self.dirty = True

    async def cmd_loop(self):
        while True:
            try:
                if CMD_FILE.exists():
                    cmd = json.loads(CMD_FILE.read_text())
                    if cmd.get("id") and cmd["id"] != self.last_cmd_id:
                        self.last_cmd_id = cmd["id"]
                        await self.apply_cmd(cmd)
            except Exception:
                pass  # a half-written or bad cmd file must not kill us
            await asyncio.sleep(CMD_CHECK_S)

    async def poll_loop(self):
        while True:
            await asyncio.sleep(POLL_S)
            try:
                await self.read_all()
            except Exception:
                if time.time() - self.last_ok_at > FAIL_LIMIT_S:
                    raise RuntimeError("device unreachable for too long")

    async def heartbeat_loop(self):
        while True:
            # Always write: daemon_at is the supervisor's liveness signal,
            # while device_at separately tracks the last good device read.
            self.write_state()
            await asyncio.sleep(HEARTBEAT_S)

    # -- setup ------------------------------------------------------------
    async def run(self):
        DATA.mkdir(parents=True, exist_ok=True)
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
                    raise RuntimeError("thermostat pairing not found")
                self.pairing = controller.aliases[ALIAS]
                accessories = await self.pairing.list_accessories_and_characteristics()
                self.chars = hk.find_thermostat(accessories)
                if not self.chars:
                    raise RuntimeError("thermostat service not found")
                fields = {hk.T_CURRENT_TEMP: "current_c",
                          hk.T_TARGET_TEMP: "target_c",
                          hk.T_CURRENT_STATE: "active",
                          hk.T_TARGET_STATE: "mode",
                          hk.T_UNITS: "units"}
                self.by_iid = {self.chars[t]: f for t, f in fields.items()
                               if t in self.chars}
                await self.read_all()
                self.write_state()
                self.pairing.dispatcher_connect(self.on_event)
                try:
                    await self.pairing.subscribe(list(self.by_iid.keys()))
                except Exception:
                    pass  # polling still keeps us current
                try:
                    await asyncio.gather(self.cmd_loop(), self.poll_loop(),
                                         self.heartbeat_loop())
                finally:
                    try:
                        await self.pairing.disconnect()
                    except Exception:
                        pass
            await browser.async_cancel()


def main():
    try:
        asyncio.run(Thermo().run())
    except Exception as e:
        # Record the failure so server.py can surface it, then exit; the
        # supervisor restarts us and the bridge covers the gap.
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            atomic_write(STATE_FILE, {"ok": False,
                                      "error": f"daemon: {type(e).__name__}: {e}"[:160],
                                      "daemon_at": 0, "device_at": 0})
        except Exception:
            pass
        print(f"hk_daemon exiting: {e}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
