# Home Connect dryer scheduler (local, dynamic electricity prices)

Starts a Siemens (Bosch/Siemens Home Connect) dryer at the cheapest moment, based on dynamic electricity prices in a MySQL table. Fully local: after the one-time pairing, no Home Connect cloud or app is needed.

## How it works

1. Load the dryer, choose the program, close the door and press **"Bedien via app"** (Remote Start). Do not press Start.
2. The script sees Remote Start, reads the selected program and its estimated duration, and reads the prices.
3. It picks the finish time with the lowest average price over the run, within `max_wait_hours`, but only delays when the whole run saves at least `min_saving_eur`.
4. It starts the program with a delayed finish (`FinishInRelative`), so the dryer itself does the waiting, also if the script stops.
5. It mails the planned start and finish, the actual finish (with estimated versus actual duration), cancels and events such as a full condensate container. The current status is logged and optionally written to a JSON file.

## Requirements

- Python 3.13 or newer (TLS-PSK support in the standard `ssl` module)
- Python packages `json5` and `PyMySQL` (or `mysql-connector-python`)
- The dryer paired once with the Home Connect app and reachable on your network
- A MySQL table with one row per price slot: slot start, slot end and price per kWh
- Tested with a Siemens WQ46H2CLNL (heat pump dryer, firmware 3.13.0.3). Appliances that use AES on port 80 instead of TLS-PSK on port 443 are not supported.

## Setup

1. Pair the dryer once with the Home Connect app.
2. Download its keys and feature table with the [Home Connect Profile Downloader](https://github.com/bruestel/homeconnect-profile-downloader) (Windows app) and save them in hcpy format as `devices.json`. Keep this file private: it contains the dryer's keys.
3. Copy `dryer_config_example.json` to `dryer_config.json`, fill in the dryer's IP address, database and mail settings, and protect it: `chmod 600 dryer_config.json`.
4. Test the connection; press "Bedien via app" while it listens:
   ```
   python3 hc_dryer_test.py -c dryer_config.json -t 60
   ```
5. Test the price query with a plan for a 3-hour program:
   ```
   python3 dryer_scheduler.py -c dryer_config.json -p 3
   ```
6. Do a dry run (plans and mails, but does not start the dryer):
   ```
   python3 dryer_scheduler.py -c dryer_config.json -l debug --dry-run
   ```
7. Install the service (adjust user and paths first):
   ```
   sudo cp dryer-scheduler.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now dryer-scheduler
   journalctl -u dryer-scheduler -f
   ```

## Blocking the cloud (optional)

The scheduler only needs the local network. Once `devices.json` is downloaded, the dryer's internet access can be blocked on the router. Example for a Linux router with firewalld, where the dryer's network is zone `internal` and the internet side zone `public` (replace `DRYER_IP`):

```
sudo firewall-cmd --permanent --new-policy dryer-no-cloud
sudo firewall-cmd --permanent --policy dryer-no-cloud --add-ingress-zone internal
sudo firewall-cmd --permanent --policy dryer-no-cloud --add-egress-zone public
sudo firewall-cmd --permanent --policy dryer-no-cloud --set-priority -100
sudo firewall-cmd --permanent --policy dryer-no-cloud --add-rich-rule='rule family="ipv4" source address="DRYER_IP" drop'
sudo firewall-cmd --reload
```

Block by the dryer's address, not by the cloud server addresses (those are AWS addresses and can change). Power-cycle the dryer once afterwards to end the existing cloud connection. The dryer keeps retrying its cloud and NTP servers; that is harmless. Optionally redirect its NTP requests to a local NTP server (`firewall-cmd --permanent --zone=internal --add-forward-port=port=123:proto=udp:toport=123` plus `--add-service=ntp`). Without the cloud there are no firmware updates and the Home Connect app no longer works; to undo, delete the policy and reload. After a power cut the dryer clock is wrong (no NTP time on the display); the scheduler corrects it when it connects.

## Files

| File | Purpose |
|---|---|
| `dryer_scheduler.py` | The scheduler (`-c` config, `-l debug/info/warning`, `-p HOURS`, `--dry-run`) |
| `homeconnect_local.py` | Local Home Connect client: TLS-PSK + WebSocket, standard library only |
| `hc_dryer_test.py` | Connection test: values, live changes, programs, Remote Start features |
| `dryer_config_example.json` | Example configuration (JSON5, with comments) |
| `dryer-scheduler.service` | systemd unit |
| `dryer-scheduler-design.md` | Design notes and observed dryer behaviour |

## Credits

- [hcpy](https://github.com/hcpy2-0/hcpy): the local Home Connect protocol this client follows
- [Home Connect Profile Downloader](https://github.com/bruestel/homeconnect-profile-downloader): downloading the appliance keys

Not affiliated with BSH, Siemens or Bosch. Use at your own risk.
