# Dryer scheduler – design summary (rev 5, 2026-12-05)

Goal: run the Siemens dryer (WQ46H2CLNL, heat pump, Home Connect, firmware 3.13.0.3) at the cheapest moment from the dynamic electricity prices in MySQL, fully local (no Siemens cloud/app after the one-time pairing).

## Status
- Live since 2026-12-05: the scheduler has started the dryer remotely (delayed start via `FinishInRelative`). `--dry-run` was used for testing before that.
- Published on GitHub: https://github.com/EdwinGH/HC-dryer-local (first push 2026-12-05).

## Local access
- Paired once with the Home Connect app; keys and feature table downloaded once with the Home Connect Profile Downloader (Windows app) and saved in hcpy format as `devices.json` (no `iv` → TLS-PSK on port 443).
- Own stdlib-only client `homeconnect_local.py` (Python 3.13+ for TLS-PSK in `ssl`), functions only (`ws_*`, `hc_*`, state in dicts): PSK identity `HCCOM_Local_App`, cipher list "PSK", TLS 1.2, WebSocket `/homeconnect`, hcpy message sequence. The dryer advertises the `iz` service, so `/iz/info` is used instead of `/ci/authentication` + `/ci/info`. Ping after 60 s idle, reconnect after 180 s silence, backoff 10 → 300 s.
- `BSH.Common.Setting.AllowBackendConnection` exists: the cloud link can be switched off locally.

## Cloud access (blocked 2026-12-05)
- Observed with tcpdump/conntrack on the gateway: one long-lived TLS connection to an AWS address on port 443 (the Home Connect backend), over which the dryer pushes every status change; NTP to an AWS address about every 30 s although time-server sync is off; no DNS lookups during the test.
- Blocked on the gateway with a firewalld (2.3.2, nftables) policy `dryer-no-cloud`: ingress zone internal, egress zone public, priority -100, rich rule dropping everything from the dryer's IP (during testing with a `log prefix="dryer-cloud: "` limited to 1/min; logging removed afterwards, tcpdump on the inside interface is used when more detail is needed). Blocked by source address, not destination, because the AWS addresses can change. Local control is not affected (gateway → dryer is not forwarded traffic).
- An existing connection survives a reload (established traffic is accepted first): power-cycle the dryer once.
- Firewall log after blocking: only TCP 443 to three Home Connect (AWS) servers and UDP 123 to two AWS NTP servers; nothing else (no outside DNS, no other ports). The dryer retries in a loop (NTP, then cloud connect with normal TCP SYN backoff), every ~5-15 s.
- NTP: all NTP from the internal zone is redirected to the gateway's own ntpd (firewalld zone forward-port udp/123 → local, service ntp). ntpd answers correctly (stratum 2, no drops), but the dryer keeps asking every 6-14 s with stateless requests, apparently as part of the cloud retry loop; harmless. Faking the cloud is not possible (TLS with BSH-signed server certificate).
- Display clock: tested `SynchronizeWithTimeServer = true` (with `hc_set_value.py`): the dryer then shows UTC (exactly 1 h behind in winter), because the time zone normally comes from the app/cloud. Setting left at false; the scheduler sets local time on connect when more than 60 s off (also after DST changes).
- The dryer accepts at least two local connections at the same time (scheduler plus a test tool).
- Lost: firmware updates, remote diagnostics, the Home Connect app. To unblock (update, new pairing): `firewall-cmd --permanent --delete-policy dryer-no-cloud` + reload.

## Observed dryer behaviour
- Remote Start: close the door, then press "Bedien via app" → uid 517 `RemoteControlStartAllowed` becomes true. It is NOT sent via `/ro/values` but as a value inside `/ro/descriptionChange` (uid 523 `RemoteControlActive` likewise). Opening the door, pausing or a power loss resets it. uid 591 `RemoteControlStartAllowedSince` counts seconds since enabling.
- Pressing Start on the dryer itself starts immediately and bypasses the scheduler.
- Values in descriptionChange items whose parentUID is a program (e.g. 32008) are that program's defaults and are ignored; access comes in capitals (`READWRITE`).
- The remaining-time estimate only counted down 1 min/min in the first minutes of a run (no early load correction seen), so a test start to measure the load was rejected (heat lost during a long pause, uncertain remote resume).
- Estimates: Cotton 16380 s (4:33), Towels 11520 s, Synthetic 4620 s, EcoCotton 15900 s. `LoadRecommendation` (27138) is the maximum load per program (Cotton 9000, Synthetic 3500), not a measured load.
- Useful uids: 552 OperationState (0 Inactive, 1 Ready, 3 Run, 4 Pause, 8 Aborting), 527 DoorState (0 Open, 1 Closed), 539 PowerState, 257 SelectedProgram, 256 ActiveProgram, 531 EstimatedTotalProgramTime, 551 FinishInRelative, 544 RemainingProgramTime, 542 ProgramProgress, 545 ProgramAborted, 520 ApplianceDateTime.

## Scripts
- `dryer_scheduler.py -l info -c dryer_config.json [--dry-run]`, run as systemd service `dryer_scheduler.service` (SIGINT stop, restart on failure). Logs to stdout/journal; timestamps only when not under systemd (`JOURNAL_STREAM`).
- `dryer_scheduler.py -c dryer_config.json -p HOURS`: tests the price query and plan without the dryer.
- `hc_dryer_test.py -c dryer_config.json -t 60`: prints values, live changes, programs and all features with "Remote" in the name.
- Config is JSON5 (`dryer_config_example.json`). Needs the `json5` package and PyMySQL or mysql-connector-python.
- Versions: dryer_scheduler.py 2026-12-05f, homeconnect_local.py 2026-12-05b, hc_dryer_test.py 2026-12-05.

## Scheduler logic
- Trigger: `trigger_feature` → `trigger_value` (`BSH.Common.Status.RemoteControlStartAllowed` = true) while the dryer is Ready; also when Remote Start is already enabled at (re)connect (door closed, program selected).
- Duration: `EstimatedTotalProgramTime` of the selected program.
- Prices: table `electricity_prices` (15-min slots, `datetime_from`, `datetime_to` in UTC, all-in price `cost_kWh_total`; filled around noon for ~36 h ahead). Table/columns configurable, names validated before use in SQL.
- Plan: every FinishInRelative value (multiple of the feature's stepSize, ≥ duration, ≤ max_wait_hours and the feature max) is scored on the average price over the run; cheapest wins, ties → earliest.
- Delay only when the whole run saves at least `min_saving_eur` versus starting now; kWh of a run = `average_power_kw` (0.4, rough guess for a heat pump dryer) × duration. Typical saving seen: about 0.10 EUR/kWh × 1.8 kWh ≈ EUR 0.20 for Cotton, so the threshold mainly decides whether avoiding a peak is worth the wait.
- Start: POST `/ro/activeProgram` with the selected program and `FinishInRelative` → the dryer waits itself (DelayedStart; robust if the script stops). `copy_options` can send the panel options along.
- Status (logged at INFO when it changes, optional JSON `status_file`): offline, off, no_program, door_open, no_remote, planning, dry_run, delayed, run, pause, action, finished, error.
- Mails: planned start/finish with saving in EUR, finished (estimated vs actual duration, Last.Time.Effective and Last.Energy.Consumed raw), cancelled, start refused, selected events becoming Present. Also logged: "Run finished: program, estimated, actual, dryer time, energy" (also for runs started on the dryer itself).
- Dryer clock (local time) corrected on connect only when more than 60 s off and time-server sync is off.
- Expected finish during a run (now + RemainingProgramTime) logged at INFO at the first estimate, and again whenever it moves 10 min or more compared with the plan or the last logged value (sensor drying, pauses).

## Open points
- Units of `Last.Time.Effective` and `Last.Energy.Consumed` to be confirmed from the first finish mails; then calibrate `average_power_kw`.
- Later: learn duration and kWh per program from the run history (median actual) and start the dryer at the cheap moment based on the learned duration.
- Ideas not done: minimum saving per hour of waiting instead of a fixed amount; current slot price in log and mail next to the run average.
