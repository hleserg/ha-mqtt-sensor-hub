#!/usr/bin/env python3
"""Поиск и запуск фильмов/сериалов (Lampa) и роликов (YouTube) на Mi TV Stick по ADB.

Работает внутри контейнера Home Assistant (`iot-homeassistant` на doctor,
где есть пакет `adb_shell`) или на хосте через `adb`.

Примеры:
  tv_play.py --source lampa --query "Интерстеллар"
  tv_play.py --source youtube --query "Интерстеллар трейлер"
  tv_play.py --demo
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request

TV_HOST = os.getenv("MARA_TV_HOST", "192.168.1.108")
TV_PORT = int(os.getenv("MARA_TV_PORT", "5555"))
ADB_KEYS = (
    os.getenv("MARA_TV_ADBKEY", "/config/tools/.tv_adbkey"),
    "/config/tools/.tv_adbkey",
    "/config/.storage/tv_adbkey",
    os.path.expanduser("~/.android/adbkey"),
    "/home/sergey/.android/adbkey",
)
ADB_BIN = "/home/sergey/Android/Sdk/platform-tools/adb"
UA_API = "MaraHomeAssistant/1.0"
UA_WEB = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"


def _http_get(url, headers=None, timeout=6.0):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": UA_API})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def _extract_tmdb_from_qids(qids, kind="auto"):
    if not qids:
        return []
    u = "https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode({
        "action": "wbgetentities",
        "ids": "|".join(qids[:10]),
        "props": "claims|labels|descriptions",
        "languages": "ru|en",
        "format": "json",
    })
    data = json.loads(_http_get(u))
    ents = data.get("entities") or {}
    cands = []
    for qid in qids:
        ent = ents.get(qid) or {}
        claims = ent.get("claims") or {}
        m_id = claims["P4947"][0].get("mainsnak", {}).get("datavalue", {}).get("value") if "P4947" in claims else None
        t_id = claims["P4983"][0].get("mainsnak", {}).get("datavalue", {}).get("value") if "P4983" in claims else None
        label = ((ent.get("labels") or {}).get("ru") or (ent.get("labels") or {}).get("en") or {}).get("value", "")
        desc = ((ent.get("descriptions") or {}).get("ru") or {}).get("value", "")
        if m_id and kind in ("auto", "movie"):
            cands.append({"media_type": "movie", "tmdb_id": str(m_id), "label": label, "desc": desc, "qid": qid})
        if t_id and kind in ("auto", "tv"):
            cands.append({"media_type": "tv", "tmdb_id": str(t_id), "label": label, "desc": desc, "qid": qid})
    return cands


def _wiki_qids(query):
    u = "https://ru.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "list": "search", "srsearch": query, "srlimit": "6", "format": "json",
    })
    res = json.loads(_http_get(u))
    titles = [x.get("title") for x in ((res.get("query") or {}).get("search") or []) if x.get("title")]
    if not titles:
        return []
    u2 = "https://ru.wikipedia.org/w/api.php?" + urllib.parse.urlencode({
        "action": "query", "titles": "|".join(titles[:6]), "prop": "pageprops", "ppprop": "wikibase_item", "format": "json",
    })
    pages = ((json.loads(_http_get(u2)).get("query") or {}).get("pages") or {})
    qids = []
    for p in pages.values():
        qid = (p.get("pageprops") or {}).get("wikibase_item")
        if qid and qid not in qids:
            qids.append(qid)
    return qids


def find_tmdb(query, kind="auto"):
    """Найти TMDB (movie/tv, id) по русскому названию через Wikidata + ru.wikipedia."""
    q = (query or "").strip()
    if not q:
        return None
    qids = []
    try:
        u = "https://www.wikidata.org/w/api.php?" + urllib.parse.urlencode({
            "action": "wbsearchentities", "search": q, "language": "ru", "uselang": "ru",
            "format": "json", "limit": "8",
        })
        hits = json.loads(_http_get(u)).get("search") or []
        qids = [h["id"] for h in hits if h.get("id")]
    except Exception:
        qids = []
    cands = []
    if qids:
        try:
            cands = _extract_tmdb_from_qids(qids, kind=kind)
        except Exception:
            cands = []
    if not cands:
        try:
            wq = _wiki_qids(q)
            if wq:
                cands = _extract_tmdb_from_qids(wq, kind=kind)
        except Exception:
            cands = []
    return cands[0] if cands else None


def find_youtube(query):
    """Найти первый videoId по запросу на YouTube."""
    q = (query or "").strip()
    if not q:
        return None
    u = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
    try:
        body = _http_get(u, headers={"User-Agent": UA_WEB, "Accept-Language": "ru-RU,ru;q=0.9"}, timeout=7.0)
        vids = re.findall(r'"videoId":"([a-zA-Z0-9_-]{11})"', body)
        seen = list(dict.fromkeys(vids))
        return seen[0] if seen else None
    except Exception:
        return None


def build_adb_command(source, query, kind="auto", tmdb_hit=..., yt_vid=...):
    """Собрать безопасную команду `am start ...` для Android TV / Mi TV Stick."""
    src = (source or "lampa").strip().lower()
    q = (query or "").strip()
    if not q:
        raise ValueError("пустой запрос")
    if src == "youtube":
        vid = find_youtube(q) if yt_vid is ... else yt_vid
        if vid:
            url = f"https://www.youtube.com/watch?v={vid}"
            meta = {"source": "youtube", "mode": "watch", "video_id": vid, "url": url}
        else:
            url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q)
            meta = {"source": "youtube", "mode": "search", "video_id": None, "url": url}
        cmd = f"am start -a android.intent.action.VIEW -d {shlex.quote(url)}"
        return cmd, meta

    hit = find_tmdb(q, kind=kind) if tmdb_hit is ... else tmdb_hit
    if hit:
        url = f"https://www.themoviedb.org/{hit['media_type']}/{hit['tmdb_id']}"
        cmd = f"am start -n top.rootu.lampa/.MainActivity -a android.intent.action.VIEW -d {shlex.quote(url)}"
        return cmd, {"source": "lampa", "mode": "card", **hit, "url": url}

    cmd = f"am start -n top.rootu.lampa/.MainActivity -a android.intent.action.SEARCH --es query {shlex.quote(q)}"
    return cmd, {"source": "lampa", "mode": "search", "query": q}


def _find_key():
    for k in ADB_KEYS:
        if k and os.path.exists(k):
            return k
    raise FileNotFoundError("ADB приватный ключ не найден")


def run_adb(shell_cmd, host=TV_HOST, port=TV_PORT):
    """Выполнить команду в ADB shell на Mi TV Stick."""
    try:
        from adb_shell.adb_device import AdbDeviceTcp
        from adb_shell.auth.sign_pythonrsa import PythonRSASigner
    except ImportError:
        target = f"{host}:{port}"
        r = subprocess.run([ADB_BIN, "-s", target, "shell", shell_cmd], capture_output=True, text=True, timeout=8)
        if r.returncode != 0:
            raise RuntimeError(f"adb rc={r.returncode}: {r.stderr.strip()}")
        return r.stdout.strip()

    key_path = _find_key()
    signer = PythonRSASigner.FromRSAKeyPath(key_path)
    dev = AdbDeviceTcp(host, port, default_transport_timeout_s=5.0)
    dev.connect(rsa_keys=[signer], auth_timeout_s=5.0)
    try:
        return (dev.shell(shell_cmd) or "").strip()
    finally:
        dev.close()


def _demo():
    # 1. Read-only ADB check (не меняет экран ТВ)
    out = run_adb("echo adb_ok")
    assert "adb_ok" in out, f"unexpected adb output: {out!r}"
    print("tv_play: adb_shell echo ->", out)

    # 2. Live Wikidata TMDB lookup
    h1 = find_tmdb("Интерстеллар", "auto")
    assert h1 and h1["media_type"] == "movie" and h1["tmdb_id"] == "157336", f"bad h1: {h1}"
    time.sleep(0.35)
    h2 = find_tmdb("Пацаны", "tv")
    assert h2 and h2["media_type"] == "tv" and h2["tmdb_id"] == "76479", f"bad h2: {h2}"
    print("tv_play: Wikidata lookup ok ->", h1["tmdb_id"], h2["tmdb_id"])

    # 3. Live YouTube lookup
    vid = find_youtube("Интерстеллар трейлер")
    assert vid and len(vid) == 11, f"bad vid: {vid}"
    print("tv_play: YouTube lookup ok ->", vid)

    # 4. Dry-run commands (injection-safe quoting)
    c_card, _ = build_adb_command("lampa", "Интерстеллар", tmdb_hit=h1)
    assert "top.rootu.lampa/.MainActivity" in c_card and "themoviedb.org/movie/157336" in c_card
    c_search, _ = build_adb_command("lampa", "редкий фильм; echo hi", tmdb_hit=None)
    assert "android.intent.action.SEARCH --es query 'редкий фильм; echo hi'" in c_search
    c_yt, _ = build_adb_command("youtube", "Интерстеллар трейлер", yt_vid=vid)
    assert f"youtube.com/watch?v={vid}" in c_yt
    print("tv_play: demo ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="lampa", choices=("lampa", "youtube"))
    ap.add_argument("--kind", default="auto", choices=("auto", "movie", "tv"))
    ap.add_argument("--query", default="")
    ap.add_argument("--query-url", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()

    if args.demo:
        _demo()
        return

    q = urllib.parse.unquote_plus(args.query_url).strip() if args.query_url else args.query.strip()
    if not q:
        raise SystemExit("Нужен --query или --query-url")

    cmd, meta = build_adb_command(args.source, q, kind=args.kind)
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "cmd": cmd, "meta": meta}, ensure_ascii=False))
        return
    out = run_adb(cmd)
    print(json.dumps({"ok": True, "meta": meta, "adb_out": out}, ensure_ascii=False))


if __name__ == "__main__":
    main()

