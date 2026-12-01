#!/usr/bin/env python3
"""
KSP TV Pre-Parsed Mini-EPG Builder v2.2 (GitHub Actions)
- Built-in time offset (OFFSET_MIN = -150 for -2:30 hr fix; optional per-URL "| -150" in sources.txt)
- Preserves exact XMLTV channel IDs & original <display-name> lists for v116.0 matching
- Logs full IST date/time range (first_show_ist -> last_show_ist) for EVERY source
"""
import calendar
import datetime
import gzip
import io
import json
import os
import re
import ssl
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
HOURS_PAST = 2
HOURS_FUTURE = 36
MAX_SHOWS_PER_CH = 48

# Default EPG Time Shift in minutes:
#   -150 = shift 2:30 hr BACKWARD (use when currently playing show appears in NEXT)
#   +150 = shift 2:30 hr FORWARD  (use when currently playing show already ended)
#      0 = no shift (original XMLTV timestamps)
OFFSET_MIN = -150


def fmt_ist(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M IST")


def lock_key(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"^\d+[\.\s\-:]+", "", s)
    s = re.sub(r"\.(in|uk|us|pk|bd|ae|tv)$", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def parse_xmltv_ts(raw: str) -> int:
    s = (raw or "").strip()
    if not s:
        return 0
    m = re.match(
        r"^(\d{4})-?(\d{2})-?(\d{2})[T\s]?(\d{2}):?(\d{2})(?::?(\d{2}))?(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?",
        s,
        re.I,
    )
    if not m:
        return 0
    yr, mo, dy, hr, mn = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
    sc = int(m.group(6)) if m.group(6) else 0
    tz = (m.group(7) or "").strip().upper()
    base_utc = calendar.timegm((yr, mo, dy, hr, mn, sc, 0, 0, 0))
    if tz == "Z":
        return base_utc
    if tz:
        tz_clean = tz.replace(":", "")
        sign = 1 if tz_clean[0] == "+" else -1
        off = sign * (int(tz_clean[1:3]) * 3600 + int(tz_clean[3:5]) * 60)
        return base_utc - off
    return base_utc - (5 * 3600 + 30 * 60)


def download_xml_bytes(url: str):
    final_url = url
    if url.startswith("file://"):
        with open(url[7:], "rb") as f:
            raw = f.read()
    else:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
                "Accept": "*/*",
                "Accept-Encoding": "identity",
            },
        )
        with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as resp:
            final_url = resp.geturl() or url
            raw = resp.read()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw, final_url


def parse_source(xml_bytes: bytes, min_ts: int, max_ts: int, offset_sec: int):
    id_to_names = {}
    ch_shows = {}
    diag = {"total_progs": 0, "min_seen": 0, "max_seen": 0}

    stream = io.BytesIO(xml_bytes)
    for event, elem in ET.iterparse(stream, events=("end",)):
        tag = elem.tag.split("}")[-1].lower()
        if tag == "channel":
            cid = elem.attrib.get("id", "").strip()
            if cid:
                names = id_to_names.setdefault(cid, [])
                for child in elem:
                    if child.tag.split("}")[-1].lower() == "display-name":
                        dn = (child.text or "").strip()
                        if dn and dn not in names:
                            names.append(dn)
            elem.clear()
        elif tag == "programme":
            diag["total_progs"] += 1
            cid = elem.attrib.get("channel", "").strip()
            st = parse_xmltv_ts(elem.attrib.get("start", ""))
            sp = parse_xmltv_ts(elem.attrib.get("stop", ""))
            if st:
                st += offset_sec
                if not diag["min_seen"] or st < diag["min_seen"]:
                    diag["min_seen"] = st
                if st > diag["max_seen"]:
                    diag["max_seen"] = st
            if sp:
                sp += offset_sec
            if cid and st and sp and sp > min_ts and st < max_ts and sp > st:
                title = ""
                for child in elem:
                    if child.tag.split("}")[-1].lower() == "title":
                        title = (child.text or "").strip()
                        if title:
                            break
                if title:
                    ch_shows.setdefault(cid, []).append((st, sp, title[:110]))
            elem.clear()

    out = {}
    for cid, shows in ch_shows.items():
        shows.sort(key=lambda x: (x[0], x[1]))
        clean = []
        for st, sp, title in shows:
            if clean and st < clean[-1][1] - 60:
                continue
            clean.append([st, sp, title])
            if len(clean) >= MAX_SHOWS_PER_CH:
                break
        if clean:
            names = id_to_names.get(cid) or [cid]
            out[cid] = {"n": names[:6], "p": clean}
    return out, diag


def main():
    src_file = sys.argv[1] if len(sys.argv) > 1 else "sources.txt"
    out_gz = sys.argv[2] if len(sys.argv) > 2 else "epg_mini.json.gz"
    status_file = sys.argv[3] if len(sys.argv) > 3 else "epg_status.json"

    if not os.path.isfile(src_file):
        print(f"Missing {src_file}", file=sys.stderr)
        sys.exit(1)

    sources = []
    with open(src_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                u_part, off_part = line.split("|", 1)
                try:
                    off_min = int(off_part.strip())
                except ValueError:
                    off_min = OFFSET_MIN
                sources.append((u_part.strip(), off_min))
            else:
                sources.append((line, OFFSET_MIN))

    now_ts = int(time.time())
    min_ts = now_ts - HOURS_PAST * 3600
    max_ts = now_ts + HOURS_FUTURE * 3600

    final_channels = {}
    locked_norm_ids = set()
    source_stats = []

    for idx, (url, off_min) in enumerate(sources, start=1):
        print(f"[{idx}/{len(sources)}] Fetching (offset {off_min:+d}m): {url}")
        try:
            raw, final_url = download_xml_bytes(url)
            dl_kb = round(len(raw) / 1024, 1)
            head_snip = raw[:200].decode("utf-8", errors="ignore").strip().lower()
            if "<tv" not in head_snip and "<?xml" not in head_snip and "<programme" not in head_snip:
                raise ValueError(f"Not XMLTV (got {dl_kb} KB from {final_url})")
            parsed, diag = parse_source(raw, min_ts, max_ts, off_min * 60)
            added = 0
            for cid, entry_obj in parsed.items():
                lk = lock_key(cid)
                if cid in final_channels or (lk and lk in locked_norm_ids):
                    continue
                final_channels[cid] = entry_obj
                if lk:
                    locked_norm_ids.add(lk)
                added += 1
            print(f"    -> {dl_kb} KB XML | progs={diag['total_progs']} | Added {added} channels")
            source_stats.append({
                "priority": idx,
                "url": url,
                "final_url": final_url,
                "offset_min": off_min,
                "xml_kb": dl_kb,
                "status": "OK",
                "channels_added": added,
                "total_progs_seen": diag["total_progs"],
                "first_show_ist": fmt_ist(diag["min_seen"]),
                "last_show_ist": fmt_ist(diag["max_seen"]),
            })
        except Exception as e:
            print(f"    -> FAILED: {e}")
            source_stats.append({
                "priority": idx,
                "url": url,
                "offset_min": off_min,
                "status": f"ERROR: {e}",
                "channels_added": 0,
            })

    payload = {"v": 2, "ts": now_ts, "ch": final_channels}
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_json, compresslevel=9)
    with open(out_gz, "wb") as f:
        f.write(gz_bytes)

    status = {
        "schema_v": 2,
        "default_offset_min": OFFSET_MIN,
        "updated_ist": datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "channels": len(final_channels),
        "raw_json_kb": round(len(raw_json) / 1024, 1),
        "gzip_kb": round(len(gz_bytes) / 1024, 1),
        "sources": source_stats,
    }
    with open(status_file, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)

    print(f"DONE v2.2! {len(final_channels)} channels | {status['gzip_kb']} KB gzipped -> {out_gz}")


if __name__ == "__main__":
    main()