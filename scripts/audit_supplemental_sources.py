#!/usr/bin/env python3
"""Read-only epg.lat compatibility audit against the currently published country feeds."""
from __future__ import annotations

import gzip
import io
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

DIRECTORY_URL = "https://ge.m3uiptv.com/epg-tv-xml/"
RELEASE_BASE = "https://github.com/AT78/worldepg/releases/download/latest"
FILES_RE = re.compile(r"""(?:https?:)?//epg[.]lat/files/([A-Za-z0-9_-]+)[.]xml[.]gz|href=["']/files/([A-Za-z0-9_-]+)[.]xml[.]gz""", re.I)
NOW = datetime.now(timezone.utc)
OUT = Path("supplemental-source-audit.json")
DETAILED_COUNTRIES = {"GB", "US", "FR", "CY", "GR"}

def request(url: str, timeout: int = 180) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "worldepg-compatibility-audit/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()

def discover_feeds():
    html = request(DIRECTORY_URL, 60).decode("utf-8", "replace")
    feeds = {}
    for match in FILES_RE.finditer(html):
        slug = (match.group(1) or match.group(2) or "").upper()
        if not slug or slug in {"US2", "US_SPORTS"}:
            continue
        country = "GB" if slug == "UK" else slug
        feeds[country] = f"https://epg.lat/files/{slug.lower()}.xml.gz"
    if not feeds:
        raise RuntimeError("No epg.lat country feed URLs discovered")
    return sorted(feeds.items())

def norm(value):
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()

def parse_xml(stream, signatures=False):
    channels = {}
    programme_counts = Counter()
    day_histogram = Counter()
    invalid_times = 0
    programme_keys = set() if signatures else None
    for _, element in ET.iterparse(stream, events=("end",)):
        if element.tag == "channel":
            cid = element.get("id")
            if cid:
                names = [((node.text or "").strip()) for node in element.findall("display-name") if (node.text or "").strip()]
                countries = [((node.text or "").strip().upper()) for node in element.findall("country") if (node.text or "").strip()]
                channels[cid] = {"names": names, "countries": countries}
            element.clear()
        elif element.tag == "programme":
            cid = element.get("channel", "")
            programme_counts[cid] += 1
            start_raw, stop_raw = element.get("start", ""), element.get("stop", "")
            start = parse_ts(start_raw)
            stop = parse_ts(stop_raw)
            if not start or not stop or stop <= start:
                invalid_times += 1
            else:
                delta = (start.date() - NOW.date()).days
                if -1 <= delta <= 9:
                    day_histogram[str(delta)] += 1
                if signatures:
                    title = norm(element.findtext("title") or "")
                    programme_keys.add((cid, start_raw, stop_raw, title))
            element.clear()
    return channels, programme_counts, day_histogram, invalid_times, programme_keys

def parse_ts(value):
    match = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", value or "")
    if not match:
        return None
    try:
        dt = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
        offset = match.group(2)
        if offset:
            from datetime import timedelta
            minutes = (int(offset[1:3]) * 60 + int(offset[3:5])) * (1 if offset[0] == "+" else -1)
            return dt.replace(tzinfo=timezone(timedelta(minutes=minutes))).astimezone(timezone.utc)
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None

def index_names(channels):
    index = defaultdict(list)
    for cid, metadata in channels.items():
        for name in set(norm(x) for x in metadata["names"]):
            if len(name) >= 3:
                index[name].append(cid)
    return index

def audit_country(item):
    country, epg_url = item
    started = time.monotonic()
    row = {"country": country, "epg_lat_url": epg_url}
    detailed = country in DETAILED_COUNTRIES
    try:
        compressed = request(epg_url)
        if not compressed.startswith(b"\x1f\x8b"):
            raise ValueError("epg.lat response lacks gzip magic bytes")
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            lat_channels, lat_counts, lat_days, lat_invalid, lat_keys = parse_xml(stream, detailed)
        row.update({
            "epg_lat_download_bytes": len(compressed),
            "epg_lat_channel_count": len(lat_channels),
            "epg_lat_programme_count": sum(lat_counts.values()),
            "epg_lat_invalid_times": lat_invalid,
            "epg_lat_start_day_histogram": dict(sorted(lat_days.items(), key=lambda x: int(x[0]))),
        })
    except Exception as exc:
        row["epg_lat_error"] = f"{type(exc).__name__}: {exc}"[:400]
        row["elapsed_seconds"] = round(time.monotonic() - started, 2)
        print(f"{country}: epg.lat FAILED: {row['epg_lat_error']}", flush=True)
        return row

    baseline_url = f"{RELEASE_BASE}/{country.lower()}.xml"
    try:
        baseline = request(baseline_url)
        prod_channels, prod_counts, prod_days, prod_invalid, prod_keys = parse_xml(io.BytesIO(baseline), detailed)
        row.update({
            "production_baseline": "ok",
            "production_download_bytes": len(baseline),
            "production_channel_count": len(prod_channels),
            "production_programme_count": sum(prod_counts.values()),
            "production_invalid_times": prod_invalid,
            "production_start_day_histogram": dict(sorted(prod_days.items(), key=lambda x: int(x[0]))),
        })
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            row["production_baseline"] = "no_country_asset"
        else:
            row["production_baseline"] = f"http_{exc.code}"
        row["elapsed_seconds"] = round(time.monotonic() - started, 2)
        print(f"{country}: epg.lat OK; production baseline {row['production_baseline']}", flush=True)
        return row
    except Exception as exc:
        row["production_baseline"] = "error"
        row["production_error"] = f"{type(exc).__name__}: {exc}"[:400]
        row["elapsed_seconds"] = round(time.monotonic() - started, 2)
        print(f"{country}: production comparison FAILED: {row['production_error']}", flush=True)
        return row

    exact_ids = set(lat_channels) & set(prod_channels)
    lat_names = index_names(lat_channels)
    prod_names = index_names(prod_channels)
    candidate_names = defaultdict(set)
    ambiguous_names = 0
    for name in set(lat_names) & set(prod_names):
        left, right = lat_names[name], prod_names[name]
        if len(left) == 1 and len(right) == 1 and left[0] not in exact_ids and right[0] not in exact_ids:
            candidate_names[(left[0], right[0])].add(name)
        elif left and right:
            ambiguous_names += 1
    lat_degree = Counter(left for left, right in candidate_names)
    prod_degree = Counter(right for left, right in candidate_names)
    unique_name_pairs = [
        (left, right, sorted(names)[0])
        for (left, right), names in candidate_names.items()
        if lat_degree[left] == 1 and prod_degree[right] == 1
    ]
    conflicting_name_pairs = len(candidate_names) - len(unique_name_pairs)

    matched_lat_ids = set(exact_ids) | {p[0] for p in unique_name_pairs}
    matched_prod_ids = set(exact_ids) | {p[1] for p in unique_name_pairs}
    lat_id_suffixes = Counter()
    lat_id_prefixes = Counter()
    explicit_countries = Counter()
    for cid, metadata in lat_channels.items():
        match = re.search(r"[.]([a-z]{2})$", cid, re.I)
        if match:
            lat_id_suffixes[match.group(1).upper()] += 1
        else:
            lat_id_prefixes[cid.split(".")[0][:40]] += 1
        explicit_countries.update(metadata["countries"])
    lat_unmatched_programmes = sum(n for cid, n in lat_counts.items() if cid not in matched_lat_ids)
    exact_name_mismatches = []
    for cid in exact_ids:
        lat_set = {norm(n) for n in lat_channels[cid]["names"] if norm(n)}
        prod_set = {norm(n) for n in prod_channels[cid]["names"] if norm(n)}
        if lat_set and prod_set and not (lat_set & prod_set):
            exact_name_mismatches.append({
                "channel_id": cid,
                "epg_lat_names": lat_channels[cid]["names"][:4],
                "production_names": prod_channels[cid]["names"][:4],
            })
    row.update({
        "exact_channel_id_matches": len(exact_ids),
        "exact_id_display_name_mismatches": len(exact_name_mismatches),
        "exact_id_display_name_mismatch_examples": exact_name_mismatches[:25],
        "unique_normalized_name_candidate_pairs": len(unique_name_pairs),
        "ambiguous_shared_display_names": ambiguous_names,
        "conflicting_display_name_candidate_pairs": conflicting_name_pairs,
        "epg_lat_explicit_country_values": dict(explicit_countries.most_common(30)),
        "epg_lat_channel_id_two_letter_suffixes": dict(lat_id_suffixes.most_common(30)),
        "epg_lat_channel_id_prefixes_without_two_letter_suffix": dict(lat_id_prefixes.most_common(20)),
        "epg_lat_channels_unmatched_by_exact_id_or_unique_name": len(set(lat_channels) - matched_lat_ids),
        "production_channels_unmatched_by_exact_id_or_unique_name": len(set(prod_channels) - matched_prod_ids),
        "epg_lat_programmes_on_unmatched_channels": lat_unmatched_programmes,
        "epg_lat_programmes_on_candidate_matched_channels": sum(n for cid, n in lat_counts.items() if cid in matched_lat_ids),
    })
    if detailed:
        row["unique_name_candidate_examples"] = [
            {"epg_lat_channel_id": left, "epg_lat_display_name": next((n for n in lat_channels[left]["names"] if norm(n) == name), ""),
             "production_channel_id": right, "production_display_name": next((n for n in prod_channels[right]["names"] if norm(n) == name), "")}
            for left, right, name in unique_name_pairs[:100]
        ]
        if lat_keys is not None and prod_keys is not None:
            mapped = {left: right for left, right, _ in unique_name_pairs}
            mapped.update({cid: cid for cid in exact_ids})
            mapped_lat = {(mapped[cid], start, stop, title) for cid, start, stop, title in lat_keys if cid in mapped}
            row["matched_channel_programme_key_overlap"] = len(mapped_lat & prod_keys)
            row["epg_lat_unique_programme_keys_on_matched_channels"] = len(mapped_lat - prod_keys)
    row["elapsed_seconds"] = round(time.monotonic() - started, 2)
    print(f"{country}: {len(lat_channels)} epg.lat channels; {len(exact_ids)} exact IDs; {len(unique_name_pairs)} unique-name candidates; {row.get('production_baseline')}", flush=True)
    return row

def main():
    feeds = discover_feeds()
    print(f"Discovered {len(feeds)} epg.lat country feeds; starting read-only comparisons.", flush=True)
    results = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(audit_country, item) for item in feeds]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda row: row["country"])
    report = {
        "audit_generated_utc": NOW.isoformat(),
        "purpose": "Read-only epg.lat compatibility audit against current latest-release country feeds; no production integration.",
        "epg_lat_country_feeds_discovered": len(feeds),
        "epg_lat_feeds_validated": sum("epg_lat_channel_count" in r for r in results),
        "production_country_assets_compared": sum(r.get("production_baseline") == "ok" for r in results),
        "countries_with_no_production_asset": [r["country"] for r in results if r.get("production_baseline") == "no_country_asset"],
        "country_results": results,
        "matching_policy": "Exact channel IDs are counted as direct matches. Display-name matches are candidates only when the normalized name is unique in both feeds; they are never auto-mapped or merged.",
        "notes": [
            "A matching display name is not proof of channel identity; candidate pairs require review before any mapping is used.",
            "Programme-key overlap is calculated only for GB, US and FR, using channel mapping candidates plus exact IDs.",
            "Schedule depth uses valid programme start dates relative to audit UTC date; no schedule extension is performed.",
            "This audit does not modify production config, generated feeds, or release assets."
        ]
    }
    OUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    if not report["epg_lat_feeds_validated"]:
        sys.exit("No epg.lat country feed passed download, gzip and XML checks.")

if __name__ == "__main__":
    main()
