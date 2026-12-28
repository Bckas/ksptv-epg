#!/usr/bin/env python3
"""
KSP TV Pre-Parsed Mini-EPG Builder v2.6 (GitHub Actions)
- Fixes generic <title>Movie</title> by automatically using <sub-title> (real movie name!)
- Fixes @HD / @SD / @4K channel IDs (e.g. SonyMax.in@HD -> SonyMaxHD.in) so HD/4K and SD never mix up
- Keeps HD and SD channels strictly separated in lock_key
- Drops already-expired channels (last_stop <= now_ts) so dead channels never bloat epg_mini.json.gz
- Smart Live-Upgrade Lock: if a higher-priority source's channel expires within 4h (< now + 4h),
  a lower-priority source with fresher live data (+1h or more) automatically replaces it
- Default OFFSET_MIN = 0 (exact broadcast time; optional per-URL "| -150" supported in sources.txt)
- Logs full IST date/time range (first_show_ist -> last_show_ist) + upgraded/expired stats for EVERY source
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
from xml.sax.saxutils import escape as xml_escape

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
HOURS_PAST = 2
HOURS_FUTURE = 36
MAX_SHOWS_PER_CH = 96

# If an already-added channel has less than 4h of future EPG left, allow a later
# source to replace it if the later source extends coverage by at least 1h.
MIN_LIVE_AHEAD_SEC = 4 * 3600
UPGRADE_GAIN_SEC = 1 * 3600

# Default EPG Time Shift in minutes (0 = exact original XMLTV broadcast time)
OFFSET_MIN = 0

GENERIC_TITLES = {
    "movie", "movies", "film", "films", "hindi movie", "english movie",
    "feature film", "cinema", "telefilm", "bollywood", "hollywood",
    "tollywood", "regional movie", "blockbuster", "movie special",
    "special movie", "afternoon movie", "night movie", "morning movie",
    "evening movie", "matinee", "show", "programme", "program",
}


def fmt_ist(ts: int) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M IST")


def normalize_at_quality_id(cid: str) -> str:
    """Converts 'SonyMax.in@HD' -> 'SonyMaxHD.in' and 'SonyMax.in@SD' -> 'SonyMax.in'."""
    s = (cid or "").strip()
    m = re.match(r"^(.+?)\.(in|uk|us|ca|com|net|org|tv|pk|bd|ae)@(hd|fhd|uhd|4k|8k|sd|plus|east|west)$", s, re.I)
    if m:
        base, tld, qual = m.group(1), m.group(2), m.group(3).upper()
        if qual in ("HD", "FHD", "UHD", "4K", "8K"):
            if not base.lower().endswith(("hd", "4k", "uhd", "fhd")):
                return f"{base}{qual}.{tld}"
            return f"{base}.{tld}"
        if qual == "SD":
            return f"{base}.{tld}"
        return f"{base}{qual}.{tld}"
    m2 = re.match(r"^(.+?)@(hd|fhd|uhd|4k|8k|sd)$", s, re.I)
    if m2:
        base, qual = m2.group(1), m2.group(2).upper()
        if qual == "SD":
            return base
        return f"{base}{qual}" if not base.lower().endswith(("hd", "4k", "uhd", "fhd")) else base
    return s


def is_hd_channel(cid: str, names: list) -> bool:
    combined = " ".join([cid] + (names or [])).lower()
    if re.search(r"@(hd|fhd|uhd|4k|8k)\b", combined):
        return True
    cleaned = re.sub(r"\.(in|uk|us|ca|com|net|org|tv|pk|bd|ae)\d*\b", "", combined)
    return bool(re.search(r"(\b(hd|fhd|uhd|4k|8k|hd\+)\b|[a-z0-9](hd|4k|uhd|fhd)\b)", cleaned))


def lock_key(cid: str, names: list) -> str:
    clean_cid = normalize_at_quality_id(cid)
    hd_tag = "_hd" if is_hd_channel(cid, names) else "_sd"
    s = clean_cid.lower()
    s = re.sub(r"^\d+[\.\s\-:]+", "", s)
    s = re.sub(r"\.(in|uk|us|pk|bd|ae|tv)$", "", s)
    s = re.sub(r"(hd|fhd|uhd|4k|8k|sd)$", "", s)
    s = re.sub(r"[^a-z0-9]", "", s)
    return (s + hd_tag) if s else ""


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


def extract_best_title(elem) -> str:
    titles = []
    sub_titles = []
    descs = []
    for child in elem:
        ctag = child.tag.split("}")[-1].lower()
        txt = (child.text or "").strip()
        if not txt:
            continue
        if ctag == "title":
            titles.append(txt)
        elif ctag in ("sub-title", "subtitle"):
            sub_titles.append(txt)
        elif ctag == "desc":
            descs.append(txt)

    # Prefer a non-generic title first
    best = ""
    for t in titles:
        if t.lower().strip(" .:-") not in GENERIC_TITLES:
            best = t
            break

    # If title was generic like "Movie" / "Film", use <sub-title> (real movie name!)
    if not best and sub_titles:
        for st in sub_titles:
            if st.lower().strip(" .:-") not in GENERIC_TITLES:
                best = st
                break

    # Fallback: if still generic "Movie" and <desc> starts with a short title before ":" or "-"
    if not best and descs:
        d0 = descs[0]
        m = re.match(r"^([^:\-\.\n]{2,55})\s*[:\-]", d0)
        if m:
            best = m.group(1).strip()

    if not best and titles:
        best = titles[0]
    return best[:110]


def parse_source(xml_bytes: bytes, now_ts: int, min_ts: int, max_ts: int, offset_sec: int):
    id_to_names = {}
    ch_shows = {}
    diag = {"total_progs": 0, "min_seen": 0, "max_seen": 0, "skipped_expired": 0}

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
                title = extract_best_title(elem)
                if title:
                    ch_shows.setdefault(cid, []).append((st, sp, title))
            elem.clear()

    out = []
    for cid, shows in ch_shows.items():
        shows.sort(key=lambda x: (x[0], x[1]))
        clean = []
        for st, sp, title in shows:
            if clean and st < clean[-1][1] - 60:
                continue
            clean.append([st, sp, title])
            if len(clean) >= MAX_SHOWS_PER_CH:
                break
        if not clean:
            continue
        # Drop completely expired channels (no live or future shows remaining)
        last_stop = clean[-1][1]
        if last_stop <= now_ts:
            diag["skipped_expired"] += 1
            continue
        raw_names = id_to_names.get(cid) or []
        norm_cid = normalize_at_quality_id(cid)
        names = []
        for dn in raw_names:
            dn_clean = normalize_at_quality_id(dn) if "@" in dn else dn
            if dn_clean and dn_clean not in names:
                names.append(dn_clean)
        if not names:
            names.append(norm_cid)
        if re.search(r"@(hd|fhd|uhd|4k)\b", cid, re.I):
            if not any(re.search(r"\b(hd|fhd|uhd|4k)\b", x, re.I) for x in names):
                names.insert(0, names[0] + " HD")
        out.append((norm_cid, lock_key(cid, names), last_stop, {"n": names[:6], "p": clean}))
    return out, diag


def fmt_xmltv_ist(epoch_sec):
    return datetime.datetime.fromtimestamp(epoch_sec, IST).strftime("%Y%m%d%H%M%S +0530")


def build_clean_xmltv_gz(final_channels):
    """Generates lightweight, standards-compliant XMLTV (.xml.gz) for server_20.js & any IPTV player."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>\n',
        '<tv generator-info-name="KSP TV EPG v2.6">\n',
    ]
    for cid, entry in final_channels.items():
        cid_esc = xml_escape(str(cid), {'"': "&quot;"})
        parts.append(f'  <channel id="{cid_esc}">\n')
        names = entry.get("n") or [cid]
        for nm in names:
            parts.append(f'    <display-name>{xml_escape(str(nm))}</display-name>\n')
        parts.append('  </channel>\n')
    for cid, entry in final_channels.items():
        cid_esc = xml_escape(str(cid), {'"': "&quot;"})
        for prog in (entry.get("p") or []):
            if len(prog) < 3:
                continue
            st_s = fmt_xmltv_ist(prog[0])
            sp_s = fmt_xmltv_ist(prog[1])
            title_esc = xml_escape(str(prog[2]))
            parts.append(
                f'  <programme start="{st_s}" stop="{sp_s}" channel="{cid_esc}">'
                f'<title>{title_esc}</title></programme>\n'
            )
    parts.append('</tv>\n')
    raw_xml = "".join(parts).encode("utf-8")
    return raw_xml, gzip.compress(raw_xml, compresslevel=9)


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
    fresh_cutoff = now_ts + MIN_LIVE_AHEAD_SEC

    final_channels = {}
    cid_last_stop = {}
    locked_map = {}  # lk -> (existing_cid, existing_last_stop)
    source_stats = []

    for idx, (url, off_min) in enumerate(sources, start=1):
        print(f"[{idx}/{len(sources)}] Fetching (offset {off_min:+d}m): {url}")
        try:
            raw, final_url = download_xml_bytes(url)
            dl_kb = round(len(raw) / 1024, 1)
            head_snip = raw[:200].decode("utf-8", errors="ignore").strip().lower()
            if "<tv" not in head_snip and "<?xml" not in head_snip and "<programme" not in head_snip:
                raise ValueError(f"Not XMLTV (got {dl_kb} KB from {final_url})")
            parsed_list, diag = parse_source(raw, now_ts, min_ts, max_ts, off_min * 60)
            added = 0
            upgraded = 0
            for norm_cid, lk, last_stop, entry_obj in parsed_list:
                existing_cid = None
                existing_stop = 0
                if norm_cid in final_channels:
                    existing_cid = norm_cid
                    existing_stop = cid_last_stop.get(norm_cid, 0)
                elif lk and lk in locked_map:
                    existing_cid, existing_stop = locked_map[lk]

                if existing_cid is not None:
                    # Smart Live-Upgrade: replace expiring (<4h left) channel with fresher (+1h) data
                    if existing_stop < fresh_cutoff and last_stop >= existing_stop + UPGRADE_GAIN_SEC:
                        if existing_cid != norm_cid:
                            final_channels.pop(existing_cid, None)
                            cid_last_stop.pop(existing_cid, None)
                        final_channels[norm_cid] = entry_obj
                        cid_last_stop[norm_cid] = last_stop
                        if lk:
                            locked_map[lk] = (norm_cid, last_stop)
                        upgraded += 1
                    continue

                final_channels[norm_cid] = entry_obj
                cid_last_stop[norm_cid] = last_stop
                if lk:
                    locked_map[lk] = (norm_cid, last_stop)
                added += 1

            print(
                f"    -> {dl_kb} KB XML | progs={diag['total_progs']} | "
                f"Added {added} | Upgraded {upgraded} | SkippedExpired {diag['skipped_expired']}"
            )
            source_stats.append({
                "priority": idx,
                "url": url,
                "final_url": final_url,
                "offset_min": off_min,
                "xml_kb": dl_kb,
                "status": "OK",
                "channels_added": added,
                "channels_upgraded": upgraded,
                "skipped_expired": diag["skipped_expired"],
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
                "channels_upgraded": 0,
                "skipped_expired": 0,
            })

    out_xml_gz = os.environ.get("EPG_OUT_XML_GZ", "epg_all.xml.gz")
    payload = {"v": 2, "ts": now_ts, "ch": final_channels}
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz_bytes = gzip.compress(raw_json, compresslevel=9)
    with open(out_gz, "wb") as f:
        f.write(gz_bytes)

    raw_xml, xml_gz_bytes = build_clean_xmltv_gz(final_channels)
    with open(out_xml_gz, "wb") as f:
        f.write(xml_gz_bytes)

    status = {
        "schema_v": 2,
        "default_offset_min": OFFSET_MIN,
        "updated_ist": datetime.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "channels": len(final_channels),
        "raw_json_kb": round(len(raw_json) / 1024, 1),
        "gzip_kb": round(len(gz_bytes) / 1024, 1),
        "xmltv_raw_kb": round(len(raw_xml) / 1024, 1),
        "xmltv_gzip_kb": round(len(xml_gz_bytes) / 1024, 1),
        "sources": source_stats,
    }
    with open(status_file, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)

    print(f"DONE v2.6! {len(final_channels)} channels | JSON={status['gzip_kb']} KB -> {out_gz} | XMLTV={status['xmltv_gzip_kb']} KB -> {out_xml_gz}")


if __name__ == "__main__":
    main()