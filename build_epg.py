#!/usr/bin/env python3
"""
KSP TV Pre-Parsed Mini-EPG Builder (GitHub Actions)
Reads XMLTV URLs from sources.txt in strict priority order, supports all XMLTV
timestamp formats (14-digit, 12-digit, ISO, +0530, +05:30, Z) and namespaces,
removes overlaps, keeps a 36-hour rolling window, and writes epg_mini.json.gz.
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

HOURS_PAST = 2
HOURS_FUTURE = 36
MAX_SHOWS_PER_CH = 48


def norm_key(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"^\d+[\.\s\-:]+", "", s)
    s = re.sub(r"\.(in|uk|us|pk|bd|ae|tv)$", "", s)
    s = re.sub(r"\b(4k|uhd|fhd|hevc|raw|vip|ind|india|in|backup|bk|live)\b", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return s


def base_brand_key(nk: str) -> str:
    if len(nk) > 4 and nk.endswith("hd"):
        return nk[:-2]
    if len(nk) > 4 and nk.endswith("sd"):
        return nk[:-2]
    return nk


def parse_xmltv_ts(raw: str) -> int:
    s = (raw or "").strip()
    if not s:
        return 0
    # Match YYYYMMDDHHMM(SS)? or YYYY-MM-DD[T ]HH:MM(:SS)? with optional timezone (+0530, +05:30, Z)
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


def parse_source(xml_bytes: bytes, min_ts: int, max_ts: int):
    id_to_keys = {}
    ch_shows = {}
    diag = {"total_progs": 0, "sample_start": ""}

    stream = io.BytesIO(xml_bytes)
    for event, elem in ET.iterparse(stream, events=("end",)):
        tag = elem.tag.split("}")[-1].lower()
        if tag == "channel":
            cid = elem.attrib.get("id", "").strip()
            if cid:
                keys = id_to_keys.setdefault(cid, set())
                k0 = norm_key(cid)
                if k0:
                    keys.add(k0)
                for child in elem:
                    if child.tag.split("}")[-1].lower() == "display-name":
                        kn = norm_key(child.text or "")
                        if kn:
                            keys.add(kn)
            elem.clear()
        elif tag == "programme":
            diag["total_progs"] += 1
            raw_start = elem.attrib.get("start", "")
            if not diag["sample_start"] and raw_start:
                diag["sample_start"] = raw_start
            cid = elem.attrib.get("channel", "").strip()
            if cid:
                st = parse_xmltv_ts(raw_start)
                sp = parse_xmltv_ts(elem.attrib.get("stop", ""))
                if st and sp and sp > min_ts and st < max_ts and sp > st:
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
            keys = set(id_to_keys.get(cid, ()))
            fallback_k = norm_key(cid)
            if fallback_k:
                keys.add(fallback_k)
            for k in keys:
                if k not in out:
                    out[k] = clean
    return out, diag


def main():
    src_file = sys.argv[1] if len(sys.argv) > 1 else "sources.txt"
    out_gz = sys.argv[2] if len(sys.argv) > 2 else "epg_mini.json.gz"
    status_file = sys.argv[3] if len(sys.argv) > 3 else "epg_status.json"

    if not os.path.isfile(src_file):
        print(f"Missing {src_file}", file=sys.stderr)
        sys.exit(1)

    urls = []
    with open(src_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)

    now_ts = int(time.time())
    min_ts = now_ts - HOURS_PAST * 3600
    max_ts = now_ts + HOURS_FUTURE * 3600

    final_channels = {}
    locked_keys = set()
    source_stats = []

    for idx, url in enumerate(urls, start=1):
        print(f"[{idx}/{len(urls)}] Fetching: {url}")
        try:
            raw, final_url = download_xml_bytes(url)
            dl_kb = round(len(raw) / 1024, 1)
            head_snip = raw[:200].decode("utf-8", errors="ignore").strip().lower()
            if "<tv" not in head_snip and "<?xml" not in head_snip and "<programme" not in head_snip:
                raise ValueError(f"Not XMLTV (got {dl_kb} KB from {final_url})")
            parsed, diag = parse_source(raw, min_ts, max_ts)
            added = 0
            for k, shows in parsed.items():
                if k in locked_keys:
                    continue
                final_channels[k] = shows
                locked_keys.add(k)
                added += 1
            print(f"    -> {dl_kb} KB XML | progs={diag['total_progs']} | Added {added} keys")
            entry = {
                "priority": idx,
                "url": url,
                "final_url": final_url,
                "xml_kb": dl_kb,
                "status": "OK",
                "channels_added": added,
            }
            if added == 0:
                entry["total_progs_seen"] = diag["total_progs"]
                entry["sample_start"] = diag["sample_start"]
            source_stats.append(entry)
        except Exception as e:
            print(f"    -> FAILED: {e}")
            source_stats.append({"priority": idx, "url": url, "status": f"ERROR: {e}", "channels_added": 0})

    alias_adds = {}
    for k, shows in final_channels.items():
        bk = base_brand_key(k)
        if bk and bk not in final_channels and bk not in alias_adds:
            alias_adds[bk] = shows
    final_channels.update(alias_adds)

    payload = {"v": 1, "ts": now_ts, "ch": final_channels}
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_json, compresslevel=9)
    with open(out_gz, "wb") as f:
        f.write(gz_bytes)

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    status = {
        "updated_ist": datetime.datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S IST"),
        "channel_keys": len(final_channels),
        "raw_json_kb": round(len(raw_json) / 1024, 1),
        "gzip_kb": round(len(gz_bytes) / 1024, 1),
        "sources": source_stats,
    }
    with open(status_file, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)

    print(f"DONE! {len(final_channels)} keys | {status['gzip_kb']} KB gzipped -> {out_gz}")


if __name__ == "__main__":
    main()
