#!/usr/bin/python3
"""Состояние компьютера -> MQTT (own/<id>/<metric>, MQTT.md §14).

Один файл на все машины стека: Linux (systemd), macOS (LaunchAgent), Windows
(Планировщик). Чего на машине нет (vcgencmd, UPS BetaPi, nvidia-smi, датчики температуры
на mac/Windows) — просто не публикуется.

Настройки — переменные окружения или файл KEY=VALUE первым аргументом
(пример: tools/host-mqtt.env.example). Зависимости: paho-mqtt (1.6+), psutil.
"""
import json, os, platform, signal, subprocess, sys, time
from datetime import datetime, timezone

for path in [a for a in sys.argv[1:] if a != "--selftest"]:
    for line in open(path, encoding="utf-8"):
        k, sep, v = line.strip().partition("=")
        if sep and not k.startswith("#"):
            os.environ.setdefault(k.strip(), v.strip())

import psutil

HOST = os.environ.get("MQTT_HOST", "192.168.1.51")
PORT = int(os.environ.get("MQTT_PORT", "1883"))
USER = os.environ.get("MQTT_USER", platform.node().split(".")[0].lower())
PASS = os.environ.get("MQTT_PASS", "")
BASE = "own/" + os.environ.get("MQTT_ID", USER)
INTERVAL = int(os.environ.get("INTERVAL_S", "30"))
BOARD = os.environ.get("BOARD", platform.system().lower())
DISK = os.environ.get("DISK_PATH", "C:\\" if os.name == "nt" else "/")
# имена чипов hwmon: первый найденный — температура CPU
CPU_SENSORS = os.environ.get("CPU_SENSORS", "cpu_thermal,coretemp,k10temp").split(",")
UPS_STATE = os.environ.get("X1202_STATE", "/run/x1202-guard/state.json")
UPS_MAX_AGE = int(os.environ.get("UPS_MAX_AGE_S", "60"))


def temps():
    """cpu_temperature, nvme_temperature (самый горячий из NVMe); только Linux."""
    t = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
    cpu = next((t[n][0].current for n in CPU_SENSORS if t.get(n)), None)
    nvme = max((s.current for s in t.get("nvme", []) if s.label in ("", "Composite")), default=None)
    return {"cpu_temperature": cpu and round(cpu, 1), "nvme_temperature": nvme and round(nvme, 1)}


def vcgencmd(*args):
    try:
        return subprocess.run(["vcgencmd", *args], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def parse_ext5v(out):
    # "     EXT5V_V volt(24)=5.16570000V"
    return round(float(out.split("=")[1].rstrip("V\n")), 2) if "=" in out else None


def parse_throttled(out):
    # "throttled=0x50005"
    return int(out.split("=")[1], 16) if "=" in out else None


def parse_nvidia(out):
    # "1, 1962, 16303, 53, 25.44" -- первая видеокарта
    try:
        util, used, total, temp, power = (float(x) for x in out.splitlines()[0].split(","))
    except (IndexError, ValueError):
        return {}
    return {"gpu_used_pct": util, "gpu_mem_used_pct": round(100 * used / total, 1),
            "gpu_temp": temp, "gpu_power_w": round(power, 1)}


def nvidia():
    try:
        return parse_nvidia(subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, subprocess.TimeoutExpired):
        return {}


def ups(now):
    """ac_ok/battery_* из файла x1202-guard (BetaPi); устаревший файл = данных нет."""
    try:
        s = json.load(open(UPS_STATE))
    except (OSError, ValueError):
        return {}
    if now - s.get("ts", 0) > UPS_MAX_AGE:
        return {}
    return {"ac_ok": int(s["ac_ok"]), "battery_voltage": s["volt"], "battery_pct": s["pct"]}


_GAME_LIB_MARKERS = (
    "\\steamapps\\common\\",
    "\\epic games\\",
    "\\ea games\\",
    "\\xboxgames\\",
    "\\vkplay\\",
    "\\riot games\\",
    ":\\games\\",
)
_GAME_SKIP_DIRS = {
    "steamvr", "steamworks shared", "mixedrealityvrdriver",
    "wallpaper_engine", "lossless scaling", "launcher",
    "epic online services", "directxredist", "riot client", "vanguard",
}
_GAME_SKIP_EXE_PARTS = (
    "unins", "crash", "redist", "vc_redist", "vcredist", "dxsetup",
    "helper", "report", "update", "webhelper", "cef", "setup", "install",
    "awesomium", "overlay", "launcher", "easyanticheat", "eac_", "battleye",
    "beservice", "steamerror", "bspzip", "hammer", "hlmv", "studiomdl",
    "gmad", "vpk", "vtex", "vbsp", "vrad", "vvis", "captioncompiler",
    "shadercompile", "splitskybox", "elementviewer", "mksheet", "demoinfo",
    "vtf2tga", "hlfaceposer", "gmpublish", "dmxconvert", "dmxedit",
)


def classify_game(name, exe, cmdline):
    """Return game display name for a Windows process, or None."""
    nl = (name or "").lower()
    if nl in ("javaw.exe", "java.exe"):
        cmd = " ".join(cmdline or ()).lower()
        return "Minecraft" if "minecraft" in cmd else None
    if nl == "minecraft.windows.exe":
        return "Minecraft"
    if nl in ("robloxplayerbeta.exe", "robloxplayer.exe"):
        return "Roblox"
    if not exe:
        return None
    el = exe.lower().replace("/", "\\")
    for marker in _GAME_LIB_MARKERS:
        idx = el.find(marker)
        if idx == -1:
            continue
        rest = exe[idx + len(marker):].replace("/", "\\")
        game_dir = rest.split("\\", 1)[0]
        gdl = game_dir.lower()
        if not game_dir or gdl in _GAME_SKIP_DIRS or gdl.startswith(("proton", "steamlinuxruntime")):
            return None
        if any(part in nl for part in _GAME_SKIP_EXE_PARTS):
            return None
        return game_dir
    return None


def running_games():
    """Comma-separated running games on Windows, or 'none'."""
    if os.name != "nt":
        return None
    found = set()
    for proc in psutil.process_iter(["name", "exe", "cmdline"]):
        try:
            info = proc.info
            g = classify_game(info.get("name"), info.get("exe"), info.get("cmdline"))
            if g:
                found.add(g)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return ", ".join(sorted(found)) if found else "none"


def collect():
    du = psutil.disk_usage(DISK)
    m = {
        "cpu_used_pct": psutil.cpu_percent(),  # среднее с прошлого вызова
        "disk_used_pct": du.percent,  # как df: без резерва root
        "disk_free_gb": round(du.free / 1e9, 1),
        "ram_used_pct": psutil.virtual_memory().percent,
        "load_1m": round(psutil.getloadavg()[0], 2),
        "ext5v_voltage": parse_ext5v(vcgencmd("pmic_read_adc", "EXT5V_V")),
        "throttled": parse_throttled(vcgencmd("get_throttled")),
    }
    m.update(temps())
    m.update(ups(time.time()))
    m.update(nvidia())
    if os.name == "nt":
        m["game_running"] = running_games()
    return {k: v for k, v in m.items() if v is not None}


def selftest():
    assert parse_ext5v("     EXT5V_V volt(24)=5.16570000V\n") == 5.17
    assert parse_ext5v("") is None
    assert parse_throttled("throttled=0x50005\n") == 0x50005
    assert parse_throttled("") is None
    assert parse_nvidia("1, 1962, 16303, 53, 25.44\n") == {
        "gpu_used_pct": 1, "gpu_mem_used_pct": 12.0, "gpu_temp": 53, "gpu_power_w": 25.4}
    assert parse_nvidia("") == {} and parse_nvidia("[N/A], 1, 2, 3, 4") == {}
    global UPS_STATE
    UPS_STATE = "/nonexistent"
    assert ups(time.time()) == {}
    m = collect()
    assert classify_game("javaw.exe", "C:\\Java\\javaw.exe", ["-XX:HeapDumpPath=minecraft.exe"]) == "Minecraft"
    assert classify_game("java.exe", "C:\\Java\\java.exe", ["-jar", "mcp-bsl-context.jar"]) is None
    assert classify_game("gmod.exe", "C:\\Program Files (x86)\\Steam\\steamapps\\common\\GarrysMod\\gmod.exe", []) == "GarrysMod"
    assert classify_game("vrserver.exe", "C:\\Program Files (x86)\\Steam\\steamapps\\common\\SteamVR\\bin\\win64\\vrserver.exe", []) is None
    assert classify_game("Botanicula.exe", "C:\\Program Files\\Epic Games\\Botanicula\\Botanicula.exe", []) == "Botanicula"
    assert classify_game("EpicGamesLauncher.exe", "C:\\Program Files (x86)\\Epic Games\\Launcher\\EpicGamesLauncher.exe", []) is None
    assert classify_game("RobloxPlayerBeta.exe", "C:\\Roblox\\RobloxPlayerBeta.exe", []) == "Roblox"
    assert classify_game("steam.exe", "C:\\Program Files (x86)\\Steam\\steam.exe", []) is None
    assert {"cpu_used_pct", "disk_used_pct", "ram_used_pct"} <= m.keys(), m
    print(BASE, json.dumps(m))
    print("selftest ok")


def main():
    import paho.mqtt.client as mqtt
    cid = BASE.replace("/", "-")
    c = (mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
         if hasattr(mqtt, "CallbackAPIVersion") else mqtt.Client(client_id=cid))  # paho 1.6 в Ubuntu 24.04
    c.username_pw_set(USER, PASS)
    c.will_set(BASE + "/status", "offline", qos=1, retain=True)

    def on_connect(client, userdata, flags, rc, *props):  # rc: int (1.6) или ReasonCode (2.x)
        print(f"mqtt: подключение {rc}", flush=True)
        if rc == 0:
            client.publish(BASE + "/status", "online", qos=1, retain=True)
            client.publish(BASE + "/meta", json.dumps({
                "sensor_id": BASE.split("/")[1], "board": BOARD,
                "boot_time": datetime.fromtimestamp(psutil.boot_time(), timezone.utc).isoformat(timespec="seconds"),
            }), qos=1, retain=True)

    c.on_connect = on_connect
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    c.connect_async(HOST, PORT, keepalive=60)
    c.loop_start()
    last_game = None
    try:
        while True:
            if not c.is_connected():  # ждём связи, а не целый интервал
                time.sleep(1)
                continue
            metrics = collect()
            for k, v in metrics.items():
                c.publish(f"{BASE}/{k}", str(v), retain=True)
            if "game_running" in metrics:
                last_game = metrics["game_running"]
            c.publish(BASE + "/last_update",
                      datetime.now(timezone.utc).isoformat(timespec="seconds"), retain=True)
            if os.name == "nt":
                # Быстрый опрос игр (5 с): публикуем сразу при изменении, не ждём 30 с
                elapsed = 0
                while elapsed < INTERVAL:
                    step = min(5, INTERVAL - elapsed)
                    time.sleep(step)
                    elapsed += step
                    if c.is_connected():
                        g = running_games()
                        if g != last_game:
                            last_game = g
                            c.publish(f"{BASE}/game_running", g, retain=True)
            else:
                time.sleep(INTERVAL)
    finally:  # штатная остановка: LWT не сработает, offline пишем сами
        c.publish(BASE + "/status", "offline", qos=1, retain=True).wait_for_publish(5)
        c.disconnect()


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
