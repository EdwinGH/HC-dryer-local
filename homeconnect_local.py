#!/usr/bin/env python3
#
# Local Home Connect client (Bosch/Siemens appliances, no cloud)
# - TLS-PSK + WebSocket using only the Python standard library (Python 3.13+)
# - Uses the devices.json from the Home Connect Profile Downloader (hcpy format)
# - Message protocol as implemented by hcpy (github.com/hcpy2-0/hcpy)
#
# Author: E Zuidema
#
# Release 2026-12-05 Initial version (functions only, state kept in a dict)
# Release 2026-12-05b Take values from /ro/descriptionChange too (RemoteControlStartAllowed)
#
# To Do:
# * AES appliances (port 80) are not supported, only TLS-PSK (port 443)

progname = "homeconnect_local.py"
version  = "2026-12-05b"

import base64
import json
import logging
import os
import socket
import ssl
import struct
import time

# Same identity and client name/ID as hcpy, known to work with the appliances
PSK_IDENTITY = "HCCOM_Local_App"
DEVICE_NAME = "hcpy"
DEVICE_ID = "0badcafe"

# Send a ping after this many idle seconds, give up after DEAD_TIMEOUT
PING_INTERVAL = 60
DEAD_TIMEOUT = 180

log = logging.getLogger("homeconnect")


# ---------------------------------------------------------------- WebSocket

def ws_open(host, psk, port=443):
  # TLS-PSK connection plus WebSocket handshake; returns the ws state dict
  context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
  context.check_hostname = False
  context.verify_mode = ssl.CERT_NONE
  context.maximum_version = ssl.TLSVersion.TLSv1_2
  context.set_ciphers("PSK")
  context.set_psk_client_callback(lambda hint: (PSK_IDENTITY, psk))
  raw = socket.create_connection((host, port), timeout=10)
  try:
    sock = context.wrap_socket(raw)
  except Exception:
    raw.close()
    raise
  ws = {"sock": sock, "buffer": b"", "fragments": b"", "last_rx": time.monotonic()}
  try:
    ws_handshake(ws, host)
  except Exception:
    sock.close()
    raise
  return ws


def ws_handshake(ws, host):
  key = base64.b64encode(os.urandom(16)).decode()
  request = (
    "GET /homeconnect HTTP/1.1\r\n"
    f"Host: {host}\r\n"
    "Upgrade: websocket\r\n"
    "Connection: Upgrade\r\n"
    f"Sec-WebSocket-Key: {key}\r\n"
    "Sec-WebSocket-Version: 13\r\n"
    f"Origin: https://{host}\r\n"
    "\r\n"
  )
  ws["sock"].sendall(request.encode())
  while b"\r\n\r\n" not in ws["buffer"]:
    chunk = ws["sock"].recv(4096)
    if not chunk:
      raise ConnectionError("Connection closed during WebSocket handshake")
    ws["buffer"] += chunk
  header, ws["buffer"] = ws["buffer"].split(b"\r\n\r\n", 1)
  status = header.split(b"\r\n")[0].decode(errors="replace")
  if " 101 " not in status:
    raise ConnectionError(f"WebSocket handshake failed: {status}")
  ws["last_rx"] = time.monotonic()


def ws_send_frame(ws, opcode, payload):
  header = bytes([0x80 | opcode])
  length = len(payload)
  # Client frames must always be masked
  if length < 126:
    header += bytes([0x80 | length])
  elif length < 65536:
    header += bytes([0x80 | 126]) + struct.pack("!H", length)
  else:
    header += bytes([0x80 | 127]) + struct.pack("!Q", length)
  mask = os.urandom(4)
  masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
  ws["sock"].sendall(header + mask + masked)


def ws_send_text(ws, text):
  ws_send_frame(ws, 0x1, text.encode())


def ws_close(ws):
  try:
    ws_send_frame(ws, 0x8, b"")
  except OSError:
    pass
  try:
    ws["sock"].close()
  except OSError:
    pass


def ws_parse_frame(ws):
  # Returns (fin, opcode, payload) once a complete frame is buffered, else None
  buf = ws["buffer"]
  if len(buf) < 2:
    return None
  pos = 2
  length = buf[1] & 0x7F
  if length == 126:
    if len(buf) < 4:
      return None
    length = struct.unpack("!H", buf[2:4])[0]
    pos = 4
  elif length == 127:
    if len(buf) < 10:
      return None
    length = struct.unpack("!Q", buf[2:10])[0]
    pos = 10
  mask = None
  if buf[1] & 0x80:
    if len(buf) < pos + 4:
      return None
    mask = buf[pos:pos + 4]
    pos += 4
  if len(buf) < pos + length:
    return None
  payload = buf[pos:pos + length]
  if mask:
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
  ws["buffer"] = buf[pos + length:]
  return bool(buf[0] & 0x80), buf[0] & 0x0F, payload


def ws_recv_text(ws, timeout):
  # Returns the next text message, or None when the timeout expires
  deadline = time.monotonic() + timeout
  while True:
    frame = ws_parse_frame(ws)
    if frame:
      ws["last_rx"] = time.monotonic()
      fin, opcode, payload = frame
      if opcode == 0x9:
        ws_send_frame(ws, 0xA, payload)
      elif opcode == 0x8:
        raise ConnectionError("Appliance closed the connection")
      elif opcode in (0x0, 0x1, 0x2):
        ws["fragments"] += payload
        if fin:
          message, ws["fragments"] = ws["fragments"], b""
          return message.decode()
      continue
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      return None
    ws["sock"].settimeout(remaining)
    try:
      chunk = ws["sock"].recv(65536)
    except (socket.timeout, TimeoutError):
      return None
    if not chunk:
      raise ConnectionError("Connection closed by appliance")
    ws["buffer"] += chunk


# ---------------------------------------------------------------- Home Connect

def short_name(name):
  # "LaundryCare.Dryer.Program.Towels.Towels.Towels" -> "Towels"
  return str(name).split(".")[-1]


def hc_new(device, host=None, on_ready=None, on_change=None):
  # Appliance state dict. on_ready(hc) is called once all current values are
  # known, on_change(hc, name, value, old_value) for every changed value.
  if "iv" in device:
    raise ValueError("AES appliances (port 80) are not supported, only TLS-PSK (port 443)")
  hc = {
    "device": device,
    "host": host or device["host"],
    "features": device["features"],
    "uids": {f["name"]: int(uid) for uid, f in device["features"].items()},
    "psk": base64.urlsafe_b64decode(device["key"] + "==="),
    "on_ready": on_ready,
    "on_change": on_change,
    "ws": None,
  }
  hc_reset(hc)
  return hc


def hc_reset(hc):
  hc["session_id"] = None
  hc["tx_msg_id"] = None
  hc["services"] = {}
  hc["values"] = {}
  hc["raw"] = {}
  hc["pending"] = {}
  hc["ready"] = False
  hc["last_ping"] = time.monotonic()


def hc_connect(hc):
  hc_close(hc)
  ws = ws_open(hc["host"], hc["psk"])
  # Keep the last known values until a new connection actually succeeds
  hc_reset(hc)
  hc["ws"] = ws


def hc_close(hc):
  if hc["ws"]:
    ws_close(hc["ws"])
    hc["ws"] = None
  hc["ready"] = False


def hc_poll(hc, timeout=1.0):
  # Handle at most one message; raises ConnectionError when the link is dead
  ws = hc["ws"]
  text = ws_recv_text(ws, timeout)
  if text is not None:
    hc_handle(hc, json.loads(text))
  now = time.monotonic()
  idle = now - ws["last_rx"]
  if idle > DEAD_TIMEOUT:
    raise ConnectionError(f"No data from appliance for {int(idle)} s")
  if idle > PING_INTERVAL and now - hc["last_ping"] > PING_INTERVAL:
    ws_send_frame(ws, 0x9, b"hc")
    hc["last_ping"] = now


def hc_uid(hc, name):
  return hc["uids"].get(name)


def hc_feature(hc, name):
  uid = hc["uids"].get(name)
  return None if uid is None else hc["features"].get(str(uid))


def hc_value(hc, name, default=None):
  return hc["values"].get(name, default)


def hc_raw_value(hc, name, default=None):
  return hc["raw"].get(hc["uids"].get(name), default)


def hc_send(hc, resource, action="GET", data=None, version=1, callback=None):
  # Like hcpy: once services are known, the advertised service version wins
  service = resource.split("/")[1]
  if service in hc["services"]:
    version = hc["services"][service]["version"]
  msg_id = hc["tx_msg_id"]
  msg = {
    "sID": hc["session_id"],
    "msgID": msg_id,
    "resource": resource,
    "version": version,
    "action": action,
  }
  if data is not None:
    msg["data"] = data if isinstance(data, list) else [data]
  if callback:
    hc["pending"][msg_id] = callback
  log.debug("-> %s", msg)
  ws_send_text(hc["ws"], json.dumps(msg))
  hc["tx_msg_id"] += 1
  return msg_id


def hc_set_value(hc, name, value, callback=None):
  data = {"uid": hc["uids"][name], "value": value}
  return hc_send(hc, "/ro/values", "POST", data, callback=callback)


def hc_start_program(hc, program_uid, options=None, callback=None):
  data = {"program": int(program_uid)}
  if options:
    data["options"] = options
  return hc_send(hc, "/ro/activeProgram", "POST", data, callback=callback)


def hc_reply(hc, msg, data):
  ws_send_text(hc["ws"], json.dumps({
    "sID": msg["sID"],
    "msgID": msg["msgID"],
    "resource": msg["resource"],
    "version": msg["version"],
    "action": "RESPONSE",
    "data": [data],
  }))


def hc_decode(hc, uid, value):
  feature = hc["features"].get(str(uid))
  if feature is None:
    return f"uid:{uid}", value
  name = feature["name"]
  if "values" in feature:
    value = feature["values"].get(str(value), value)
  elif feature.get("refCID") == "01" and feature.get("refDID") == "00":
    value = str(value).lower() in ("1", "true", "on")
  elif name.endswith("Program") and str(value) in hc["features"]:
    value = hc["features"][str(value)]["name"]
  return name, value


def hc_store_values(hc, items, notify):
  for item in items:
    if "value" not in item:
      continue
    uid = int(item["uid"])
    name, value = hc_decode(hc, uid, item["value"])
    old = hc["values"].get(name)
    hc["raw"][uid] = item["value"]
    hc["values"][name] = value
    if notify and old != value and hc["on_change"]:
      hc["on_change"](hc, name, value, old)


def hc_store_descriptions(hc, items):
  # Description changes update access/limits, and may also carry a new value
  # (the dryer reports e.g. RemoteControlStartAllowed this way, not via /ro/values)
  value_items = []
  for item in items:
    feature = hc["features"].get(str(item.get("uid")))
    if feature is None:
      continue
    for key in ("access", "available", "min", "max", "stepSize", "default"):
      if key in item:
        feature[key] = item[key]
    if "value" in item:
      # Values under a program parent are that program's defaults, not current values
      parent = hc["features"].get(str(item.get("parentUID")), {})
      if ".Program." not in parent.get("name", ""):
        value_items.append(item)
  hc_store_values(hc, value_items, notify=hc["ready"])


def hc_handle(hc, msg):
  log.debug("<- %s", msg)
  resource = msg.get("resource", "")
  action = msg.get("action", "")
  data = msg.get("data", [])

  if action == "RESPONSE" and msg.get("msgID") in hc["pending"]:
    callback = hc["pending"].pop(msg["msgID"])
    callback(msg)

  if "code" in msg:
    log.warning("Appliance returned error %s for %s %s", msg["code"], action, resource)
    return

  if resource == "/ei/initialValues":
    hc["session_id"] = msg["sID"]
    hc["tx_msg_id"] = data[0]["edMsgID"]
    hc_reply(hc, msg, {
      "deviceType": 2 if msg["version"] == 1 else "Application",
      "deviceName": DEVICE_NAME,
      "deviceID": DEVICE_ID,
    })
    hc_send(hc, "/ci/services")

  elif resource == "/ci/services" and action == "RESPONSE":
    hc["services"] = {s["service"]: s for s in data}
    if "iz" in hc["services"]:
      hc_send(hc, "/iz/info")
    else:
      nonce = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
      hc_send(hc, "/ci/authentication", data={"nonce": nonce}, version=2)
      hc_send(hc, "/ci/info")
    hc_send(hc, "/ei/deviceReady", action="NOTIFY", version=2)
    if "ni" in hc["services"]:
      hc_send(hc, "/ni/info")
    hc_send(hc, "/ro/allMandatoryValues")
    hc_send(hc, "/ro/allDescriptionChanges")

  elif resource in ("/ci/info", "/iz/info", "/ni/info") and action == "RESPONSE":
    for item in data:
      log.debug("%s: %s", resource, item)
    hc.setdefault("info", {}).update(data[0] if data else {})

  elif resource == "/ro/allMandatoryValues" and action == "RESPONSE":
    hc_store_values(hc, data, notify=False)
    hc["ready"] = True
    if hc["on_ready"]:
      hc["on_ready"](hc)

  elif resource == "/ro/values" and action == "NOTIFY":
    hc_store_values(hc, data, notify=hc["ready"])

  elif resource in ("/ro/allDescriptionChanges", "/ro/descriptionChange"):
    hc_store_descriptions(hc, data)