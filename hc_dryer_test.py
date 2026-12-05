#!/usr/bin/env python3
#
# Home Connect dryer test (local, no cloud)
# - Connects to the dryer with homeconnect_local.py, using the dryer section
#   of the scheduler config (devices_file, device_name, host)
# - Prints device info and all current values, then listens for changes
# - Saves values and program list to <name>_values.json
#
# Author: E Zuidema
#
# Release 2026-12-01 Initial version (homeconnect-websocket library)
# Release 2026-12-05 Standalone TLS-PSK, functions only, JSON5 config, -c/-l/-t

progname = "hc_dryer_test.py"
version  = "2026-12-05"

import argparse
import json
import logging
import sys
import time

import json5

import homeconnect_local as hcl


def on_ready(hc):
  print("\n== Device info ==")
  for key, value in hc.get("info", {}).items():
    print(f"  {key} = {value}")
  print("\n== Current values ==")
  for name in sorted(hc["values"]):
    print(f"  {name} = {hc['values'][name]}")
  print("\n== Listening for changes (open the door, press Remote Start, ...) ==")


def on_change(hc, name, value, old):
  print(f"  {time.strftime('%H:%M:%S')}  {name}: {old} -> {value}")


def main():
  parser = argparse.ArgumentParser(description="Test the local connection to the dryer")
  parser.add_argument("-c", "--config", default="dryer_config.json", help="JSON5 config file")
  parser.add_argument("-l", "--log", default="warning", choices=["debug", "info", "warning", "error"],
                      help="log level (debug shows every message)")
  parser.add_argument("-t", "--time", type=int, default=60, help="seconds to listen for changes")
  args = parser.parse_args()

  logging.basicConfig(level=getattr(logging, args.log.upper()), format="%(levelname)s: %(message)s")
  print(f"{progname} version {version} ({hcl.progname} version {hcl.version})")
  if sys.version_info < (3, 13):
    raise SystemExit("Python 3.13 or newer is needed for TLS-PSK support")

  with open(args.config) as f:
    dryer = json5.load(f)["dryer"]
  with open(dryer.get("devices_file", "devices.json")) as f:
    devices = json.load(f)
  name = dryer.get("device_name", "")
  device = next((d for d in devices if not name or d.get("name") == name), None)
  if device is None:
    raise SystemExit(f"Device '{name}' not found")

  hc = hcl.hc_new(device, host=dryer.get("host") or None, on_ready=on_ready, on_change=on_change)
  desc = device.get("description", {})
  print(f"Connecting to {device['name']} ({desc.get('brand')} {desc.get('model')}) at {hc['host']}:443")
  hcl.hc_connect(hc)
  end = time.monotonic() + args.time
  try:
    while time.monotonic() < end:
      hcl.hc_poll(hc, 1.0)
  except KeyboardInterrupt:
    pass
  finally:
    hcl.hc_close(hc)

  programs = {
    uid: f["name"] for uid, f in device["features"].items() if ".Dryer.Program." in f["name"]
  }
  remote = sorted(n for n in hc["uids"] if "remote" in n.lower())
  print(f"\n== Programs ({len(programs)}) ==")
  for uid, pname in sorted(programs.items(), key=lambda p: p[1]):
    print(f"  {uid:>6}  {pname}")
  print("\n== Features with 'Remote' in the name ==")
  for rname in remote:
    print(f"  {hc['uids'][rname]:>6}  {rname} = {hc['values'].get(rname, '(no value)')}")

  out_file = f"{device['name']}_values.json"
  with open(out_file, "w") as f:
    json.dump({"values": hc["values"], "programs": programs, "remote": remote}, f, indent=2, default=str)
  print(f"\nSaved values and programs to {out_file}")


if __name__ == "__main__":
  main()