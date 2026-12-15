#!/usr/bin/env python3
"""One-pass, read-only audit of candidate supplemental XMLTV feeds."""
from __future__ import annotations
import gzip, json, re, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

OPEN_EPG_SAMPLES = [
    ("open_epg", "GB", "https://www.open-epg.com/files/unitedkingdom.xml.gz"),
    ("open_epg", "US", "https://www.open-epg.com/files/unitedstates.xml.gz"),
    ("open_epg", "FR", "https://www.open-epg.com/files/france.xml.gz"),
]
DIRECTORY_URL = "https://ge.m3uiptv.com/epg-tv-xml/"
EPG_LAT_FILES_RE = re.compile(r"""(?:https?:)?//epg[.]lat/files/([A-Za-z0-9_-]+)[.]xml[.]gz|href=["']/files/([A-Za-z0-9_-]+)[.]xml[.]gz""", re.I)
OUT = Path("supplemental-source-audit.json")
NOW = datetime.now(timezone.utc)

def ts(value):
    if not value:
        return None
    m = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", value.strip())
    if not m:
        return None
    try:
        d = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        off = m.group(2)
        if off:
            from datetime import timedelta
            mins = (int(off[1:3]) * 60 + int(off[3:5])) * (1 if off[0] == "+" else -1)
            return d.replace(tzinfo=timezone(timedelta(minutes=mins))).astimezone(timezone.utc)
        return d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

def discover_epg_lat_feeds():
    """Read the provider directory and discover country XMLTV gzip URLs."""
    req = urllib.request.Request(DIRECTORY_URL, headers={"User-Agent":"worldepg-supplemental-audit/1.0"})
    with urllib.request.urlopen(req, timeout=60) as response:
        html = response.read().decode("utf-8", "replace")
    feeds = {}
    for match in EPG_LAT_FILES_RE.finditer(html):
        slug = (match.group(1) or match.group(2) or "").upper()
        if not slug or slug in {"US2", "US_SPORTS"}:
            continue
        country = "GB" if slug == "UK" else slug
        feeds[country] = f"https://epg.lat/files/{slug.lower()}.xml.gz"
    if not feeds:
        raise ValueError("No country .xml.gz feed links found in the provider directory")
    return [("epg_lat", country, feeds[country]) for country in sorted(feeds)]

def audit(provider, country, url):
    started = time.monotonic()
    row = {"provider": provider, "country": country, "url": url}
    req = urllib.request.Request(url, headers={"User-Agent":"worldepg-supplemental-audit/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=150) as response:
            data = response.read()
            row["http_status"] = response.status
            row["content_type"] = response.headers.get("Content-Type")
            row["download_bytes"] = len(data)
        if not data.startswith(b"\x1f\x8b"):
            raise ValueError("download did not have gzip magic bytes")
        raw = gzip.decompress(data)  # forces full CRC/trailer validation
        row["uncompressed_bytes"] = len(raw)
        channels = set()
        programme_ids = set()
        keep_signatures = country in {"GB", "US", "FR"}
        daily = Counter()
        starts, ends = [], []
        total_programmes = 0
        invalid_times = 0
        for event, el in ET.iterparse(__import__("io").BytesIO(raw), events=("end",)):
            if el.tag == "channel":
                cid = el.get("id")
                if cid:
                    channels.add(cid)
            elif el.tag == "programme":
                total_programmes += 1
                channel = el.get("channel", "")
                start, stop = ts(el.get("start")), ts(el.get("stop"))
                if not start or not stop or stop <= start:
                    invalid_times += 1
                else:
                    starts.append(start)
                    ends.append(stop)
                    delta = (start.date() - NOW.date()).days
                    if -1 <= delta <= 9:
                        daily[str(delta)] += 1
                    if keep_signatures:
                        programme_ids.add((channel, el.get("start"), (el.findtext("title") or "").strip().casefold()))
            el.clear()
        row.update({
            "xml_parse": "ok",
            "channel_count": len(channels),
            "programme_count": total_programmes,
            "invalid_programme_times": invalid_times,
            "valid_programmes_within_7_days": sum(v for k,v in daily.items() if 0 <= int(k) <= 6),
            "programme_start_day_histogram": dict(sorted(daily.items(), key=lambda x:int(x[0]))),
            "earliest_programme_start_utc": min(starts).isoformat() if starts else None,
            "latest_programme_start_utc": max(starts).isoformat() if starts else None,
            "latest_programme_end_utc": max(ends).isoformat() if ends else None,
            "channel_ids": sorted(channels) if keep_signatures else [],
            "programme_keys": sorted(programme_ids) if keep_signatures else [],
        })
    except urllib.error.HTTPError as exc:
        row.update({"error": f"HTTP {exc.code}", "http_status": exc.code})
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"[:500]
    row["elapsed_seconds"] = round(time.monotonic() - started, 2)
    print(f"{provider} {country}: " + (f"{row.get('channel_count')} channels / {row.get('programme_count')} programmes / end {row.get('latest_programme_end_utc')}" if row.get("xml_parse") == "ok" else row.get("error","failed")), flush=True)
    return row

def main():
    discovery_error = None
    try:
        epg_lat_samples = discover_epg_lat_feeds()
    except Exception as exc:
        discovery_error = f"{type(exc).__name__}: {exc}"[:500]
        # Retain the three previously verified markets if directory discovery is unavailable.
        epg_lat_samples = [
            ("epg_lat", "GB", "https://epg.lat/files/uk.xml.gz"),
            ("epg_lat", "US", "https://epg.lat/files/us.xml.gz"),
            ("epg_lat", "FR", "https://epg.lat/files/fr.xml.gz"),
        ]
    samples = OPEN_EPG_SAMPLES + epg_lat_samples
    results = [audit(*sample) for sample in samples]  # one request per discovered feed
    comparisons = []
    by_country = {}
    for row in results:
        if row.get("xml_parse") == "ok":
            by_country.setdefault(row["country"], {})[row["provider"]] = row
    for country, feeds in by_country.items():
        if len(feeds) == 2:
            a, b = feeds["open_epg"], feeds["epg_lat"]
            ca, cb = set(a["channel_ids"]), set(b["channel_ids"])
            pa, pb = set(map(tuple, a["programme_keys"])), set(map(tuple, b["programme_keys"]))
            comparisons.append({
                "country": country,
                "shared_channel_ids": len(ca & cb),
                "open_epg_only_channel_ids": len(ca - cb),
                "epg_lat_only_channel_ids": len(cb - ca),
                "shared_programme_keys": len(pa & pb),
                "open_epg_only_programme_keys": len(pa - pb),
                "epg_lat_only_programme_keys": len(pb - pa),
            })
    # Omit raw IDs and signatures from the report; retain compact audit metrics.
    for row in results:
        row.pop("channel_ids", None)
        row.pop("programme_keys", None)
    report = {
        "audit_generated_utc": NOW.isoformat(),
        "policy": "one download per selected file; no retry; no production integration",
        "directory_url": DIRECTORY_URL,
        "directory_discovery_error": discovery_error,
        "discovered_epg_lat_country_feeds": len(epg_lat_samples),
        "samples": results,
        "cross_source_comparison": comparisons,
        "notes": [
            "Daily histogram is based on programme start date relative to audit UTC date.",
            "A seven-day claim requires meaningful valid programme coverage on days 0 through 6, not merely a distant latest end time.",
            "Source catalogue counts are not treated as verified download counts.",
            "Only GB, US and FR retain channel/programme signatures for cross-provider overlap; other countries retain aggregate schedule-depth metrics."
        ]
    }
    OUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    # The audit report is useful even when one feed fails; fail the job only if all downloads fail.
    if not any(r.get("xml_parse") == "ok" for r in results):
        sys.exit("No sample feed from either provider passed download, gzip and XML checks.")

if __name__ == "__main__":
    main()
