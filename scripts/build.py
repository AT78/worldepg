#!/usr/bin/env python3
"""Build worldepg from the numbered, curated XMLTV feeds published by ferteque."""
from __future__ import annotations

import concurrent.futures
import copy
import gzip
import json
import os
import re
import shutil
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))
REPOSITORY = CONFIG["upstream_repository"]
API_URL = CONFIG["upstream_api"]
RAW_BASE = CONFIG["raw_base"]
DAYS = int(CONFIG.get("target_days", 7))
MAX_WORKERS = int(CONFIG.get("download_workers", 4))
WORK = ROOT / "_source_cache"
COUNTRY_CODES = set(CONFIG.get("iso_country_codes", []))
COUNTRY_SUFFIX_OVERRIDES = {
    str(suffix).strip().casefold(): str(country).strip().upper()
    for suffix, country in CONFIG.get("country_suffix_overrides", {}).items()
}
if any(not suffix or country not in COUNTRY_CODES for suffix, country in COUNTRY_SUFFIX_OVERRIDES.items()):
    raise ValueError("country_suffix_overrides contains an invalid suffix or ISO country code")


def request(url: str, timeout: int = 90) -> bytes:
    """Fetch with authenticated GitHub API access when available and bounded retries."""
    headers = {"User-Agent": "worldepg/1.0 (+https://github.com/AT78/worldepg)"}
    if url.startswith("https://api.github.com/"):
        headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            retryable = exc.code in (429, 500, 502, 503, 504)
            body = exc.read().decode("utf-8", errors="replace").lower()
            if exc.code == 403 and ("rate limit" in body or exc.headers.get("X-RateLimit-Remaining") == "0"):
                retryable = True
            if not retryable or attempt == 4:
                raise
            retry_after = exc.headers.get("Retry-After", "")
            try:
                delay = int(retry_after) if retry_after else 0
            except ValueError:
                delay = 0
            delay = min(60, delay or (2 ** attempt))
            reset = exc.headers.get("X-RateLimit-Reset")
            if exc.code == 403 and reset:
                try:
                    reset_delay = max(1, int(reset) - int(time.time()))
                    delay = min(60, reset_delay)
                except ValueError:
                    pass
            print(f"HTTP {exc.code} for {url}; retrying in {delay}s (attempt {attempt + 1}/5)")
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == 4:
                raise
            delay = min(30, 2 ** attempt)
            print(f"Network error for {url}: {exc}; retrying in {delay}s (attempt {attempt + 1}/5)")
            time.sleep(delay)
    raise RuntimeError("Request retries exhausted")


def discover_feeds() -> list[dict]:
    listing = json.loads(request(API_URL).decode("utf-8"))
    feeds = []
    for item in listing:
        match = re.fullmatch(r"epg(\d+)\.xml\.gz", item.get("name", ""))
        if match and item.get("type") == "file":
            feeds.append({
                "id": int(match.group(1)),
                "name": item["name"],
                "url": item.get("download_url") or f"{RAW_BASE}/{item['name']}",
                "size_bytes": item.get("size", 0),
            })
    return sorted(feeds, key=lambda item: item["id"])


def upstream_revision() -> dict:
    """Record the exact upstream commit used for a reproducible candidate build."""
    api_repository = REPOSITORY.replace("https://github.com/", "https://api.github.com/repos/", 1).rstrip("/")
    try:
        payload = json.loads(request(f"{api_repository}/commits/main").decode("utf-8"))
        commit = payload.get("sha")
        committed_at = payload.get("commit", {}).get("committer", {}).get("date")
        return {"commit": commit, "committed_at": committed_at}
    except Exception as exc:
        return {"commit": None, "error": f"{type(exc).__name__}: {exc}"[:300]}


def download_feed(feed: dict) -> tuple[dict, Path | None, str | None]:
    path = WORK / feed["name"]
    try:
        data = request(feed["url"], timeout=180)
        if len(data) < 100 or not data.startswith(b"\x1f\x8b"):
            raise ValueError("Response is not a valid gzip file or is unexpectedly small")
        path.write_bytes(data)
        # Verify gzip integrity before attempting XML parsing.
        with gzip.open(path, "rb") as stream:
            stream.read(1)
        return feed, path, None
    except Exception as exc:
        path.unlink(missing_ok=True)
        return feed, None, f"{type(exc).__name__}: {exc}"[:500]


def parse_xmltv_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    match = re.match(r"^(\d{14})(?:\s*([+-]\d{4}))?", value.strip())
    if not match:
        return None
    try:
        naive = datetime.strptime(match.group(1), "%Y%m%d%H%M%S")
        offset = match.group(2)
        if offset:
            sign = 1 if offset[0] == "+" else -1
            minutes = int(offset[1:3]) * 60 + int(offset[3:5])
            from datetime import timedelta
            return naive.replace(tzinfo=timezone(sign * timedelta(minutes=minutes))).astimezone(timezone.utc)
        # XMLTV timestamps without an offset are treated as UTC and recorded as such.
        return naive.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def channel_country(channel: ET.Element) -> str | None:
    # Prefer explicit XMLTV country metadata; then use the standard two-letter
    # suffix convention used by many XMLTV channel IDs.
    for node in channel.findall("country"):
        value = (node.text or "").strip().upper()
        if value in COUNTRY_CODES:
            return value.lower()
    channel_id = (channel.get("id") or "").lower()
    suffix_match = re.search(r"\.([^.]+)$", channel_id)
    if suffix_match:
        suffix = suffix_match.group(1).strip().casefold()
        override = COUNTRY_SUFFIX_OVERRIDES.get(suffix)
        if override:
            return override.lower()
        if re.fullmatch(r"[a-z]{2}", suffix):
            if suffix == "uk":
                return "gb"
            if suffix.upper() in COUNTRY_CODES:
                return suffix
    return None


def normalized_display_name(value: str | None) -> str:
    """Normalise an XMLTV display name conservatively for supplemental matching."""
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def channel_names_match(primary_channel: ET.Element, source_channel: ET.Element) -> bool:
    """Require at least one normalised display-name alias to match."""
    primary_names = {
        normalized_display_name(node.text)
        for node in primary_channel.findall("display-name")
        if normalized_display_name(node.text)
    }
    source_names = {
        normalized_display_name(node.text)
        for node in source_channel.findall("display-name")
        if normalized_display_name(node.text)
    }
    return bool(primary_names & source_names)

def programme_key(programme: ET.Element) -> tuple:
    return (
        programme.get("channel", ""),
        programme.get("start", ""),
        programme.get("stop", ""),
        (programme.findtext("title") or "").strip().casefold(),
    )


def xml_bytes(channels: dict, programmes: list[ET.Element]) -> bytes:
    root = ET.Element("tv", {
        "generator-info-name": "worldepg",
        "generator-info-url": "https://github.com/AT78/worldepg",
    })
    for channel_id in sorted(channels):
        root.append(channels[channel_id])
    for programme in sorted(programmes, key=lambda p: (p.get("start", ""), p.get("channel", ""))):
        root.append(programme)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)




def integrate_epgtalk(channel_nodes: dict, programme_nodes: dict, now: datetime, cutoff: datetime, coverage_state: dict) -> list[dict]:
    """Merge only the reviewed EPGTalk channel-ID allowlist; never infer mappings."""
    allowlist_path = ROOT / "config" / "epgtalk_mapping_allowlist.json"
    cfg = json.loads(allowlist_path.read_text(encoding="utf-8"))
    if cfg.get("target_days") != DAYS or DAYS != 7:
        raise ValueError("EPGTalk allowlist target window must remain seven days")
    base = "https://raw.githubusercontent.com/acidjesuz/EPGTalk/master"
    feed_countries = {
        "US_guide.xml.gz": "US",
        "US_local_guide.xml.gz": "US",
        "UK_guide.xml.gz": "GB",
        "Latino_guide.xml.gz": "MX",
    }
    approved = cfg.get("approved", [])
    statuses = []
    for feed_name, country in feed_countries.items():
        entries = [item for item in approved if item.get("feed") == feed_name]
        coverage_7_of_7_before = coverage_state["worldwide_7_of_7"]
        coverage_channels_improved = set()
        coverage_channels_reaching_7 = set()
        coverage_channel_days_added = 0
        row = {
            "provider": "EPGTalk",
            "feed": feed_name,
            "country": country,
            "approved_mappings": len(entries),
            "download": "pending",
            "programmes_seen": 0,
            "programmes_added": 0,
            "duplicates": 0,
            "unmapped_programmes": 0,
            "invalid_programmes": 0,
            "outside_target_window": 0,
        }
        try:
            if not entries:
                raise ValueError("No reviewed allowlist entries for feed")
            raw = request(f"{base}/{feed_name}", timeout=240)
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            source_root = ET.fromstring(raw)
            if source_root.tag != "tv":
                raise ValueError("Source XMLTV root is not tv")
            source_channels = {}
            for node in source_root.findall("channel"):
                cid = node.get("id")
                if not cid or cid in source_channels:
                    raise ValueError("Source feed has missing or duplicate channel IDs")
                source_channels[cid] = node
            target_ids = set()
            mapping = {}
            for item in entries:
                source_id = item["source_channel_id"]
                target_id = item["production_channel_id"]
                source_channel = source_channels.get(source_id)
                target_channel = channel_nodes.get(target_id)
                if source_channel is None:
                    raise ValueError(f"Allowlisted source channel missing: {source_id}")
                if target_channel is None:
                    raise ValueError(f"Production channel missing: {target_id}")
                if channel_country(target_channel) != country.lower():
                    raise ValueError(f"Production channel country mismatch: {target_id}")
                wanted = normalized_display_name(item.get("matched_display_name"))
                source_names = {normalized_display_name(n.text) for n in source_channel.findall("display-name")}
                target_names = {normalized_display_name(n.text) for n in target_channel.findall("display-name")}
                if not wanted or wanted not in source_names or wanted not in target_names:
                    raise ValueError(f"Strict display-name identity check failed: {source_id} -> {target_id}")
                if source_id in mapping or target_id in target_ids:
                    raise ValueError("Allowlist is not one-to-one within feed")
                mapping[source_id] = target_id
                target_ids.add(target_id)

            for source_programme in source_root.findall("programme"):
                row["programmes_seen"] += 1
                source_id = source_programme.get("channel", "")
                target_id = mapping.get(source_id)
                if target_id is None:
                    row["unmapped_programmes"] += 1
                    continue
                start = parse_xmltv_timestamp(source_programme.get("start"))
                stop = parse_xmltv_timestamp(source_programme.get("stop"))
                if not start or not stop or stop <= start:
                    row["invalid_programmes"] += 1
                    continue
                if stop <= now or start >= cutoff:
                    row["outside_target_window"] += 1
                    continue
                candidate = copy.deepcopy(source_programme)
                candidate.set("channel", target_id)
                key = programme_key(candidate)
                if key in programme_nodes:
                    row["duplicates"] += 1
                    continue
                programme_nodes[key] = candidate
                row["programmes_added"] += 1
                added_day, reached_7 = record_coverage_addition(target_id, candidate, now, coverage_state)
                if added_day:
                    coverage_channel_days_added += 1
                    coverage_channels_improved.add(target_id)
                if reached_7:
                    coverage_channels_reaching_7.add(target_id)
            row["download"] = "ok"
            row["quality"] = "supplemented" if row["programmes_added"] else "no_new_programmes"
        except Exception as exc:
            row["download"] = "failed"
            row["quality"] = "source_error"
            # Do not include request URLs or response bodies in status output.
            row["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            print(f"EPGTalk {feed_name} failed: {row['error']}")
        finally:
            row["coverage_7_of_7_before"] = coverage_7_of_7_before
            row["coverage_7_of_7_after"] = coverage_state["worldwide_7_of_7"]
            row["coverage_channels_improved"] = len(coverage_channels_improved)
            row["coverage_channel_days_added"] = coverage_channel_days_added
            row["coverage_channels_reaching_7_of_7"] = len(coverage_channels_reaching_7)
            statuses.append(row)
    return statuses


def record_coverage_addition(channel_id: str, programme: ET.Element, now: datetime, coverage_state: dict) -> tuple[bool, bool]:
    """Update marginal channel-day coverage; return (new day, newly reached 7/7)."""
    start = parse_xmltv_timestamp(programme.get("start"))
    if not start:
        return False, False
    day = (start.date() - now.date()).days
    if not 0 <= day < DAYS:
        return False, False
    offsets = coverage_state["days_by_channel"].setdefault(channel_id, set())
    if day in offsets:
        return False, False
    before = len(offsets)
    offsets.add(day)
    reached_7 = before == DAYS - 1 and len(offsets) == DAYS
    if reached_7:
        coverage_state["worldwide_7_of_7"] += 1
    return True, reached_7


def coverage_metrics(channels: dict, programmes: list[ET.Element], now: datetime) -> dict:
    """Return measured programme-start coverage for every channel in a partition."""
    daily_programmes = {str(day): 0 for day in range(DAYS)}
    daily_channels = {str(day): set() for day in range(DAYS)}
    for programme in programmes:
        start = parse_xmltv_timestamp(programme.get("start"))
        if start:
            day = (start.date() - now.date()).days
            if 0 <= day < DAYS:
                daily_programmes[str(day)] += 1
                daily_channels[str(day)].add(programme.get("channel", ""))
    per_channel = {}
    for channel_id in sorted(channels):
        offsets = sorted(int(day) for day, ids in daily_channels.items() if channel_id in ids)
        count = len(offsets)
        per_channel[channel_id] = {
            "day_offsets": offsets,
            "days_covered": count,
            "coverage": "7/7" if count == 7 else ("4-6/7" if count >= 4 else ("1-3/7" if count else "0/7")),
        }
    day_sets = [daily_channels[str(day)] for day in range(DAYS)]
    all_days_channels = set.intersection(*day_sets) if day_sets else set()
    return {
        "target_days": DAYS,
        "programme_starts_by_day": daily_programmes,
        "channels_with_programmes_by_day": {day: len(ids) for day, ids in daily_channels.items()},
        "channels_with_programmes_on_all_target_days": len(all_days_channels),
        "channel_count": len(channels),
        "country_channels": len(channels),
        "per_channel_seven_day_coverage": per_channel,
        "channel_coverage_summary": {
            "7/7": sum(1 for item in per_channel.values() if item["coverage"] == "7/7"),
            "4-6/7": sum(1 for item in per_channel.values() if item["coverage"] == "4-6/7"),
            "1-3/7": sum(1 for item in per_channel.values() if item["coverage"] == "1-3/7"),
            "0/7": sum(1 for item in per_channel.values() if item["coverage"] == "0/7"),
        },
    }


def feed_parse_diagnostic(path: Path, exc: Exception) -> dict:
    """Capture a short decompressed preview to distinguish HTML/truncation/XML defects."""
    diagnostic = {"parse_error": f"{type(exc).__name__}: {exc}"[:300]}
    if isinstance(exc, ET.ParseError):
        diagnostic["parse_position"] = list(exc.position) if getattr(exc, "position", None) else None
    try:
        with gzip.open(path, "rb") as stream:
            raw_sample = stream.read(2 * 1024 * 1024)
        preview = raw_sample[:256]
        diagnostic["decompressed_preview"] = preview.decode("utf-8", errors="replace").replace(chr(0), "?")
        diagnostic["decompressed_preview_bytes"] = len(raw_sample)
        diagnostic["compressed_bytes"] = path.stat().st_size
        position = getattr(exc, "position", None)
        if position:
            line_number, column = position
            lines = raw_sample.splitlines()
            if 0 < line_number <= len(lines):
                line = lines[line_number - 1]
                left = max(0, column - 80)
                right = min(len(line), column + 80)
                diagnostic["error_line_excerpt"] = line[left:right].decode("utf-8", errors="replace").replace(chr(0), "?")
                diagnostic["error_line_number"] = line_number
                diagnostic["error_column"] = column
    except Exception as preview_exc:
        diagnostic["preview_error"] = f"{type(preview_exc).__name__}: {preview_exc}"[:200]
    return diagnostic


def main() -> None:
    WORK.mkdir(exist_ok=True)
    started = datetime.now(timezone.utc)
    revision = upstream_revision()
    feeds = discover_feeds()
    if not feeds:
        raise RuntimeError("No epg<number>.xml.gz feeds were found in the upstream repository")

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(download_feed, feed) for feed in feeds]
        for future in concurrent.futures.as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda row: row[0]["id"])

    channel_nodes: dict[str, ET.Element] = {}
    programme_nodes: dict[tuple, ET.Element] = {}
    feed_status = []
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(days=DAYS)
    coverage_state = {"days_by_channel": defaultdict(set), "worldwide_7_of_7": 0}

    for feed, path, error in results:
        if error:
            feed_status.append({"feed": feed["name"], "epgenius_id": feed["id"], "download": "failed", "error": error})
            continue
        feed_channels = 0
        feed_programmes = 0
        timeshift_placeholders_skipped = 0
        # Stage each feed independently: a malformed feed must never leak partial
        # channels or programmes into the production candidate.
        staged_channels = {}
        staged_programmes = {}
        programme_records_seen = 0
        programme_records_with_valid_times = 0
        invalid_programme_times = 0
        programmes_expired_before_window = 0
        programmes_after_target_window = 0
        earliest_valid_start = None
        latest_valid_start = None
        try:
            with gzip.open(path, "rb") as stream:
                root = None
                for event, element in ET.iterparse(stream, events=("start", "end")):
                    if event == "start":
                        if root is None:
                            root = element
                        continue
                    if element.tag == "channel":
                        channel_id = element.get("id")
                        if channel_id:
                            if channel_id not in staged_channels and channel_id not in channel_nodes:
                                staged_channels[channel_id] = copy.deepcopy(element)
                            feed_channels += 1
                        element.clear()
                        if root is not None:
                            root.clear()
                    elif element.tag == "programme":
                        programme_records_seen += 1
                        channel_id = element.get("channel", "")
                        title = (element.findtext("title") or "").strip()
                        if channel_id.casefold() == "newvision.uk" and re.fullmatch(r"TimeShift\s+\d+", title, re.IGNORECASE):
                            timeshift_placeholders_skipped += 1
                            element.clear()
                            if root is not None:
                                root.clear()
                            continue
                        start_time = parse_xmltv_timestamp(element.get("start"))
                        stop_time = parse_xmltv_timestamp(element.get("stop"))
                        if not start_time or not stop_time or stop_time <= start_time:
                            invalid_programme_times += 1
                        else:
                            programme_records_with_valid_times += 1
                            if earliest_valid_start is None or start_time < earliest_valid_start:
                                earliest_valid_start = start_time
                            if latest_valid_start is None or start_time > latest_valid_start:
                                latest_valid_start = start_time
                            if stop_time <= now:
                                programmes_expired_before_window += 1
                            elif start_time >= cutoff:
                                programmes_after_target_window += 1
                            else:
                                key = programme_key(element)
                                if key not in programme_nodes and key not in staged_programmes:
                                    staged_programmes[key] = copy.deepcopy(element)
                                feed_programmes += 1
                        element.clear()
                        if root is not None:
                            root.clear()
            channel_nodes.update(staged_channels)
            coverage_7_of_7_before = coverage_state["worldwide_7_of_7"]
            coverage_channels_improved = set()
            coverage_channels_reaching_7 = set()
            coverage_channel_days_added = 0
            for staged_programme in staged_programmes.values():
                channel_id = staged_programme.get("channel", "")
                if channel_id in channel_nodes:
                    added_day, reached_7 = record_coverage_addition(channel_id, staged_programme, now, coverage_state)
                    if added_day:
                        coverage_channel_days_added += 1
                        coverage_channels_improved.add(channel_id)
                    if reached_7:
                        coverage_channels_reaching_7.add(channel_id)
            programme_nodes.update(staged_programmes)
            channels_added = len(staged_channels)
            programmes_added = len(staged_programmes)
            feed_status.append({
                "feed": feed["name"], "epgenius_id": feed["id"], "download": "ok",
                "channels_seen": feed_channels, "channels_added": channels_added,
                "duplicate_channels": max(0, feed_channels - channels_added),
                "programme_records_seen": programme_records_seen,
                "programme_records_with_valid_times": programme_records_with_valid_times,
                "invalid_programme_times": invalid_programme_times,
                "programmes_expired_before_window": programmes_expired_before_window,
                "programmes_after_target_window": programmes_after_target_window,
                "earliest_valid_programme_start": earliest_valid_start.isoformat() if earliest_valid_start else None,
                "latest_valid_programme_start": latest_valid_start.isoformat() if latest_valid_start else None,
                "programmes_in_window_seen": feed_programmes,
                "programmes_added": programmes_added,
                "duplicate_programmes": max(0, feed_programmes - programmes_added),
                "coverage_7_of_7_before": coverage_7_of_7_before,
                "coverage_7_of_7_after": coverage_state["worldwide_7_of_7"],
                "coverage_channels_improved": len(coverage_channels_improved),
                "coverage_channel_days_added": coverage_channel_days_added,
                "coverage_channels_reaching_7_of_7": len(coverage_channels_reaching_7),
                "timeshift_placeholders_skipped": timeshift_placeholders_skipped,
                "quality": "usable" if feed_programmes > 0 else ("no_channels" if feed_channels == 0 else "no_programmes_in_window"),
                "download_bytes": path.stat().st_size,
            })
        except Exception as exc:
            row = {"feed": feed["name"], "epgenius_id": feed["id"], "download": "invalid",
                   "error": f"{type(exc).__name__}: {exc}"[:500]}
            row.update(feed_parse_diagnostic(path, exc))
            feed_status.append(row)

    # Add only audited short-range supplements. Never import their channel records:
    # accept programmes only when the exact ID exists in the primary merge and its
    # primary channel is attributed to the configured country.
    supplemental_status = []
    for source in CONFIG.get("supplemental_sources", []):
        country = str(source.get("country", "")).upper()
        provider = str(source.get("provider", "supplemental"))
        coverage_7_of_7_before = coverage_state["worldwide_7_of_7"]
        coverage_channels_improved = set()
        coverage_channels_reaching_7 = set()
        coverage_channel_days_added = 0
        row = {
            "provider": provider,
            "country": country,
            "feed_tag": source.get("feed_tag"),
            "match_policy": source.get("match_policy", "exact_channel_id_and_country_only"),
            "download": "pending",
        }
        path = WORK / f"supplemental_{country.lower()}.xml.gz"
        try:
            data = request(source["url"], timeout=180)
            if len(data) < 100 or not data.startswith(b"\x1f\x8b"):
                raise ValueError("Response is not a valid gzip feed or is unexpectedly small")
            path.write_bytes(data)
            row["download_bytes"] = len(data)
            source_channel_ids = set()
            id_country_matched_channel_ids = set()
            matched_channel_ids = set()
            name_mismatch_channel_ids = set()
            require_name_match = "display_name" in str(row["match_policy"])
            programmes_seen = 0
            programmes_added = 0
            duplicate_programmes = 0
            invalid_programme_times = 0
            unmatched_programmes = 0
            wrong_country_programmes = 0
            name_mismatch_programmes = 0
            outside_window_programmes = 0
            with gzip.open(path, "rb") as stream:
                root = None
                for event, element in ET.iterparse(stream, events=("start", "end")):
                    if event == "start":
                        if root is None:
                            root = element
                        continue
                    if element.tag == "channel":
                        channel_id = element.get("id")
                        if channel_id:
                            source_channel_ids.add(channel_id)
                            primary_channel = channel_nodes.get(channel_id)
                            if primary_channel is not None and channel_country(primary_channel) == country.lower():
                                id_country_matched_channel_ids.add(channel_id)
                                if require_name_match and not channel_names_match(primary_channel, element):
                                    name_mismatch_channel_ids.add(channel_id)
                                else:
                                    matched_channel_ids.add(channel_id)
                        element.clear()
                        if root is not None:
                            root.clear()
                    elif element.tag == "programme":
                        programmes_seen += 1
                        channel_id = element.get("channel", "")
                        start = parse_xmltv_timestamp(element.get("start"))
                        stop = parse_xmltv_timestamp(element.get("stop"))
                        if not start or not stop or stop <= start:
                            invalid_programme_times += 1
                        elif channel_id not in source_channel_ids or channel_id not in channel_nodes:
                            unmatched_programmes += 1
                        elif channel_id in name_mismatch_channel_ids:
                            name_mismatch_programmes += 1
                        elif channel_id not in matched_channel_ids:
                            wrong_country_programmes += 1
                        elif stop <= now or start >= cutoff:
                            outside_window_programmes += 1
                        else:
                            key = programme_key(element)
                            if key in programme_nodes:
                                duplicate_programmes += 1
                            else:
                                programme_nodes[key] = copy.deepcopy(element)
                                programmes_added += 1
                                added_day, reached_7 = record_coverage_addition(channel_id, element, now, coverage_state)
                                if added_day:
                                    coverage_channel_days_added += 1
                                    coverage_channels_improved.add(channel_id)
                                if reached_7:
                                    coverage_channels_reaching_7.add(channel_id)
                        element.clear()
                        if root is not None:
                            root.clear()
            row.update({
                "download": "ok",
                "source_channels": len(source_channel_ids),
                "exact_id_and_country_matched_channels": len(id_country_matched_channel_ids),
                "exact_id_country_and_name_matched_channels": len(matched_channel_ids),
                "channel_name_mismatch_channels": len(name_mismatch_channel_ids),
                "programmes_seen": programmes_seen,
                "programmes_added": programmes_added,
                "duplicate_programmes": duplicate_programmes,
                "invalid_programme_times": invalid_programme_times,
                "programmes_skipped_unmatched_channel": unmatched_programmes,
                "programmes_skipped_wrong_country": wrong_country_programmes,
                "programmes_skipped_channel_name_mismatch": name_mismatch_programmes,
                "programmes_outside_target_window": outside_window_programmes,
                "coverage_7_of_7_before": coverage_7_of_7_before,
                "coverage_7_of_7_after": coverage_state["worldwide_7_of_7"],
                "coverage_channels_improved": len(coverage_channels_improved),
                "coverage_channel_days_added": coverage_channel_days_added,
                "coverage_channels_reaching_7_of_7": len(coverage_channels_reaching_7),
                "quality": "supplemented" if programmes_added else "no_new_programmes",
            })
        except Exception as exc:
            row.update({"download": "failed", "error": f"{type(exc).__name__}: {exc}"[:500]})
            print(f"Supplemental source {provider} {country} failed: {row['error']}")
        finally:
            path.unlink(missing_ok=True)
        supplemental_status.append(row)

    epgtalk_status = integrate_epgtalk(channel_nodes, programme_nodes, now, cutoff, coverage_state)

    if not channel_nodes or not programme_nodes:
        raise RuntimeError("No usable channel/programme data was collected; existing published feeds were preserved")

    # Keep only channels that have programmes in the selected coverage window.
    used_ids = {p.get("channel") for p in programme_nodes.values()}
    channel_nodes = {cid: node for cid, node in channel_nodes.items() if cid in used_ids}
    programme_nodes = {key: node for key, node in programme_nodes.items() if node.get("channel") in channel_nodes}
    if not channel_nodes or not programme_nodes:
        raise RuntimeError("Merged feed has no matched channel/programme pairs; preserving previous outputs")

    merged = xml_bytes(channel_nodes, list(programme_nodes.values()))
    (ROOT / "guide.xml").write_bytes(merged)
    (ROOT / "guide.epg").write_bytes(merged)
    with gzip.open(ROOT / "guide.xml.gz", "wb", compresslevel=9) as stream:
        stream.write(merged)

    country_channels: dict[str, dict] = defaultdict(dict)
    channel_to_country = {}
    for channel_id, channel in channel_nodes.items():
        country = channel_country(channel)
        if country:
            country_channels[country][channel_id] = channel
            channel_to_country[channel_id] = country
    suffix_override_counts_by_country = defaultdict(int)
    suffix_override_counts_by_suffix = defaultdict(int)
    for channel_id, channel in channel_nodes.items():
        has_valid_country_element = any(
            (node.text or "").strip().upper() in COUNTRY_CODES
            for node in channel.findall("country")
        )
        if has_valid_country_element:
            continue
        suffix_match = re.search(r"\.([^.]+)$", channel_id)
        if not suffix_match:
            continue
        suffix = suffix_match.group(1).strip().casefold()
        override_country = COUNTRY_SUFFIX_OVERRIDES.get(suffix)
        if override_country and channel_to_country.get(channel_id) == override_country.lower():
            suffix_override_counts_by_country[override_country] += 1
            suffix_override_counts_by_suffix[suffix] += 1

    country_programmes: dict[str, list] = defaultdict(list)
    for programme in programme_nodes.values():
        country = channel_to_country.get(programme.get("channel", ""))
        if country:
            country_programmes[country].append(programme)

    country_dir = ROOT / "countries"
    country_dir.mkdir(exist_ok=True)
    # Only replace country feeds after the worldwide feed has been successfully built.
    for old in country_dir.glob("*.xml"):
        old.unlink()
    for country, channels in sorted(country_channels.items()):
        (country_dir / f"{country}.xml").write_bytes(xml_bytes(channels, country_programmes[country]))

    succeeded = sum(1 for row in feed_status if row["download"] == "ok")
    feeds_without_programmes = [
        row["feed"] for row in feed_status
        if row.get("download") == "ok" and row.get("programmes_in_window_seen", 0) == 0
    ]
    report = {
        "generated_utc": started.isoformat(),
        "build_completed_utc": datetime.now(timezone.utc).isoformat(),
        "target_days": DAYS,
        "upstream_repository": REPOSITORY,
        "upstream_revision": revision,
        "upstream_feed_count": len(feeds),
        "feeds_downloaded_and_parsed": succeeded,
        "feeds_failed_or_invalid": len(feeds) - succeeded,
        "feeds_without_programmes_in_window": len(feeds_without_programmes),
        "feeds_without_programmes": feeds_without_programmes,
        "feeds": feed_status,
        "supplemental_sources": supplemental_status,
        "epgtalk_sources": epgtalk_status,
        "epgtalk_programmes_added": sum(row.get("programmes_added", 0) for row in epgtalk_status),
        "source_health": {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "primary": {"total": len(feed_status), "ok": sum(row.get("download") == "ok" for row in feed_status), "failed_or_invalid": sum(row.get("download") != "ok" for row in feed_status)},
            "supplemental": {"total": len(supplemental_status), "ok": sum(row.get("download") == "ok" for row in supplemental_status), "failed": sum(row.get("download") != "ok" for row in supplemental_status)},
            "epgtalk": {"total": len(epgtalk_status), "ok": sum(row.get("download") == "ok" for row in epgtalk_status), "failed": sum(row.get("download") != "ok" for row in epgtalk_status)},
        },
        "supplemental_programmes_added": sum(row.get("programmes_added", 0) for row in supplemental_status),
        "timeshift_placeholder_programmes_skipped": sum(row.get("timeshift_placeholders_skipped", 0) for row in feed_status),
        "channels": len(channel_nodes),
        "programmes": len(programme_nodes),
        "country_feeds": len(country_channels),
        "countries_with_feeds": sorted(country_channels),
        "iso_country_codes_configured": len(COUNTRY_CODES),
        "iso_country_codes_without_feeds": sorted(COUNTRY_CODES - {code.upper() for code in country_channels}),
        "country_method": "Valid XMLTV country element, then exact configured country_suffix_overrides, then ISO-3166-1 alpha-2 channel-ID suffix; .uk normalised to GB",
        "country_coverage": {},
        "coverage_note": "Seven-day target window. Actual schedule depth is measured per country and may be shorter. Supplemental feeds are short-range only and never extend or invent schedules. epgN is an EPGenius list identifier, not a country code.",
        "source_coverage_metric_method": "Marginal channel-day gains are attributed in feed integration order. A feed receives credit only when it adds a new programme record that introduces a previously uncovered channel-day; seven-day completions are counted when a channel first reaches all seven days.",
    }
    # Report actual programme-start depth for every channel, including channels
    # whose country cannot be reliably inferred from XMLTV metadata or channel ID.
    for country, programmes in sorted(country_programmes.items()):
        report["country_coverage"][country.upper()] = coverage_metrics(
            country_channels[country], programmes, now
        )

    unclassified_channels = {
        channel_id: channel for channel_id, channel in channel_nodes.items()
        if channel_id not in channel_to_country
    }
    unclassified_programmes = [
        programme for programme in programme_nodes.values()
        if programme.get("channel", "") in unclassified_channels
    ]
    report["unclassified_coverage"] = coverage_metrics(
        unclassified_channels, unclassified_programmes, now
    )
    report["unclassified_coverage"]["note"] = (
        "These channels have no valid XMLTV country element, standard two-letter ID suffix, "
        "or exact suffix in the explicit country_suffix_overrides allowlist; no country was guessed."
    )
    raw_country_values = defaultdict(int)
    unclassified_id_suffixes = defaultdict(int)
    unclassified_channels_with_country_elements = 0
    for channel_id, channel in unclassified_channels.items():
        has_country_element = False
        for country_node in channel.findall("country"):
            value = (country_node.text or "").strip()
            if value:
                raw_country_values[value] += 1
                has_country_element = True
        if has_country_element:
            unclassified_channels_with_country_elements += 1
        suffix_match = re.search(r"\.([^.]+)$", channel_id)
        if suffix_match:
            unclassified_id_suffixes[suffix_match.group(1)] += 1
    report["country_attribution_audit"] = {
        "unclassified_channels_with_country_elements": unclassified_channels_with_country_elements,
        "country_suffix_overrides": COUNTRY_SUFFIX_OVERRIDES,
        "suffix_override_channels_by_country": dict(sorted(suffix_override_counts_by_country.items())),
        "suffix_override_channels_by_suffix": dict(sorted(suffix_override_counts_by_suffix.items())),
        "raw_country_element_values": dict(sorted(raw_country_values.items(), key=lambda item: (-item[1], item[0]))[:100]),
        "channel_id_suffixes": dict(sorted(unclassified_id_suffixes.items(), key=lambda item: (-item[1], item[0]))[:100]),
        "note": "Only exact suffixes listed in country_suffix_overrides are assigned; all other suffixes remain evidence only."
    }
    report["country_attributed_channels"] = sum(len(channels) for channels in country_channels.values())
    report["unclassified_channels"] = len(unclassified_channels)
    report["channel_accounting"] = {
        "worldwide_channels": len(channel_nodes),
        "country_attributed_channels": report["country_attributed_channels"],
        "unclassified_channels": report["unclassified_channels"],
        "accounted_for": report["country_attributed_channels"] + report["unclassified_channels"],
    }
    (ROOT / "status.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(WORK, ignore_errors=True)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
