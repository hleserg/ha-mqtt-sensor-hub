#!/usr/bin/env python3
"""MQTT-мост для голосовых объявлений Home Assistant через Мару (VoxCPM2).

Слушает топик ``ha/mara/say`` на брокере Mosquitto (``doctor``), публикует
LWT/статус в ``own/mara_say/status`` и результат последнего объявления в
``own/mara_say/last``, а живые фразы передаёт в ``~/mask/say.py``.
"""
import json
import os
from pathlib import Path
import queue
import signal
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
TOPIC_STATUS = "own/mara_say/status"
TOPIC_LAST = "own/mara_say/last"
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
            log(f"Connected to MQTT {host}:{port}, subscribing {TOPIC_CMD}")
            client_obj.publish(TOPIC_STATUS, payload="online", qos=1, retain=True)
            client_obj.subscribe(TOPIC_CMD, qos=1)
        else:
            log(f"MQTT connect failed rc={rc}")

    def on_disconnect(client_obj, userdata, *args) -> None:
        log("Disconnected from MQTT broker")

    def on_message(client_obj, userdata, msg) -> None:
        item = parse_payload(msg.payload)
        if not item.get("text"):
            return
        try:
            work_q.put_nowait(item)
        except queue.Full:
            log("Announcement queue full, dropping oldest/incoming message")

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
