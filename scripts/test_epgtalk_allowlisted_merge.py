#!/usr/bin/env python3
"""Isolated EPGTalk test: explicit allowlist only; no production writes.\n\nReviewed allowlist branch is synchronised with main before PR validation.\n"""
import copy, gzip, json, re, urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE="https://raw.githubusercontent.com/acidjesuz/EPGTalk/master"
RELEASE="https://github.com/AT78/worldepg/releases/download/latest"
OUT=Path("epgtalk-allowlisted-merge-test"); OUT.mkdir(exist_ok=True)
NOW=datetime.now(timezone.utc)
FEED_FILES={"US_guide.xml.gz":"US","US_local_guide.xml.gz":"US","UK_guide.xml.gz":"GB","Latino_guide.xml.gz":"MX"}

def get(url):
    req=urllib.request.Request(url,headers={"User-Agent":"worldepg-epgtalk-allowlist-test/1.0"})
    with urllib.request.urlopen(req,timeout=180) as r:
        data=r.read(300*1024*1024+1)
    if len(data)>300*1024*1024: raise ValueError("download exceeds 300 MiB")
    return data

def xml(data):
    if data[:2]==b"\x1f\x8b": data=gzip.decompress(data)
    return ET.fromstring(data)

def norm(s): return re.sub(r"[^a-z0-9]+","",(s or "").casefold())

def stamp(s):
    m=re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?",s or "")
    if not m: return None
    try:
        d=datetime.strptime(m.group(1),"%Y%m%d%H%M%S")
        if m.group(2):
            off=(int(m.group(3))*60+int(m.group(4)))*(1 if m.group(2)=="+" else -1)
            d=d.replace(tzinfo=timezone(timedelta(minutes=off))).astimezone(timezone.utc)
        else: d=d.replace(tzinfo=timezone.utc)
        return d
    except ValueError: return None

def key(p,cid=None):
    a,b=stamp(p.get("start","")),stamp(p.get("stop",""))
    if not a or not b or b<=a: return None
    return (cid if cid is not None else p.get("channel",""),a,b,(p.findtext("title") or "").strip().casefold())

def day(dt): return (dt.date()-NOW.date()).days

def channel_days(root):
    out=defaultdict(set)
    for p in root.findall("programme"):
        k=key(p)
        if k and 0<=day(k[1])<=6: out[p.get("channel","")].add(day(k[1]))
    return out

def main():
    cfg=json.loads(Path("config/epgtalk_mapping_allowlist.json").read_text(encoding="utf-8"))
    report={"generated_utc":NOW.isoformat(),"target_days":7,"production_config_modified":False,
      "allowlist_audit_run_id":cfg["audit_run_id"],"allowlist_policy":cfg["policy"],
      "approved_mapping_count":len(cfg["approved"]),"rejected_mappings":cfg["rejected"],
      "excluded_feeds":cfg["excluded_feeds"],"countries":{}}
    bases={}; merged={}; states={}
    for country in sorted(set(FEED_FILES.values())):
        base=xml(get(f"{RELEASE}/{country.lower()}.xml"))
        bases[country]=base; merged[country]=copy.deepcopy(base)
        chans={c.get("id"):c for c in base.findall("channel") if c.get("id")}
        seen=set()
        for p in base.findall("programme"):
            k=key(p)
            if k and 0<=day(k[1])<=6: seen.add(k)
        baseline_invalid=sum(1 for p in base.findall("programme") if not key(p))
        states[country]={"channels":chans,"seen":seen,"baseline_days":channel_days(base),
                         "baseline_invalid":baseline_invalid,"feeds":[],"added":0}
    for feed,country in FEED_FILES.items():
        entries=[x for x in cfg["approved"] if x["feed"]==feed]
        src=xml(get(f"{BASE}/{feed}"))
        src_ch={c.get("id"):c for c in src.findall("channel") if c.get("id")}
        target_seen=set(); mapping={}
        for e in entries:
            sid,pid=e["source_channel_id"],e["production_channel_id"]
            if sid not in src_ch: raise ValueError(f"allowlist source id missing: {feed}:{sid}")
            if pid not in states[country]["channels"]: raise ValueError(f"production id missing: {country}:{pid}")
            sn={norm(x.text or "") for x in src_ch[sid].findall("display-name")}
            tn={norm(x.text or "") for x in states[country]["channels"][pid].findall("display-name")}
            wanted=norm(e["matched_display_name"])
            if not wanted or wanted not in sn or wanted not in tn: raise ValueError(f"name identity check failed: {feed}:{sid}->{pid}")
            if sid in mapping or pid in target_seen: raise ValueError(f"non one-to-one allowlist: {feed}:{sid}->{pid}")
            mapping[sid]=pid; target_seen.add(pid)
        row={"feed":feed,"source_channels":len(src_ch),"source_programmes":len(src.findall("programme")),
             "approved_mappings":len(mapping),"added_by_day":{str(i):0 for i in range(7)},
             "duplicates_by_day":{str(i):0 for i in range(7)},"unmapped_programmes":0,"invalid_or_outside_window":0}
        state=states[country]
        for p in src.findall("programme"):
            pid=mapping.get(p.get("channel",""))
            if not pid: row["unmapped_programmes"]+=1; continue
            k=key(p,pid)
            if not k: row["invalid_or_outside_window"]+=1; continue
            d=day(k[1])
            if not 0<=d<=6: row["invalid_or_outside_window"]+=1; continue
            if k in state["seen"]: row["duplicates_by_day"][str(d)]+=1; continue
            q=copy.deepcopy(p); q.set("channel",pid); merged[country].append(q); state["seen"].add(k)
            row["added_by_day"][str(d)]+=1; state["added"]+=1
        row["unique_added_total"]=sum(row["added_by_day"].values()); state["feeds"].append(row)
    for country,root in merged.items():
        out=OUT/f"{country.lower()}.xml"
        ET.ElementTree(root).write(out,encoding="utf-8",xml_declaration=True)
        checked=ET.parse(out).getroot(); ids={c.get("id") for c in checked.findall("channel")}
        starts={str(i):0 for i in range(7)}; days=defaultdict(set); keys=[]; invalid=missing=0
        for p in checked.findall("programme"):
            k=key(p)
            if not k: invalid+=1; continue
            d=day(k[1])
            if 0<=d<=6:
                starts[str(d)]+=1; keys.append(k); days[p.get("channel","")].add(d)
                if p.get("channel") not in ids: missing+=1
        base_days=states[country]["baseline_days"]
        duplicate_keys=len(keys)-len(set(keys))
        per_channel=[]
        for cid in sorted(ids):
            covered=sorted(days.get(cid,set()))
            n=len(covered)
            per_channel.append({"channel_id":cid,"covered_day_offsets":covered,"days_covered":n,
              "coverage":"7/7" if n==7 else ("4-6/7" if n>=4 else ("1-3/7" if n>=1 else "0/7")),
              "baseline_days_covered":len(base_days.get(cid,set()))})
        report["countries"][country]={"production_channels":len(ids),"candidate_programmes":len(checked.findall("programme")),
          "candidate_bytes":out.stat().st_size,"candidate_added_total":states[country]["added"],
          "feeds":states[country]["feeds"],"xml_reparse_valid":True,"baseline_invalid_programmes":states[country]["baseline_invalid"],
          "invalid_programmes":invalid,"new_invalid_programmes":invalid-states[country]["baseline_invalid"],
          "missing_channel_references":missing,"duplicate_window_keys":duplicate_keys,"per_channel_coverage":per_channel,
          "programme_starts_by_day":starts,
          "channels_with_programmes_by_day":{str(i):sum(i in ds for ds in days.values()) for i in range(7)},
          "baseline_channels_with_all_seven_days":sum(len(ds)==7 for ds in base_days.values()),
          "candidate_channels_with_all_seven_days":sum(len(ds)==7 for ds in days.values()),
          "new_all_seven_day_channels":sum(len(ds)==7 and len(base_days.get(cid,set()))<7 for cid,ds in days.items()),
          "channels_with_any_window_programmes":len(days)}
        if invalid != states[country]["baseline_invalid"] or missing or duplicate_keys:
            raise ValueError(f"{country} candidate validation failed: baseline_invalid={states[country]['baseline_invalid']} candidate_invalid={invalid} missing_refs={missing} duplicate_keys={duplicate_keys}")
    # Sports remains a sidecar. Build an M3U metadata fixture and test exact tvg-id joins.
    sports=xml(get(f"{BASE}/Sports_guide.xml.gz"))
    sport_ch={c.get("id"):c for c in sports.findall("channel") if c.get("id")}
    if len(sport_ch)!=len(sports.findall("channel")): raise ValueError("sports channel IDs missing or duplicated")
    m3u=["#EXTM3U"]
    for cid,ch in sorted(sport_ch.items()):
        name=next(((x.text or "").strip() for x in ch.findall("display-name") if (x.text or "").strip()),cid).replace('"',"'")
        m3u += [f'#EXTINF:-1 tvg-id="{cid}" tvg-name="{name}",{name}',"https://example.invalid/no-stream"]
    (OUT/"sports-lineup-fixture.m3u").write_text("\n".join(m3u)+"\n",encoding="utf-8")
    ids=re.findall(r'tvg-id="([^"]+)"',(OUT/"sports-lineup-fixture.m3u").read_text(encoding="utf-8"))
    starts={str(i):0 for i in range(7)}; cdays=defaultdict(set); invalid=missing=0
    for p in sports.findall("programme"):
        k=key(p)
        if not k: invalid+=1; continue
        if p.get("channel") not in sport_ch: missing+=1
        d=day(k[1])
        if 0<=d<=6: starts[str(d)]+=1; cdays[p.get("channel","")].add(d)
    ET.ElementTree(sports).write(OUT/"sports-sidecar.xml",encoding="utf-8",xml_declaration=True)
    reparsed=ET.parse(OUT/"sports-sidecar.xml").getroot()
    matched=set(ids)&set(sport_ch)
    sports_per_channel=[]
    for cid in sorted(sport_ch):
        covered=sorted(cdays.get(cid,set()))
        sports_per_channel.append({"channel_id":cid,"covered_day_offsets":covered,"days_covered":len(covered),
          "coverage":"7/7" if len(covered)==7 else ("4-6/7" if len(covered)>=4 else ("1-3/7" if covered else "0/7"))})
    report["sports_sidecar"]={"channels":len(sport_ch),"programmes":len(sports.findall("programme")),
      "programme_starts_by_day":starts,"channels_with_all_seven_days":sum(len(x)==7 for x in cdays.values()),
      "per_channel_coverage":sports_per_channel,
      "invalid_programmes":invalid,"missing_channel_references":missing,"xml_reparse_valid":reparsed.tag=="tv",
      "m3u_fixture_entries":len(ids),"m3u_fixture_exact_tvg_id_matches":len(matched),
      "m3u_fixture_unmatched_ids":len(set(ids)-matched),"m3u_fixture_duplicate_ids":len(ids)-len(set(ids)),
      "note":"Synthetic M3U metadata fixture proves exact tvg-id join mechanics only. Real IPTV lineup compatibility requires matching tvg-id values in the user's playlist; no streams are fetched."}
    if invalid or missing or len(matched)!=len(sport_ch) or len(ids)!=len(set(ids)):
        raise ValueError("sports sidecar validation failed")
    (OUT/"report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    print(json.dumps({"country_results":report["countries"],"sports_sidecar":report["sports_sidecar"]},indent=2),flush=True)

if __name__=="__main__": main()
