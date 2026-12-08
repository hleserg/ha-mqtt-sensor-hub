#!/usr/bin/env python3
"""MQTT-мост для голосовых объявлений и тихой индикации на ленте Мары.

Слушает ``ha/mara/say`` (VoxCPM2 через ``~/mask/say.py``) и ``ha/mara/strip``
(тихие команды ``сектор`` / ``лента`` на ``mara-eyes`` 192.168.20.102:9997) на
брокере Mosquitto (``doctor``), публикует статус в ``own/mara_say/*``.
"""
import json
import os
from pathlib import Path
import queue
import signal
import socket
import subprocess
import sys
import threading
import time

import paho.mqtt.client as mqtt

MASK_DIR = Path.home() / "mask"
SAY_SCRIPT = MASK_DIR / "say.py"
TALKING_FILE = MASK_DIR / "talking"
RINGING_FILE = MASK_DIR / "ringing"
ENV_FILE = Path.home() / ".config" / "mara-mqtt.env"

TOPIC_CMD = "ha/mara/say"
TOPIC_STRIP = "ha/mara/strip"
TOPIC_STATUS = "own/mara_say/status"
TOPIC_LAST = "own/mara_say/last"
TOPIC_STRIP_LAST = "own/mara_say/strip_last"

EYE_HOST = os.getenv("MARA_EYE", "192.168.20.102")
EYE_PORT = int(os.getenv("MARA_EYE_PORT", "9997"))

CLIENT_ID = "mara-ha-announcer"
STALE_SEC = 120.0
BUSY_WAIT_SEC = 25.0


def load_env(path: Path) -> dict:
    cfg = {}
    if not path.exists():
        raise FileNotFoundError(f"Missing config file: {path}")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def log(msg: str) -> None:
    print(f"[{time.strftime('%F %T')}] {msg}", flush=True)


def _deadline_active(path: Path) -> bool:
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return False
        return float(raw) > time.time()
    except (OSError, ValueError):
        return False


def wait_until_idle(stop_event: threading.Event) -> None:
    deadline = time.time() + BUSY_WAIT_SEC
    waited = False
    while not stop_event.is_set() and time.time() < deadline:
        if not (_deadline_active(TALKING_FILE) or _deadline_active(RINGING_FILE)):
            if waited:
                log("Mask is idle now, proceeding with announcement")
            return
        if not waited:
            log("Mask is currently talking/ringing, waiting before announcement")
            waited = True
        stop_event.wait(0.5)


def parse_payload(raw_bytes: bytes) -> dict:
    raw = raw_bytes.decode("utf-8", errors="replace").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    return {"text": raw}


def clamp_int(v, lo: int, hi: int, default: int) -> int:
    try:
        val = int(round(float(v)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def build_strip_command(item: dict):
    mode = str(item.get("mode") or "sector").strip().lower()
    if mode == "auto":
        return mode, "лента авто\n"
    if mode == "effect":
        effect = str(item.get("effect") or "авто").strip().lower()
        if effect not in ("авто", "выкл", "радуга", "костёр"):
            effect = "авто"
        if item.get("timer") is not None:
            t = clamp_int(item.get("timer"), 0, 3600, 0)
            if t > 0:
                return mode, f"лента {effect} {t}\n"
        return mode, f"лента {effect}\n"
    if mode == "sector":
        sector = str(item.get("sector") or "4").strip().lower()
        if sector not in ("1", "2", "3", "4", "все"):
            sector = "4"
        rgb = item.get("rgb")
        if isinstance(rgb, (list, tuple)) and len(rgb) == 3:
            r = clamp_int(rgb[0], 0, 255, 16)
            g = clamp_int(rgb[1], 0, 255, 110)
            b = clamp_int(rgb[2], 0, 255, 125)
        else:
            r, g, b = 16, 110, 125
        timer = clamp_int(item.get("timer"), 1, 300, 20)
        return mode, f"сектор {sector} {r} {g} {b} {timer}\n"
    return None, None


def main() -> int:
    cfg = load_env(ENV_FILE)
    host = cfg.get("MQTT_HOST", "192.168.1.51")
    port = int(cfg.get("MQTT_PORT", "1883"))
    user = cfg["MQTT_USER"]
    password = cfg["MQTT_PASS"]

    stop_event = threading.Event()
    work_q: "queue.Queue[dict]" = queue.Queue(maxsize=16)

    if hasattr(mqtt, "CallbackAPIVersion"):
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=CLIENT_ID,
            clean_session=True,
        )
    else:
        client = mqtt.Client(client_id=CLIENT_ID, clean_session=True)

    client.username_pw_set(user, password)
    client.will_set(TOPIC_STATUS, payload="offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def publish_receipt(status: str, source: str, text: str, rc: int = 0) -> None:
        payload = json.dumps(
            {
                "ts": int(time.time()),
                "status": status,
                "rc": rc,
                "source": source,
                "text": text[:160],
            },
            ensure_ascii=False,
        )
        client.publish(TOPIC_LAST, payload=payload, qos=1, retain=True)

    def publish_strip_receipt(status: str, cmd: str, reason: str) -> None:
        payload = json.dumps(
            {
                "ts": int(time.time()),
                "status": status,
                "cmd": cmd.strip(),
                "reason": reason[:80],
            },
            ensure_ascii=False,
        )
        client.publish(TOPIC_STRIP_LAST, payload=payload, qos=1, retain=True)

    def handle_strip_message(item: dict) -> None:
        ts = item.get("ts")
        if ts is not None:
            try:
                age = time.time() - float(ts)
                if age > STALE_SEC:
                    log(f"[strip] skipping stale message ({age:.1f}s old)")
                    return
            except (TypeError, ValueError):
                pass
        mode, cmd = build_strip_command(item)
        if not cmd:
            log(f"[strip] unsupported mode in payload: {item}")
            return
        reason = str(item.get("reason") or "ha")[:80]
        dry_run = bool(item.get("dry_run", False))

        if mode != "auto" and (_deadline_active(TALKING_FILE) or _deadline_active(RINGING_FILE)):
            log(f"[strip-skip] mask busy, reason={reason}")
            publish_strip_receipt("skipped_busy", cmd, reason)
            return
        if dry_run:
            log(f"[strip dry-run] reason={reason} cmd={cmd.strip()}")
            publish_strip_receipt("dry_run", cmd, reason)
            return
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.sendto(cmd.encode("utf-8"), (EYE_HOST, EYE_PORT))
            log(f"[strip] reason={reason} cmd={cmd.strip()}")
            publish_strip_receipt("ok", cmd, reason)
        except OSError as exc:
            log(f"[strip] UDP send error: {exc}")
            publish_strip_receipt("error", cmd, reason)

    def worker() -> None:
        while not stop_event.is_set():
            try:
                item = work_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                source = str(item.get("source") or "ha")
                dry_run = bool(item.get("dry_run", False))
                ts = item.get("ts")
                if ts is not None:
                    try:
                        age = time.time() - float(ts)
                        if age > STALE_SEC:
                            log(f"Skipping stale message ({age:.1f}s old) from {source}")
                            continue
                    except (TypeError, ValueError):
                        pass

                if dry_run:
                    log(f"[dry-run] source={source} text={text[:80]}")
                    publish_receipt("dry_run", source, text, rc=0)
                    continue

                wait_until_idle(stop_event)
                if stop_event.is_set():
                    break

                log(f"Speaking source={source}: {text[:80]}")
                proc = subprocess.run(
                    ["/usr/bin/python3", str(SAY_SCRIPT), text],
                    timeout=90,
                    capture_output=True,
                    text=True,
                )
                status = "ok" if proc.returncode == 0 else "error"
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or "").strip()
                    log(f"say.py failed rc={proc.returncode}: {err[:200]}")
                publish_receipt(status, source, text, rc=proc.returncode)
            except Exception as exc:
                log(f"Worker error: {exc}")
            finally:
                work_q.task_done()

    def on_connect(client_obj, userdata, flags, reason_code, properties=None) -> None:
        rc = getattr(reason_code, "value", reason_code)
        if rc == 0:
            log(f"Connected to MQTT {host}:{port}, subscribing {TOPIC_CMD}, {TOPIC_STRIP}")
            client_obj.publish(TOPIC_STATUS, payload="online", qos=1, retain=True)
            client_obj.subscribe(TOPIC_CMD, qos=1)
            client_obj.subscribe(TOPIC_STRIP, qos=1)
        else:
            log(f"MQTT connect failed rc={rc}")

    def on_disconnect(client_obj, userdata, *args) -> None:
        log("Disconnected from MQTT broker")

    def on_message(client_obj, userdata, msg) -> None:
        item = parse_payload(msg.payload)
        if not item:
            return
        if msg.topic == TOPIC_STRIP:
            handle_strip_message(item)
            return
        if not item.get("text"):
            return
        try:
            work_q.put_nowait(item)
        except queue.Full:
            log("Announcement queue full, dropping incoming message")

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    def handle_sig(signum, frame) -> None:
        log(f"Received signal {signum}, shutting down")
        stop_event.set()
        try:
            info = client.publish(TOPIC_STATUS, payload="offline", qos=1, retain=True)
            info.wait_for_publish(timeout=2.0)
        except Exception:
            pass
        try:
            client.disconnect()
        except Exception:
            pass

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    t = threading.Thread(target=worker, name="announcer-worker", daemon=True)
    t.start()

    while not stop_event.is_set():
        try:
            client.connect(host, port, keepalive=30)
            client.loop_forever(retry_first_connection=True)
        except Exception as exc:
            if stop_event.is_set():
                break
            log(f"MQTT loop error: {exc}; retrying in 5s")
            stop_event.wait(5.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
