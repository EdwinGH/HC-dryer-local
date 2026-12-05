#!/usr/bin/env python3
#
# Price-based Dryer Start (Siemens Home Connect, local)
# - Trigger: Remote Start enabled on the dryer after choosing the program
# - Reads the electricity prices from MySQL and picks the finish time with the
#   lowest average price over the run, within max_wait_hours
# - Starts the program with FinishInRelative, so the dryer itself waits
# - Mails the planned start/finish, the actual finish, cancels and events
#
# Author: E Zuidema
#
# Release 2026-12-05 Initial version
# Release 2026-12-05b Status (what the dryer/scheduler waits for) in log and status file;
#                     trigger fix (dryer reports Remote Start via descriptionChange)
# Release 2026-12-05c Minimum saving in EUR over the whole run (min_saving_eur, average_power_kw);
#                     log/mail estimated versus actual duration
# Release 2026-12-05d Also schedule when Remote Start is already enabled at (re)connect
# Release 2026-12-05e Dry run as command line option --dry-run instead of config setting
# Release 2026-12-05f Only correct the dryer clock when it is more than 60 s off
# Release 2026-12-05g Log when the expected finish of a running program moves 10 min or more
#
# To Do:
# * Confirm the units of Last.Time.Effective and Last.Energy.Consumed
# * Learn the duration and kWh per program from the run history

progname = "dryer_scheduler.py"
version  = "2026-12-05g"

import argparse
import json
import logging
import math
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import json5

import homeconnect_local as hcl

# Feature names used by the scheduler
OPERATION_STATE = "BSH.Common.Status.OperationState"
SELECTED_PROGRAM = "BSH.Common.Root.SelectedProgram"
ESTIMATED_TIME = "BSH.Common.Option.EstimatedTotalProgramTime"
FINISH_IN = "BSH.Common.Option.FinishInRelative"
APPLIANCE_TIME = "BSH.Common.Setting.ApplianceDateTime"
TIME_SERVER_SYNC = "BSH.Common.Setting.SynchronizeWithTimeServer"
LAST_ENERGY = "BSH.Common.Status.Program.Last.Energy.Consumed"
LAST_TIME = "BSH.Common.Status.Program.Last.Time.Effective"
PROGRAM_FINISHED = "BSH.Common.Event.ProgramFinished"
POWER_STATE = "BSH.Common.Setting.PowerState"
DOOR_STATE = "BSH.Common.Status.DoorState"
REMAINING_TIME = "BSH.Common.Option.RemainingProgramTime"

# Wait this long after "Finished" so the energy counters can arrive first
FINISH_MAIL_DELAY = 60
# Only correct the dryer clock when it is more than this many seconds off
CLOCK_TOLERANCE = 60
# Log at INFO when the expected finish of a running program moves at least this many seconds
FINISH_CHANGE_LOG = 600
# Wait this long after a stop before calling it a cancel (finish events may lag)
CANCEL_CHECK_DELAY = 15

ACTIVE_STATES = ("DelayedStart", "Run", "Pause", "ActionRequired")

DEFAULTS = {
  "dryer": {
    "devices_file": "devices.json",
    "device_name": "",
    "host": "",
    "trigger_feature": "BSH.Common.Status.RemoteControlStartAllowed",
    "trigger_value": True,
    "max_wait_hours": 12,
    "min_saving_eur": 0.10,
    "average_power_kw": 0.4,
    "sync_clock": True,
    "copy_options": False,
    "status_file": "",
  },
  "database": {
    "host": "localhost",
    "port": 3306,
    "database": "energy",
    "table": "electricity_prices",
    "column_from": "datetime_from",
    "column_to": "datetime_to",
    "column_price": "cost_kWh_total",
    "time_is_utc": False,
    "price_unit": "EUR/kWh",
  },
  "mail": {
    "enabled": False,
    "smtp_host": "localhost",
    "smtp_port": 25,
    "ssl": False,
    "starttls": False,
    "username": "",
    "password": "",
    "notify_events": [],
  },
}

log = logging.getLogger("dryer")


# ---------------------------------------------------------------- config / logging

def load_config(path):
  with open(path) as f:
    user = json5.load(f)
  cfg = {}
  for section, defaults in DEFAULTS.items():
    cfg[section] = dict(defaults)
    cfg[section].update(user.get(section, {}))
  # Settings replaced in version 2026-12-05c
  for old, new in (("min_saving", "min_saving_eur"), ("estimated_kwh", "average_power_kw")):
    if old in user.get("dryer", {}):
      log.warning("Config setting dryer.%s is no longer used, see dryer.%s", old, new)
  # Setting replaced in version 2026-12-05e by the command line option
  if "dry_run" in user.get("dryer", {}):
    log.warning("Config setting dryer.dry_run is ignored, use the --dry-run option")
  return cfg


def setup_logging(level_name):
  level = getattr(logging, level_name.upper(), logging.INFO)
  # The journal adds its own timestamps; add them only when run by hand
  if os.environ.get("JOURNAL_STREAM"):
    fmt = "%(levelname)s: %(message)s"
  else:
    fmt = "%(asctime)s %(levelname)s: %(message)s"
  logging.basicConfig(level=level, format=fmt, datefmt="%Y-%m-%d %H:%M:%S", stream=sys.stdout)


# ---------------------------------------------------------------- prices

def sql_ident(name):
  # Table and column names come from the config, so only allow plain names
  if not re.fullmatch(r"[A-Za-z0-9_]+", str(name)):
    raise ValueError(f"Invalid table/column name in config: {name!r}")
  return f"`{name}`"


def db_connect(db):
  params = dict(
    host=db["host"],
    port=int(db["port"]),
    user=db["user"],
    password=db["password"],
    database=db["database"],
  )
  try:
    import pymysql
    return pymysql.connect(connect_timeout=10, **params)
  except ImportError:
    import mysql.connector
    return mysql.connector.connect(connection_timeout=10, **params)


def to_db_time(db, moment):
  # Aware datetime -> naive datetime in the time zone the table uses
  if db["time_is_utc"]:
    return moment.astimezone(timezone.utc).replace(tzinfo=None)
  return moment.astimezone().replace(tzinfo=None)


def from_db_time(db, value):
  # Naive datetime from the table -> aware datetime
  if value.tzinfo is not None:
    return value.astimezone()
  if db["time_is_utc"]:
    return value.replace(tzinfo=timezone.utc).astimezone()
  return value.astimezone()


def load_prices(cfg, start, end):
  # Returns [(slot_start, slot_end, price), ...] overlapping [start, end]
  db = cfg["database"]
  query = (
    f"SELECT {sql_ident(db['column_from'])}, {sql_ident(db['column_to'])}, "
    f"{sql_ident(db['column_price'])} FROM {sql_ident(db['table'])} "
    f"WHERE {sql_ident(db['column_to'])} > %s AND {sql_ident(db['column_from'])} < %s "
    f"ORDER BY {sql_ident(db['column_from'])}"
  )
  conn = db_connect(db)
  try:
    cur = conn.cursor()
    cur.execute(query, (to_db_time(db, start), to_db_time(db, end)))
    rows = cur.fetchall()
  finally:
    conn.close()
  slots = [
    (from_db_time(db, row[0]), from_db_time(db, row[1]), float(row[2]))
    for row in rows if row[2] is not None
  ]
  log.debug("Loaded %d price slots", len(slots))
  return slots


def average_price(slots, t0, t1):
  # Average price over [t0, t1], or None if part of it has no price
  total = 0.0
  covered = 0.0
  for start, end, price in slots:
    overlap = (min(end, t1) - max(start, t0)).total_seconds()
    if overlap > 0:
      total += overlap * price
      covered += overlap
  span = (t1 - t0).total_seconds()
  if span <= 0 or covered < span - 1:
    return None
  return total / covered


def estimate_kwh(cfg, duration):
  # Energy of a run: average power over the run times its duration
  return float(cfg["dryer"]["average_power_kw"]) * duration / 3600


def make_plan(now, duration, slots, max_wait, step, max_finish_in, min_saving_eur, kwh):
  # Finish-in values the dryer accepts: multiples of step, at least the duration
  step = max(int(step), 60)
  first = int(math.ceil(duration / step) * step)
  last = int(min(max_wait, max_finish_in))
  results = []
  for finish_in in range(first, max(first, last) + 1, step):
    finish = now + timedelta(seconds=finish_in)
    avg = average_price(slots, finish - timedelta(seconds=duration), finish)
    if avg is not None:
      results.append((avg, finish_in))

  now_avg = next((avg for avg, fi in results if fi == first), None)
  plan = {
    "finish_in": first, "avg": now_avg, "now_avg": now_avg,
    "kwh": kwh, "saving": 0.0, "reason": "cheapest",
  }
  if not results:
    plan["reason"] = "no prices for this period, starting now"
    return plan
  best_avg, best_fi = min(results, key=lambda r: (r[0], r[1]))
  if now_avg is None:
    plan["finish_in"] = best_fi
    plan["avg"] = best_avg
    plan["reason"] = "no price for starting now, cheapest known slot"
    return plan
  # Saving over the whole run, compared with starting right away
  saving = (now_avg - best_avg) * kwh
  if saving < min_saving_eur:
    plan["reason"] = f"saving {saving:.2f} below min_saving_eur {min_saving_eur:.2f}, starting now"
  else:
    plan["finish_in"] = best_fi
    plan["avg"] = best_avg
    plan["saving"] = saving
  return plan


def plan_times(plan, now, duration):
  finish = now + timedelta(seconds=plan["finish_in"])
  return finish - timedelta(seconds=duration), finish


def fmt_time(moment):
  return moment.strftime("%a %d %b %H:%M")


def fmt_duration(seconds):
  minutes = int(round(seconds / 60))
  return f"{minutes // 60}:{minutes % 60:02d}"


def fmt_price(value):
  return "-" if value is None else f"{value:.4f}"


def fmt_money(cfg, value):
  # Currency taken from the price unit, e.g. "EUR/kWh" -> "EUR 0.19"
  currency = cfg["database"]["price_unit"].split("/")[0]
  return f"{currency} {value:.2f}"


# ---------------------------------------------------------------- mail

def send_mail(cfg, subject, body):
  log.info("Mail: %s", subject)
  mail = cfg["mail"]
  if not mail["enabled"]:
    return
  msg = EmailMessage()
  msg["Subject"] = subject
  msg["From"] = mail["from"]
  msg["To"] = mail["to"]
  msg.set_content(body)
  try:
    if mail["ssl"]:
      smtp = smtplib.SMTP_SSL(mail["smtp_host"], int(mail["smtp_port"]), timeout=20)
    else:
      smtp = smtplib.SMTP(mail["smtp_host"], int(mail["smtp_port"]), timeout=20)
    with smtp:
      if mail["starttls"]:
        smtp.starttls()
      if mail["username"]:
        smtp.login(mail["username"], mail["password"])
      smtp.send_message(msg)
  except Exception as e:
    log.error("Sending mail failed: %s", e)


# ---------------------------------------------------------------- dryer events

def on_ready(st, hc):
  cfg = st["cfg"]
  trigger = cfg["dryer"]["trigger_feature"]
  state = hcl.hc_value(hc, OPERATION_STATE)
  info = hc.get("info", {})
  ident = " ".join(str(info[k]) for k in ("brand", "vib", "swVersion") if info.get(k))
  log.info(
    "Dryer ready%s: state %s, program %s, %s %s",
    f" ({ident})" if ident else "",
    state, hcl.short_name(hcl.hc_value(hc, SELECTED_PROGRAM)),
    hcl.short_name(trigger), hcl.hc_value(hc, trigger),
  )
  if trigger not in hc["uids"]:
    remote = [n for n in hc["uids"] if "remote" in n.lower()]
    log.error(
      "Trigger feature %s does not exist on this dryer. Features with 'Remote': %s",
      trigger, ", ".join(remote) or "none",
    )
  if state in ACTIVE_STATES and st["job"] is None:
    st["job"] = {"program": hcl.hc_value(hc, SELECTED_PROGRAM)}
    log.info("A program is already active (%s), monitoring it", state)
  if cfg["dryer"]["sync_clock"]:
    sync_clock(hc)
  # Remote Start may already be enabled when the script (re)connects. The dryer
  # resets it when the door opens, on pause and on power loss, so an enabled
  # Remote Start in state Ready always means a load is waiting to be scheduled.
  if (state == "Ready" and trigger_active(st, hc)
      and hcl.hc_value(hc, DOOR_STATE) != "Open" and hcl.hc_raw_value(hc, SELECTED_PROGRAM)):
    log.info("Remote Start was already enabled (for %s s), scheduling now",
             hcl.hc_value(hc, "BSH.Common.Status.RemoteControlStartAllowedSince", "?"))
    schedule(st, hc)


def on_change(st, hc, name, value, old):
  cfg = st["cfg"]
  log.debug("%s: %s -> %s", name, old, value)
  if name == cfg["dryer"]["trigger_feature"]:
    log.info("%s: %s -> %s", hcl.short_name(name), old, value)
    if str(value).lower() == str(cfg["dryer"]["trigger_value"]).lower():
      schedule(st, hc)
    else:
      st["dry_run_text"] = None
  elif name == OPERATION_STATE:
    on_state(st, hc, value, old)
  elif name == PROGRAM_FINISHED and value == "Present":
    mark_finished(st, hc)
  elif name == REMAINING_TIME:
    check_finish(st, hc)
  elif name in (LAST_ENERGY, LAST_TIME) and st["job"] is not None:
    # Keep these with the job; a reconnect clears the dryer values
    st["job"][name] = value
  if name in cfg["mail"]["notify_events"] and value == "Present":
    send_mail(cfg, f"Dryer: {hcl.short_name(name)}",
              f"The dryer reports {name} at {fmt_time(datetime.now())}.\n")


def on_state(st, hc, state, old):
  log.info("Operation state: %s -> %s", old, state)
  job = st["job"]
  if state not in ACTIVE_STATES:
    st["finish_logged"] = None
  if state == "DelayedStart" and job and "start" in job:
    log.info("Waiting, drying starts around %s", fmt_time(job["start"]))
  elif state == "Run" and old in ("DelayedStart", "Ready"):
    if job and "finish" in job:
      log.info("Drying started, planned ready %s", fmt_time(job["finish"]))
    else:
      log.info("Drying started")
    # Changes of the expected finish are compared with the plan, or with the first estimate
    st["finish_logged"] = job.get("finish") if job else None
    # Remember the estimate and start time (also for runs started on the dryer itself)
    if job is None:
      job = st["job"] = {"program": hcl.hc_value(hc, SELECTED_PROGRAM)}
    if not job.get("duration") and hcl.hc_value(hc, ESTIMATED_TIME):
      job["duration"] = int(hcl.hc_value(hc, ESTIMATED_TIME))
    job.setdefault("run_started_at", datetime.now().astimezone())
  elif state == "Finished":
    mark_finished(st, hc)
  elif old in ACTIVE_STATES and state in ("Ready", "Inactive", "Aborting", "Error"):
    if job and "finished_at" not in job:
      job["stopped"] = f"{old} -> {state}"
      st["cancel_check_due"] = time.monotonic() + CANCEL_CHECK_DELAY


def check_finish(st, hc):
  # Log when the expected finish of a running program moves significantly
  # (sensor drying adjusts the remaining time; a pause shifts the finish)
  if hcl.hc_value(hc, OPERATION_STATE) not in ("Run", "Pause", "ActionRequired"):
    return
  remaining = hcl.hc_value(hc, REMAINING_TIME)
  if remaining is None:
    return
  finish = (datetime.now().astimezone() + timedelta(seconds=float(remaining))).replace(microsecond=0)
  last = st["finish_logged"]
  if last is None:
    st["finish_logged"] = finish
    log.info("Expected ready %s (%s remaining)", fmt_time(finish), fmt_duration(float(remaining)))
    return
  shift = (finish - last).total_seconds()
  if abs(shift) >= FINISH_CHANGE_LOG:
    log.info("Expected ready moved from %s to %s (%+.0f min, %s remaining)",
             fmt_time(last), fmt_time(finish), shift / 60, fmt_duration(float(remaining)))
    st["finish_logged"] = finish


def mark_finished(st, hc):
  if st["job"] is None:
    st["job"] = {"program": hcl.hc_value(hc, SELECTED_PROGRAM)}
  if "finished_at" in st["job"]:
    return
  st["job"]["finished_at"] = datetime.now().astimezone()
  st["cancel_check_due"] = None
  st["finish_mail_due"] = time.monotonic() + FINISH_MAIL_DELAY


def tick(st, hc):
  # Called about every second, also while disconnected
  now = time.monotonic()
  if st["finish_mail_due"] and now >= st["finish_mail_due"]:
    st["finish_mail_due"] = None
    mail_finished(st, hc)
  if st["cancel_check_due"] and now >= st["cancel_check_due"]:
    st["cancel_check_due"] = None
    job = st["job"]
    if job and "finished_at" not in job:
      program = hcl.short_name(job.get("program"))
      send_mail(
        st["cfg"],
        f"Dryer: {program} cancelled",
        f"The program {program} stopped before finishing "
        f"(state {job.get('stopped')}) at {fmt_time(datetime.now())}.\n",
      )
      st["job"] = None
  update_status(st, hc)


# ---------------------------------------------------------------- status

def trigger_active(st, hc):
  dryer = st["cfg"]["dryer"]
  value = hcl.hc_value(hc, dryer["trigger_feature"])
  return str(value).lower() == str(dryer["trigger_value"]).lower()


def dryer_status(st, hc):
  # Returns (key, text): what the dryer or the scheduler is waiting for,
  # or None while a new connection is still collecting the values
  if not hc["ws"]:
    return "offline", "dryer not connected (switched off?)"
  if not hc["ready"]:
    return None
  state = hcl.hc_value(hc, OPERATION_STATE)
  job = st["job"] or {}
  program = hcl.short_name(hcl.hc_value(hc, SELECTED_PROGRAM))
  remaining = hcl.hc_value(hc, REMAINING_TIME) or hcl.hc_value(hc, FINISH_IN)
  if state in (None, "Inactive") or hcl.hc_value(hc, POWER_STATE) in ("Off", "Standby"):
    return "off", "dryer is off: turn the dial to a program"
  if state == "Ready":
    if not hcl.hc_raw_value(hc, SELECTED_PROGRAM):
      return "no_program", "waiting for a program to be selected"
    if hcl.hc_value(hc, DOOR_STATE) == "Open":
      return "door_open", f"{program} selected, waiting for the door to be closed"
    if not trigger_active(st, hc):
      return "no_remote", (f"{program} selected, waiting for 'Bedien via app' "
                           "(or press Start to dry right now)")
    if st.get("dry_run_text"):
      return "dry_run", st["dry_run_text"]
    return "planning", f"{program}: Remote Start enabled, planning"
  if state == "DelayedStart":
    if "start" in job:
      return "delayed", (f"{program}: waiting for the cheap slot, starts {fmt_time(job['start'])}, "
                         f"ready {fmt_time(job['finish'])}")
    if remaining:
      finish = datetime.now() + timedelta(seconds=float(remaining))
      return "delayed", f"{program}: delayed start, ready around {fmt_time(finish)}"
    return "delayed", f"{program}: delayed start"
  if state == "Run":
    if remaining:
      finish = datetime.now() + timedelta(seconds=float(remaining))
      return "run", f"{program}: drying, ready around {fmt_time(finish)}"
    return "run", f"{program}: drying"
  if state == "Pause":
    return "pause", f"{program}: paused (press Start to continue)"
  if state == "ActionRequired":
    return "action", f"{program}: action required on the dryer"
  if state == "Finished":
    return "finished", f"{program}: finished, waiting to be unloaded"
  if state == "Error":
    return "error", "dryer reports an error"
  return str(state).lower(), f"dryer state {state}"


def update_status(st, hc):
  status = dryer_status(st, hc)
  if status is None:
    return
  key, text = status
  # Log only when the kind of status changes, not every time a minute ticks off
  if key != st.get("status_key"):
    log.info("Status: %s", text)
    st["status_key"] = key
  if text != st.get("status_text"):
    st["status_text"] = text
    write_status_file(st, hc, key, text)


def write_status_file(st, hc, key, text):
  path = st["cfg"]["dryer"]["status_file"]
  if not path:
    return
  job = st["job"] or {}
  status = {
    "status": key,
    "text": text,
    "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
    "operation_state": hcl.hc_value(hc, OPERATION_STATE),
    "program": hcl.short_name(hcl.hc_value(hc, SELECTED_PROGRAM)),
    "door": hcl.hc_value(hc, DOOR_STATE),
    "remote_start": trigger_active(st, hc),
    "remaining_s": hcl.hc_value(hc, REMAINING_TIME),
    "planned_start": job["start"].isoformat(timespec="minutes") if "start" in job else None,
    "planned_finish": job["finish"].isoformat(timespec="minutes") if "finish" in job else None,
    "avg_price": job.get("plan", {}).get("avg"),
  }
  # Write to a temporary file first so readers never see a half-written file
  try:
    with open(path + ".tmp", "w") as f:
      json.dump(status, f, indent=2, default=str)
    os.replace(path + ".tmp", path)
  except OSError as e:
    log.error("Writing status file %s failed: %s", path, e)


# ---------------------------------------------------------------- actions

def sync_clock(hc):
  # Correct the dryer clock (local time) only when it is more than CLOCK_TOLERANCE off
  if APPLIANCE_TIME not in hc["uids"] or hcl.hc_value(hc, TIME_SERVER_SYNC) is True:
    return
  now = datetime.now().replace(microsecond=0)
  dryer_time = hcl.hc_value(hc, APPLIANCE_TIME)
  try:
    offset = (datetime.fromisoformat(str(dryer_time)) - now).total_seconds()
  except ValueError:
    offset = None
  if offset is not None and abs(offset) <= CLOCK_TOLERANCE:
    log.debug("Dryer clock %s is %+.0f s off, no correction needed", dryer_time, offset)
    return
  drift = "unknown" if offset is None else f"{offset:+.0f} s"
  log.info("Dryer clock %s is %s off, setting it to %s", dryer_time, drift, now.isoformat())
  hcl.hc_set_value(hc, APPLIANCE_TIME, now.isoformat())


def current_options(hc):
  # The options currently selected on the panel, to send along with the start
  options = []
  for uid, feature in hc["features"].items():
    name = feature["name"]
    if ".Option." not in name or name.startswith("BSH.Common.Option."):
      continue
    # The dryer reports access in capitals ("READWRITE") and available as a bool
    if str(feature.get("access")).lower() != "readwrite":
      continue
    if str(feature.get("available", "true")).lower() != "true":
      continue
    if int(uid) in hc["raw"]:
      options.append({"uid": int(uid), "value": hc["raw"][int(uid)]})
  return options


def schedule(st, hc):
  cfg = st["cfg"]
  dryer = cfg["dryer"]
  state = hcl.hc_value(hc, OPERATION_STATE)
  if state != "Ready":
    log.warning("Trigger seen but dryer state is %s, not Ready; not scheduling", state)
    return
  program_uid = hcl.hc_raw_value(hc, SELECTED_PROGRAM)
  program = hcl.hc_value(hc, SELECTED_PROGRAM)
  duration = hcl.hc_value(hc, ESTIMATED_TIME) or hcl.hc_value(hc, FINISH_IN)
  if not program_uid or not duration:
    log.error("No selected program or duration known (program %s, duration %s)", program, duration)
    return
  duration = int(duration)

  now = datetime.now().astimezone()
  max_wait = float(dryer["max_wait_hours"]) * 3600
  feature = hcl.hc_feature(hc, FINISH_IN) or {}
  step = float(feature.get("stepSize") or 60)
  max_finish_in = float(feature.get("max") or 86400)

  try:
    slots = load_prices(cfg, now - timedelta(hours=1), now + timedelta(seconds=max_wait + 3600))
  except Exception as e:
    log.error("Reading prices failed: %s", e)
    slots = []
  plan = make_plan(now, duration, slots, max_wait, step, max_finish_in,
                   float(dryer["min_saving_eur"]), estimate_kwh(cfg, duration))
  start, finish = plan_times(plan, now, duration)

  st["job"] = {
    "program": program,
    "duration": duration,
    "start": start,
    "finish": finish,
    "plan": plan,
    "planned_at": now,
    "max_wait": max_wait,
  }
  log.info(
    "Plan for %s (%s, ~%.1f kWh): start %s, finish %s, avg price %s (now %s), saving %s, %s",
    hcl.short_name(program), fmt_duration(duration), plan["kwh"], fmt_time(start), fmt_time(finish),
    fmt_price(plan["avg"]), fmt_price(plan["now_avg"]), fmt_money(cfg, plan["saving"]), plan["reason"],
  )

  options = [{"uid": hcl.hc_uid(hc, FINISH_IN), "value": plan["finish_in"]}]
  if dryer["copy_options"]:
    options += current_options(hc)

  if dryer["dry_run"]:
    log.info("Dry run: not starting the dryer (options %s)", options)
    mail_scheduled(st, prefix="[dry run] ")
    st["dry_run_text"] = (f"dry run: would start {hcl.short_name(program)} at {fmt_time(start)}, "
                          f"ready {fmt_time(finish)} (press Start to dry now)")
    st["job"] = None
    return
  hcl.hc_start_program(hc, program_uid, options, callback=lambda msg: on_start_response(st, msg))


def on_start_response(st, msg):
  if "code" in msg:
    program = hcl.short_name(st["job"]["program"]) if st["job"] else "?"
    log.error("Starting %s failed, error code %s", program, msg["code"])
    send_mail(
      st["cfg"],
      f"Dryer: starting {program} failed",
      f"The dryer refused the start command (error code {msg['code']}).\n"
      "Check that the door is closed and Remote Start is enabled.\n",
    )
    st["job"] = None
    return
  mail_scheduled(st)


def mail_scheduled(st, prefix=""):
  cfg = st["cfg"]
  job = st["job"]
  plan = job["plan"]
  unit = cfg["database"]["price_unit"]
  program = hcl.short_name(job["program"])
  latest = job["planned_at"] + timedelta(seconds=job["max_wait"])
  lines = [
    f"Program:    {program} (estimated {fmt_duration(job['duration'])})",
    f"Start:      {fmt_time(job['start'])}",
    f"Finish:     {fmt_time(job['finish'])}",
    f"Latest:     {fmt_time(latest)} (max_wait_hours {job['max_wait'] / 3600:g})",
  ]
  if plan["avg"] is not None:
    price_line = f"Avg price:  {plan['avg']:.4f} {unit}"
    if plan["now_avg"] is not None:
      price_line += f" (starting now: {plan['now_avg']:.4f})"
    lines.append(price_line)
    if plan["now_avg"] is not None:
      lines.append(
        f"Saving:     about {fmt_money(cfg, plan['saving'])} compared with starting now "
        f"(estimated {plan['kwh']:.1f} kWh at {float(cfg['dryer']['average_power_kw']):g} kW average)"
      )
  lines.append(f"Decision:   {plan['reason']}")
  subject = f"{prefix}Dryer: {program} ready at {job['finish'].strftime('%H:%M')}"
  send_mail(cfg, subject, "\n".join(lines) + "\n")


def mail_finished(st, hc):
  job = st["job"] or {}
  program = hcl.short_name(job.get("program") or hcl.hc_value(hc, SELECTED_PROGRAM))
  finished = job.get("finished_at", datetime.now().astimezone())
  lines = [f"Program:    {program}", f"Finished:   {fmt_time(finished)}"]
  if "finish" in job:
    delta = (finished - job["finish"]).total_seconds() / 60
    lines.append(f"Planned:    {fmt_time(job['finish'])} ({delta:+.0f} min)")

  # Estimated versus actual duration, the basis for learning durations later
  estimated = job.get("duration")
  actual = None
  if "run_started_at" in job:
    actual = (finished - job["run_started_at"]).total_seconds()
  if estimated:
    lines.append(f"Estimated:  {fmt_duration(estimated)} (dryer estimate at start)")
  if actual is not None:
    diff = f" ({(actual - estimated) / 60:+.0f} min)" if estimated else ""
    lines.append(f"Actual:     {fmt_duration(actual)}{diff} (start to finish, incl. pauses)")
  run_time = job.get(LAST_TIME, hcl.hc_value(hc, LAST_TIME))
  energy = job.get(LAST_ENERGY, hcl.hc_value(hc, LAST_ENERGY))
  if run_time is not None:
    lines.append(f"Dryer time: {run_time} (Last.Time.Effective, raw)")
  if energy is not None:
    lines.append(f"Energy:     {energy} (Last.Energy.Consumed, raw)")
  log.info(
    "Run finished: %s, estimated %s, actual %s, dryer time %s, energy %s",
    program, fmt_duration(estimated) if estimated else "-",
    fmt_duration(actual) if actual is not None else "-", run_time, energy,
  )
  send_mail(st["cfg"], f"Dryer: {program} finished", "\n".join(lines) + "\n")
  st["job"] = None


# ---------------------------------------------------------------- main

def load_device(cfg):
  dryer = cfg["dryer"]
  with open(dryer["devices_file"]) as f:
    devices = json.load(f)
  for device in devices:
    if not dryer["device_name"] or device.get("name") == dryer["device_name"]:
      return device
  raise SystemExit(f"Device '{dryer['device_name']}' not found in {dryer['devices_file']}")


def print_plan(cfg, hours):
  # Test the price query and the planning without the dryer
  now = datetime.now().astimezone()
  duration = int(hours * 3600)
  max_wait = float(cfg["dryer"]["max_wait_hours"]) * 3600
  slots = load_prices(cfg, now - timedelta(hours=1), now + timedelta(seconds=max_wait + 3600))
  if slots:
    print(f"{len(slots)} price slots, {fmt_time(slots[0][0])} - {fmt_time(slots[-1][1])}")
  else:
    print("No price slots found")
  plan = make_plan(now, duration, slots, max_wait, 60, 86400,
                   float(cfg["dryer"]["min_saving_eur"]), estimate_kwh(cfg, duration))
  start, finish = plan_times(plan, now, duration)
  print(f"Run of {fmt_duration(duration)} (~{plan['kwh']:.1f} kWh): "
        f"start {fmt_time(start)}, finish {fmt_time(finish)}")
  print(f"Average price {fmt_price(plan['avg'])}, starting now {fmt_price(plan['now_avg'])}, "
        f"saving {fmt_money(cfg, plan['saving'])} ({plan['reason']})")
  print(f"FinishInRelative = {plan['finish_in']} s")


def run(st):
  cfg = st["cfg"]
  device = load_device(cfg)
  hc = hcl.hc_new(
    device,
    host=cfg["dryer"]["host"] or None,
    on_ready=lambda hc: on_ready(st, hc),
    on_change=lambda hc, name, value, old: on_change(st, hc, name, value, old),
  )
  st["hc"] = hc
  log.info("Monitoring %s at %s, max wait %g h%s", device.get("name"), hc["host"],
           float(cfg["dryer"]["max_wait_hours"]), " (dry run)" if cfg["dryer"]["dry_run"] else "")
  backoff = 10
  was_connected = False
  while True:
    try:
      hcl.hc_connect(hc)
      log.info("Connected to dryer")
      was_connected = True
      backoff = 10
      while True:
        hcl.hc_poll(hc, 1.0)
        tick(st, hc)
    except (OSError, ValueError) as e:
      hcl.hc_close(hc)
      if was_connected:
        log.info("Connection lost: %s (normal when the dryer switches off)", e)
        was_connected = False
      else:
        log.debug("Connect failed: %s", e)
    end = time.monotonic() + backoff
    while time.monotonic() < end:
      tick(st, hc)
      time.sleep(1)
    backoff = min(backoff * 2, 300)


def main():
  parser = argparse.ArgumentParser(description="Start the dryer at the cheapest electricity price")
  parser.add_argument("-c", "--config", default="dryer_config.json", help="JSON5 config file")
  parser.add_argument("-l", "--log", default="info", choices=["debug", "info", "warning", "error"],
                      help="log level")
  parser.add_argument("-p", "--plan", type=float, metavar="HOURS",
                      help="only print the plan for a program of HOURS, using the price table")
  parser.add_argument("--dry-run", action="store_true",
                      help="plan and mail, but do not start the dryer")
  args = parser.parse_args()

  setup_logging(args.log)
  log.info("Starting %s version %s (%s version %s)", progname, version, hcl.progname, hcl.version)
  if sys.version_info < (3, 13):
    raise SystemExit("Python 3.13 or newer is needed for TLS-PSK support")
  cfg = load_config(args.config)
  cfg["dryer"]["dry_run"] = args.dry_run

  if args.plan:
    print_plan(cfg, args.plan)
    return

  st = {
    "cfg": cfg, "hc": None, "job": None, "finish_mail_due": None, "cancel_check_due": None,
    "status_key": None, "status_text": None, "finish_logged": None,
  }
  try:
    run(st)
  except KeyboardInterrupt:
    log.info("Stopped (SIGINT)")
  finally:
    if st["hc"]:
      hcl.hc_close(st["hc"])


if __name__ == "__main__":
  main()