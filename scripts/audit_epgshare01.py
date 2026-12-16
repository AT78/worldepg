#!/usr/bin/env python3
"""Read-only audit of epgshare01 XMLTV feeds; never changes production outputs."""
from __future__ import annotations
import gzip, io, json, re, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://epgshare01.online/epgshare01/"
PRIMARY_API = "https://api.github.com/repos/ferteque/Curated-M3U-Repository/contents?ref=main"
RELEASE = "https://github.com/AT78/worldepg/releases/download/latest"
NOW = datetime.now(timezone.utc)
OUT = Path("epgshare01-audit.json")
PRIORITY = {
    "UK1": "GB", "US2": "US", "US_LOCALS1": "US",
    "CA2": "CA", "AU1": "AU", "DE1": "DE", "FR1": "FR",
}
SPECIAL = {"ALL_SOURCES1", "DUMMY_CHANNELS", "US_SPORTS1", "US_LOCALS1", "US_LOCALS2",
           "ALJAZEERA1", "ASIANTELEVISION1", "BEIN1", "DELUXEMUSIC1",
           "DIRECTVSPORTS1", "DISTROTV1", "DRAFTKINGS1", "FANDUEL1",
           "PAC-12", "PLEX1", "POWERNATION1", "RAKUTEN1", "RAKUTEN_DE1",
           "RAKUTEN_EN1", "RAKUTEN_ES1", "RAKUTEN_FR1", "RAKUTEN_IT1",
           "RAKUTEN_NL1", "RAKUTEN_PL1", "RALLY_TV1", "SPORTKLUB1",
           "SSPORTPLUS1", "TBNPLUS1", "THESPORTPLUS1", "viva-russia.ru"}
ISO2 = set("""AE AL AR AT AU BA BB BE BG BR CA CH CL CO CR CY CZ DE DK DO EC EG ES FI FR GB GR HK HR HU ID IE IL IN IT JM JP KE KR LT LV MT MX MY NG NL NO NZ PA PE PH PK PL PT RO RS SA SE SG SK SV TR US UY VN ZA""".split())

def get(url, timeout=180, limit=100*1024*1024):
    req = urllib.request.Request(url, headers={"User-Agent":"worldepg-epgshare01-audit/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if r.status != 200: raise RuntimeError(f"HTTP {r.status}")
        data = r.read(limit + 1)
        if len(data) > limit: raise RuntimeError(f"download exceeds {limit} bytes")
        return data, r.headers.get("Last-Modified"), r.geturl()

def discover():
    html, _, _ = get(BASE, 60, 8*1024*1024)
    names = sorted(set(re.findall(r'epg_ripper_([A-Za-z0-9_.-]+)\.xml\.gz', html.decode("utf-8","replace"))))
    if not names: raise RuntimeError("No epg_ripper XML gzip feeds found in directory listing")
    return names

def country_for(tag):
    if tag in PRIORITY: return PRIORITY[tag]
    if tag in SPECIAL or tag in {"US2"}: return None
    m = re.fullmatch(r"([A-Z]{2})\d+", tag.upper())
    if m and m.group(1) in ISO2: return m.group(1)
    return None

def parse_ts(s):
    m = re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?", s or "")
    if not m: return None
    try:
        d = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
        if m.group(2):
            from datetime import timedelta
            mins = (int(m.group(3))*60+int(m.group(4))) * (1 if m.group(2)=="+" else -1)
            return d.replace(tzinfo=timezone(timedelta(minutes=mins))).astimezone(timezone.utc)
        return d.replace(tzinfo=timezone.utc)
    except ValueError: return None

def inspect(data):
    """Parse gzip or plain XMLTV and capture exact channel/programme identity."""
    stream = gzip.GzipFile(fileobj=io.BytesIO(data)) if data[:2] == bytes((31, 139)) else io.BytesIO(data)
    channels = {}
    programme_keys = set()
    programmes = 0
    invalid = 0
    starts = {str(i): 0 for i in range(7)}
    channel_days = {str(i): set() for i in range(7)}
    min_start = None
    max_stop = None
    timeshift_channels = []
    timeshift_programme_titles = []
    timeshift_channel_programmes = 0
    with stream as source:
        for _, el in ET.iterparse(source, events=("end",)):
            if el.tag == "channel":
                cid = el.get("id")
                names = [((n.text or "").strip()) for n in el.findall("display-name") if (n.text or "").strip()]
                if cid:
                    channels[cid] = names
                    searchable = (cid + " " + " ".join(names)).casefold()
                    normalized = searchable.replace(" ", "").replace("_", "").replace("-", "")
                    if cid.casefold() in {"ts", "timeshift"} or "timeshift" in normalized:
                        timeshift_channels.append({"id": cid, "display_names": names[:5]})
                el.clear()
            elif el.tag == "programme":
                programmes += 1
                st, sp = parse_ts(el.get("start", "")), parse_ts(el.get("stop", ""))
                title = (el.findtext("title") or "").strip()
                programme_channel = el.get("channel", "")
                is_ts_channel = programme_channel.casefold() in {"ts", "timeshift"}
                if is_ts_channel:
                    timeshift_channel_programmes += 1
                normalized_title = title.casefold().replace(" ", "").replace("_", "").replace("-", "")
                if (is_ts_channel or "timeshift" in normalized_title) and len(timeshift_programme_titles) < 100:
                    timeshift_programme_titles.append({"channel_id": programme_channel, "title": title})
                if not st or not sp or sp <= st:
                    invalid += 1
                else:
                    delta = (st.date() - NOW.date()).days
                    if 0 <= delta <= 6:
                        starts[str(delta)] += 1
                        channel_days[str(delta)].add(el.get("channel", ""))
                        if sp > NOW:
                            programme_keys.add((el.get("channel", ""), el.get("start", ""), el.get("stop", ""), title.casefold()))
                    min_start = st if min_start is None or st < min_start else min_start
                    max_stop = sp if max_stop is None or sp > max_stop else max_stop
                el.clear()
    return {
        "channels": channels,
        "programme_keys": programme_keys,
        "programme_count": programmes,
        "invalid_times": invalid,
        "programme_starts_by_day": starts,
        "channels_with_programmes_by_day": {k: len(v) for k, v in channel_days.items()},
        "earliest_programme_start_utc": min_start.isoformat() if min_start else None,
        "latest_programme_stop_utc": max_stop.isoformat() if max_stop else None,
        "timeshift_named_channels": timeshift_channels,
        "timeshift_channel_programme_count": timeshift_channel_programmes,
        "timeshift_programme_title_examples": timeshift_programme_titles,
    }


def inspect_worldwide_timeshift(data):
    """Lightweight scan of the published worldwide guide for TS placeholders."""
    if data[:2] != bytes((31, 139)):
        raise ValueError("latest guide.xml.gz is not gzip-compressed")
    channels = []
    programme_title_examples = []
    ts_programmes = 0
    title_matches = 0
    stream = gzip.GzipFile(fileobj=io.BytesIO(data))
    root = None
    with stream as source:
        for event, el in ET.iterparse(source, events=("start", "end")):
            if event == "start":
                if root is None:
                    root = el
                continue
            if el.tag == "channel":
                cid = el.get("id", "")
                names = [((n.text or "").strip()) for n in el.findall("display-name") if (n.text or "").strip()]
                searchable = (cid + " " + " ".join(names)).casefold()
                normalized = searchable.replace(" ", "").replace("_", "").replace("-", "")
                if cid.casefold() in {"ts", "timeshift"} or "timeshift" in normalized:
                    channels.append({"id": cid, "display_names": names[:5]})
            elif el.tag == "programme":
                cid = el.get("channel", "")
                title = (el.findtext("title") or "").strip()
                is_ts = cid.casefold() in {"ts", "timeshift"}
                if is_ts:
                    ts_programmes += 1
                normalized_title = title.casefold().replace(" ", "").replace("_", "").replace("-", "")
                if "timeshift" in normalized_title:
                    title_matches += 1
                if (is_ts or "timeshift" in normalized_title) and len(programme_title_examples) < 100:
                    programme_title_examples.append({"channel_id": cid, "title": title, "start": el.get("start", "")})
                el.clear()
                if root is not None:
                    root.clear()
    return {
        "matching_channel_count": len(channels),
        "matching_channels": channels[:200],
        "programmes_on_TS_or_TimeShift_channel": ts_programmes,
        "programme_titles_containing_timeshift": title_matches,
        "programme_examples": programme_title_examples,
    }


def scan_primary_timeshift_sources():
    """Trace synthetic TimeShift entries in the primary epgN feeds."""
    try:
        listing_data, _, _ = get(PRIMARY_API, 60, 8*1024*1024)
        listing = json.loads(listing_data.decode("utf-8"))
        feeds = [item for item in listing
                 if item.get("type") == "file" and re.fullmatch(r"epg\d+\.xml\.gz", item.get("name", ""))]
    except Exception as e:
        return {"status":"failed", "error":f"{type(e).__name__}: {e}"[:400]}
    def inspect_primary(item):
        row = {"feed":item["name"], "newvision_channel":False, "timeshift_title_count":0,
               "newvision_timeshift_title_count":0, "channel_names":[], "examples":[]}
        try:
            data, modified, _ = get(item.get("download_url") or
                f"https://raw.githubusercontent.com/ferteque/Curated-M3U-Repository/main/{item['name']}",
                180, 300*1024*1024)
            if data[:2] != bytes((31,139)):
                raise ValueError("primary feed is not gzip-compressed")
            row["last_modified"] = modified
            stream = gzip.GzipFile(fileobj=io.BytesIO(data))
            root = None
            with stream as source:
                for event, el in ET.iterparse(source, events=("start","end")):
                    if event == "start":
                        if root is None: root = el
                        continue
                    if el.tag == "channel":
                        cid = el.get("id","")
                        names = [((n.text or "").strip()) for n in el.findall("display-name") if (n.text or "").strip()]
                        if cid.casefold() == "newvision.uk":
                            row["newvision_channel"] = True
                            row["channel_names"] = names[:8]
                        el.clear()
                        if root is not None: root.clear()
                    elif el.tag == "programme":
                        cid = el.get("channel","")
                        title = (el.findtext("title") or "").strip()
                        normalized = title.casefold().replace(" ","").replace("_","").replace("-","")
                        if "timeshift" in normalized:
                            row["timeshift_title_count"] += 1
                            if cid.casefold() == "newvision.uk":
                                row["newvision_timeshift_title_count"] += 1
                            if len(row["examples"]) < 20:
                                row["examples"].append({"channel_id":cid,"title":title,"start":el.get("start","")})
                        el.clear()
                        if root is not None: root.clear()
            row["result"] = "valid"
        except Exception as e:
            row["result"] = "failed"
            row["error"] = f"{type(e).__name__}: {e}"[:300]
        return row
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(inspect_primary, item) for item in feeds]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda x:x["feed"])
    return {
        "status":"scanned",
        "discovered_primary_feeds":len(feeds),
        "valid_primary_feeds":sum(x.get("result")=="valid" for x in results),
        "failed_primary_feeds":[x for x in results if x.get("result")!="valid"],
        "feeds_with_newvision_channel":[x for x in results if x.get("newvision_channel")],
        "feeds_with_timeshift_titles":[x for x in results if x.get("timeshift_title_count",0)],
    }

def normalize_channel_name(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())

def audit_one(tag):
    t=time.monotonic(); url=BASE+f"epg_ripper_{tag}.xml.gz"
    row={"feed_tag":tag,"url":url,"country_candidate":country_for(tag)}
    try:
        data, modified, final_url=get(url)
        parsed=inspect(data)
        row.update({"result":"valid","http_status":200,"last_modified":modified,
                    "final_url":final_url,"compressed_bytes":len(data),
                    "channel_count":len(parsed["channels"]), **{k:v for k,v in parsed.items() if k not in {"channels", "programme_keys"}}})
        cc=country_for(tag)
        if cc:
            try:
                raw,_,_=get(f"{RELEASE}/{cc.lower()}.xml",180,220*1024*1024)
                baseline=inspect(raw)
                exact=set(parsed["channels"]) & set(baseline["channels"])
                name_matches=set()
                name_mismatches=[]
                for cid in exact:
                    source_names={normalize_channel_name(n) for n in parsed["channels"][cid] if normalize_channel_name(n)}
                    production_names={normalize_channel_name(n) for n in baseline["channels"][cid] if normalize_channel_name(n)}
                    if source_names & production_names:
                        name_matches.add(cid)
                    elif len(name_mismatches)<50:
                        name_mismatches.append({"id":cid,"epgshare_names":parsed["channels"][cid][:4],
                                                "production_names":baseline["channels"][cid][:4]})
                source_keys={k for k in parsed["programme_keys"] if k[0] in name_matches}
                baseline_keys={k for k in baseline["programme_keys"] if k[0] in name_matches}
                new_keys = source_keys - baseline_keys
                def matched_day_coverage(keys):
                    starts = {str(day): 0 for day in range(7)}
                    channels = {str(day): set() for day in range(7)}
                    for key in keys:
                        start = parse_ts(key[1])
                        if start:
                            day = (start.date() - NOW.date()).days
                            if 0 <= day <= 6:
                                starts[str(day)] += 1
                                channels[str(day)].add(key[0])
                    return {
                        "programme_starts_by_day": starts,
                        "channels_with_programmes_by_day": {day: len(ids) for day, ids in channels.items()}
                    }
                source_matched_coverage = matched_day_coverage(source_keys)
                new_matched_coverage = matched_day_coverage(new_keys)
                source_unmatched = sorted(set(parsed["channels"]) - set(baseline["channels"]))
                production_unmatched = sorted(set(baseline["channels"]) - set(parsed["channels"]))
                row.update({"production_baseline":"available","production_channel_count":len(baseline["channels"]),
                            "exact_channel_id_matches":len(exact),
                            "exact_channel_id_match_details":[{"id":cid,"epgshare_names":parsed["channels"][cid][:5],
                                "production_names":baseline["channels"][cid][:5],
                                "display_name_match":cid in name_matches} for cid in sorted(exact)],
                            "exact_channel_id_name_matches":len(name_matches),
                            "exact_channel_id_name_mismatches":len(exact)-len(name_matches),
                            "exact_channel_id_name_mismatch_examples":name_mismatches,
                            "epgshare_channels_unmatched_by_exact_id":len(source_unmatched),
                            "epgshare_unmatched_channel_details":[{"id":cid,"display_names":parsed["channels"][cid][:5]} for cid in source_unmatched],
                            "production_channels_unmatched_by_exact_id":len(production_unmatched),
                            "production_unmatched_channel_details":[{"id":cid,"display_names":baseline["channels"][cid][:5]} for cid in production_unmatched],
                            "programme_keys_overlap_on_exact_id_and_name":len(source_keys & baseline_keys),
                            "epgshare_unique_programme_keys_on_exact_id_and_name":len(new_keys),
                            "production_unique_programme_keys_on_exact_id_and_name":len(baseline_keys - source_keys),
                            "epgshare_matched_channels_programme_starts_by_day":source_matched_coverage["programme_starts_by_day"],
                            "epgshare_matched_channels_with_programmes_by_day":source_matched_coverage["channels_with_programmes_by_day"],
                            "epgshare_new_programme_keys_by_day":new_matched_coverage["programme_starts_by_day"],
                            "epgshare_new_channels_with_programmes_by_day":new_matched_coverage["channels_with_programmes_by_day"],
                            "timeshift_named_channels_in_production":baseline["timeshift_named_channels"][:100],
                            "timeshift_programme_title_examples_in_production":baseline["timeshift_programme_title_examples"][:100]})
            except urllib.error.HTTPError as e:
                row["production_baseline"]="missing" if e.code==404 else f"http_{e.code}"
            except Exception as e: row["production_baseline_error"]=f"{type(e).__name__}: {e}"[:300]
    except Exception as e:
        row.update({"result":"failed","error":f"{type(e).__name__}: {e}"[:400]})
    row["elapsed_seconds"]=round(time.monotonic()-t,2)
    print(f'{tag}: {row["result"]}; channels={row.get("channel_count","-")}; programmes={row.get("programme_count","-")}',flush=True)
    return row

def main():
    tags=discover()
    available=set(tags)
    priority_missing=sorted(set(PRIORITY)-available)
    initial=[x for x in PRIORITY if x in available]
    print(f"Discovered {len(tags)} XMLTV feeds. Priority phase: {initial}",flush=True)
    results=[]
    with ThreadPoolExecutor(max_workers=3) as pool:
        fs={pool.submit(audit_one,t):t for t in initial}
        for f in as_completed(fs): results.append(f.result())
    valid_priority=sum(r["result"]=="valid" for r in results)
    # Expand to every country-coded feed only if all priority downloads passed.
    expanded=False
    if not priority_missing and valid_priority==len(initial):
        rest=[t for t in tags if t not in initial and country_for(t)]
        print(f"Priority phase passed ({valid_priority}/{len(initial)}); expanding to {len(rest)} additional country feeds.",flush=True)
        expanded=True
        with ThreadPoolExecutor(max_workers=3) as pool:
            fs={pool.submit(audit_one,t):t for t in rest}
            for f in as_completed(fs): results.append(f.result())
    else:
        print(f"Priority phase did not fully pass ({valid_priority}/{len(initial)} valid; missing={priority_missing}); expansion withheld.",flush=True)
    results.sort(key=lambda r:r["feed_tag"])
    worldwide_timeshift_scan = {"status":"pending"}
    try:
        guide_data, guide_modified, _ = get(f"{RELEASE}/guide.xml.gz", 180, 500*1024*1024)
        worldwide_timeshift_scan = {"status":"scanned", "last_modified":guide_modified,
                                    "compressed_bytes":len(guide_data),
                                    **inspect_worldwide_timeshift(guide_data)}
    except Exception as e:
        worldwide_timeshift_scan = {"status":"failed", "error":f"{type(e).__name__}: {e}"[:400]}
    primary_timeshift_scan = scan_primary_timeshift_sources()
    report={"generated_utc":NOW.isoformat(),"directory":BASE,"discovered_xml_gz_files":len(tags),
            "priority_tags":list(PRIORITY),"priority_missing":priority_missing,
            "priority_valid":valid_priority,"expanded_to_all_country_coded_feeds":expanded,
            "audited_feeds":len(results),"valid_feeds":sum(r["result"]=="valid" for r in results),
            "failed_feeds":sum(r["result"]!="valid" for r in results),
            "country_feed_classification":"Only tags matching a known ISO alpha-2 country code plus numeric suffix are treated as country candidates; service/combined feeds are excluded from country expansion.",
            "results":results,
            "production_worldwide_timeshift_scan":worldwide_timeshift_scan,
            "primary_source_timeshift_scan":primary_timeshift_scan,
            "safety_notes":["Read-only audit; no production config, builder, release assets or latest URLs are modified.",
            "Country candidate is inferred from filename and must be checked against channel identities before integration.",
            "Programme start-day histograms use UTC calendar dates and count only valid starts in offsets 0-6.",
            "Exact channel ID overlap is evidence for review, not automatic permission to merge."]}
    OUT.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in report.items() if k!="results"},indent=2),flush=True)
    if valid_priority != len(initial) or priority_missing: sys.exit("Priority feed audit incomplete or failed; country expansion withheld.")

if __name__=="__main__": main()
