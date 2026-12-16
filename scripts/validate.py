#!/usr/bin/env python3
"""Validate generated XMLTV outputs without loading multi-million-row feeds into memory."""
import gzip
import json
import re
from pathlib import Path
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config" / "sources.json").read_text(encoding="utf-8"))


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

    return channel_count, programme_count, channels


def main():
    for name in ("guide.xml", "guide.epg"):
        path = ROOT / name
        if not path.exists():
            raise FileNotFoundError(path)
        channel_count, programme_count, _ = parse(path)
        print(f"{name}: {channel_count} channels, {programme_count} programmes")

    compressed_path = ROOT / "guide.xml.gz"
    if not compressed_path.exists():
        raise FileNotFoundError(compressed_path)
    channel_count, programme_count, worldwide_channel_ids = parse(compressed_path, compressed=True)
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
    country_codes = {str(code).upper() for code in CONFIG.get("iso_country_codes", [])}
    suffix_overrides = {
        str(suffix).strip().casefold(): str(country).strip().upper()
        for suffix, country in CONFIG.get("country_suffix_overrides", {}).items()
    }
    if any(not suffix or country not in country_codes for suffix, country in suffix_overrides.items()):
        raise ValueError("config country_suffix_overrides contains an invalid suffix or ISO country code")
    attribution = report.get("country_attribution_audit", {})
    if attribution.get("country_suffix_overrides") != suffix_overrides:
        raise ValueError("status.json country suffix overrides do not match config")
    override_country_counts = attribution.get("suffix_override_channels_by_country")
    override_suffix_counts = attribution.get("suffix_override_channels_by_suffix")
    if not isinstance(override_country_counts, dict) or not isinstance(override_suffix_counts, dict):
        raise ValueError("status.json is missing country suffix override contribution counts")
    if set(override_country_counts) - country_codes or set(override_suffix_counts) - set(suffix_overrides):
        raise ValueError("status.json reports unknown country suffix override keys")
    if any(not isinstance(v, int) or v < 0 for v in list(override_country_counts.values()) + list(override_suffix_counts.values())):
        raise ValueError("status.json has invalid country suffix override contribution counts")
    if sum(override_country_counts.values()) != sum(override_suffix_counts.values()):
        raise ValueError("country and suffix override contribution totals do not match")
    expected_days = {str(day) for day in range(7)}
    for path in country_files:
        country_channels, country_programmes, country_channel_ids = parse(path)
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
        if set(country_report.get("per_channel_seven_day_coverage", {})) != country_channel_ids:
            raise ValueError(f"{code}: per-channel coverage IDs do not exactly match country XML")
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
    unclassified = report.get("unclassified_coverage")
    if not isinstance(unclassified, dict):
        raise ValueError("status.json is missing unclassified_coverage")
    unclassified_count = unclassified.get("channel_count")
    unclassified_per_channel = unclassified.get("per_channel_seven_day_coverage")
    if not isinstance(unclassified_count, int) or not isinstance(unclassified_per_channel, dict):
        raise ValueError("unclassified coverage must include channel_count and per-channel coverage")
    if len(unclassified_per_channel) != unclassified_count:
        raise ValueError("unclassified per-channel coverage count is incomplete")
    for channel_id in unclassified_per_channel:
        suffix = channel_id.rsplit(".", 1)[-1].strip().casefold() if "." in channel_id else ""
        if suffix in suffix_overrides:
            raise ValueError(f"channel {channel_id} uses an approved country suffix but remains unclassified")
    unclassified_days = unclassified.get("programme_starts_by_day", {})
    unclassified_daily_channels = unclassified.get("channels_with_programmes_by_day", {})
    if set(unclassified_days) != expected_days or set(unclassified_daily_channels) != expected_days:
        raise ValueError("unclassified coverage must report all seven target days")
    if any(int(value) < 0 for value in unclassified_days.values()):
        raise ValueError("unclassified coverage has negative daily programme counts")
    if any(int(value) < 0 or int(value) > unclassified_count for value in unclassified_daily_channels.values()):
        raise ValueError("unclassified daily channel coverage is outside valid bounds")
    if set(unclassified_per_channel) & set().union(*[
        set(item.get("per_channel_seven_day_coverage", {}))
        for item in coverage.values()
    ]):
        raise ValueError("a channel is counted as both country-attributed and unclassified")
    expected_categories = {"7/7", "4-6/7", "1-3/7", "0/7"}
    summary = unclassified.get("channel_coverage_summary")
    if not isinstance(summary, dict) or set(summary) != expected_categories:
        raise ValueError("unclassified channel coverage summary categories are invalid")
    calculated = {category: 0 for category in expected_categories}
    for channel_id, item in unclassified_per_channel.items():
        offsets = item.get("day_offsets")
        if not isinstance(offsets, list) or offsets != sorted(set(offsets)) or any(
            not isinstance(day, int) or day < 0 or day > 6 for day in offsets
        ):
            raise ValueError(f"unclassified: invalid day offsets for channel {channel_id}")
        count = len(offsets)
        expected = "7/7" if count == 7 else ("4-6/7" if count >= 4 else ("1-3/7" if count else "0/7"))
        if item.get("days_covered") != count or item.get("coverage") != expected:
            raise ValueError(f"unclassified: inconsistent coverage for channel {channel_id}")
        calculated[expected] += 1
    if any(int(summary[key]) != calculated[key] for key in expected_categories):
        raise ValueError("unclassified coverage summary does not match per-channel entries")

    country_ids = set().union(*[
        set(item.get("per_channel_seven_day_coverage", {}))
        for item in coverage.values()
    ]) if coverage else set()
    accounted_ids = country_ids | set(unclassified_per_channel)
    accounting = report.get("channel_accounting", {})
    if accounting.get("worldwide_channels") != channel_count:
        raise ValueError("status.json worldwide channel count does not match guide.xml.gz")
    if accounting.get("country_attributed_channels") != len(country_ids):
        raise ValueError("status.json country-attributed channel count is inconsistent")
    if accounting.get("unclassified_channels") != unclassified_count:
        raise ValueError("status.json unclassified channel count is inconsistent")
    if accounting.get("accounted_for") != channel_count or len(accounted_ids) != channel_count:
        raise ValueError("not all worldwide channels are accounted for exactly once")
    if accounted_ids != worldwide_channel_ids:
        missing = worldwide_channel_ids - accounted_ids
        extra = accounted_ids - worldwide_channel_ids
        raise ValueError(
            f"channel accounting IDs differ from worldwide guide (missing={len(missing)}, extra={len(extra)})"
        )
    if set(coverage) != {path.stem.upper() for path in country_files}:
        raise ValueError("country coverage keys do not exactly match country XML files")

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
