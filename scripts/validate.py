#!/usr/bin/env python3
"""Validate generated XMLTV outputs without loading multi-million-row feeds into memory."""
import gzip
import json
import re
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent


def parse(path, compressed=False):
    """Stream-parse an XMLTV file and check programme channel references."""
    opener = gzip.open if compressed else open
    root = None
    root_tag = None
    channels = set()
    referenced_channels = set()
    channel_count = 0
    programme_count = 0

    with opener(path, "rb") as stream:
        for event, element in ET.iterparse(stream, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = element
                    root_tag = element.tag
                    if root_tag != "tv":
                        raise ValueError(f"{path}: root element must be tv")
                continue

            if element.tag == "channel":
                channel_id = element.get("id")
                if channel_id:
                    channels.add(channel_id)
                    channel_count += 1
            elif element.tag == "programme":
                channel_id = element.get("channel")
                if channel_id:
                    referenced_channels.add(channel_id)
                title = (element.findtext("title") or "").strip()
                if channel_id and channel_id.casefold() == "newvision.uk" and re.fullmatch(r"TimeShift\s+\d+", title, re.IGNORECASE):
                    raise ValueError(f"{path}: synthetic TimeShift placeholder remains on newvision.uk")
                programme_count += 1

            if element.tag in ("channel", "programme"):
                # Release the processed record and all previously completed
                # siblings from the root, keeping memory bounded while parsing.
                root.clear()

    if root_tag != "tv":
        raise ValueError(f"{path}: empty or invalid XMLTV document")

    missing = referenced_channels - channels
    if missing:
        sample = ", ".join(sorted(missing)[:5])
        raise ValueError(
            f"{path}: {len(missing)} programme channel reference(s) "
            f"have no matching channel (examples: {sample})"
        )
    if programme_count and not channels:
        raise ValueError(f"{path}: programmes without channels")

    return channel_count, programme_count


def main():
    for name in ("guide.xml", "guide.epg"):
        path = ROOT / name
        if not path.exists():
            raise FileNotFoundError(path)
        channel_count, programme_count = parse(path)
        print(f"{name}: {channel_count} channels, {programme_count} programmes")

    compressed_path = ROOT / "guide.xml.gz"
    if not compressed_path.exists():
        raise FileNotFoundError(compressed_path)
    channel_count, programme_count = parse(compressed_path, compressed=True)
    print(
        f"guide.xml.gz: {channel_count} channels, "
        f"{programme_count} programmes (stream-validated)"
    )

    report = json.loads((ROOT / "status.json").read_text())
    if report.get("target_days") != 7:
        raise ValueError("status target_days should be 7")

    countries = ROOT / "countries"
    country_files = list(countries.glob("*.xml"))
    coverage = report.get("country_coverage")
    if not isinstance(coverage, dict):
        raise ValueError("status.json is missing country_coverage")
    expected_days = {str(day) for day in range(7)}
    for path in country_files:
        country_channels, country_programmes = parse(path)
        code = path.stem.upper()
        country_report = coverage.get(code)
        if not country_report:
            raise ValueError(f"status.json has no coverage report for {code}")
        if country_report.get("target_days") != 7:
            raise ValueError(f"{code}: country coverage target_days must be 7")
        day_counts = country_report.get("programme_starts_by_day", {})
        channel_counts = country_report.get("channels_with_programmes_by_day", {})
        if set(day_counts) != expected_days or set(channel_counts) != expected_days:
            raise ValueError(f"{code}: country coverage must report all seven target days")
        if country_report.get("country_channels") != country_channels:
            raise ValueError(f"{code}: country channel count in status.json does not match XML")
        if any(int(value) < 0 for value in day_counts.values()) or any(int(value) < 0 for value in channel_counts.values()):
            raise ValueError(f"{code}: negative country coverage count")
        if any(int(value) > country_channels for value in channel_counts.values()):
            raise ValueError(f"{code}: daily channel coverage exceeds country channel count")
        per_channel = country_report.get("per_channel_seven_day_coverage")
        summary = country_report.get("channel_coverage_summary")
        if not isinstance(per_channel, dict) or len(per_channel) != country_channels:
            raise ValueError(f"{code}: per-channel seven-day coverage is missing or incomplete")
        expected_categories = {"7/7", "4-6/7", "1-3/7", "0/7"}
        if not isinstance(summary, dict) or set(summary) != expected_categories:
            raise ValueError(f"{code}: per-channel coverage summary categories are invalid")
        calculated = {category: 0 for category in expected_categories}
        for channel_id, item in per_channel.items():
            offsets = item.get("day_offsets")
            if not isinstance(offsets, list) or offsets != sorted(set(offsets)) or any(not isinstance(day, int) or day < 0 or day > 6 for day in offsets):
                raise ValueError(f"{code}: invalid day offsets for channel {channel_id}")
            count = len(offsets)
            expected = "7/7" if count == 7 else ("4-6/7" if count >= 4 else ("1-3/7" if count else "0/7"))
            if item.get("days_covered") != count or item.get("coverage") != expected:
                raise ValueError(f"{code}: inconsistent coverage for channel {channel_id}")
            calculated[expected] += 1
        if any(int(summary[key]) != calculated[key] for key in expected_categories):
            raise ValueError(f"{code}: coverage summary does not match per-channel entries")
    epgtalk = report.get("epgtalk_sources", [])
    expected_epgtalk = {"US_guide.xml.gz", "US_local_guide.xml.gz", "UK_guide.xml.gz", "Latino_guide.xml.gz"}
    if {row.get("feed") for row in epgtalk} != expected_epgtalk:
        raise ValueError("status.json must report the four reviewed EPGTalk feeds only")
    if any("Sports" in row.get("feed", "") for row in epgtalk):
        raise ValueError("Sports sidecar must not be merged into production country feeds")
    health = report.get("source_health", {})
    for source_name in ("primary", "supplemental", "epgtalk"):
        source_health = health.get(source_name)
        if not isinstance(source_health, dict) or source_health.get("total") != source_health.get("ok", 0) + source_health.get("failed_or_invalid", source_health.get("failed", 0)):
            raise ValueError(f"status.json source health is missing or inconsistent for {source_name}")
    print(f"Validated {len(country_files)} country files, per-channel seven-day coverage, source health and compressed guide")


if __name__ == "__main__":
    main()
