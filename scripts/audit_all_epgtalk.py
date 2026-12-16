#!/usr/bin/env python3
"""Audit every distinct EPGTalk guide file against production country feeds.

Read-only: downloads public XMLTV files and latest production assets, writes a JSON
report plus per-feed channel detail. Never modifies or publishes production guides.
"""
from __future__ import annotations
import gzip, json, re, urllib.request, xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE = "https://raw.githubusercontent.com/acidjesuz/EPGTalk/master"
RELEASE = "https://github.com/AT78/worldepg/releases/download/latest"
OUT = Path("epgtalk-complete-audit")
OUT.mkdir(exist_ok=True)
NOW = datetime.now(timezone.utc)
FEEDS = [
 ("FreeTV_guide.xml.gz", None, "combined_free_tv"),
 ("Latino_guide.xml.gz", "MX", "country"),
 ("Latino_lite.xml.gz", "MX", "lite"),
 ("Sports_guide.xml.gz", None, "sports_special"),
 ("UK_guide.xml.gz", "GB", "country"),
 ("UK_lite.xml.gz", "GB", "lite"),
 ("US_guide.xml.gz", "US", "country"),
 ("US_lite.xml.gz", "US", "lite"),
 ("US_local_guide.xml.gz", "US", "local_markets"),
]
USER_AGENT = "worldepg-epgtalk-audit/1.0"

def fetch(url):
    req=urllib.request.Request(url,headers={"User-Agent":USER_AGENT})
    with urllib.request.urlopen(req,timeout=180) as r:
        data=r.read(300*1024*1024+1)
    if len(data)>300*1024*1024: raise ValueError("download exceeds 300 MiB")
    return data

def root_from(data):
    if data[:2]==b"\x1f\x8b": data=gzip.decompress(data)
    return ET.fromstring(data)

def norm(s): return re.sub(r"[^a-z0-9]+","",(s or "").casefold())

def stamp(s):
    m=re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?",s or "")
    if not m: return None
    try:
        dt=datetime.strptime(m.group(1),"%Y%m%d%H%M%S")
        if m.group(2):
            minutes=(int(m.group(3))*60+int(m.group(4)))*(1 if m.group(2)=="+" else -1)
            dt=dt.replace(tzinfo=timezone(timedelta(minutes=minutes))).astimezone(timezone.utc)
        else: dt=dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError: return None

def programme_key(p,cid):
    st=stamp(p.get("start","")); sp=stamp(p.get("stop",""))
    if not st or not sp or sp<=st: return None
    return (cid,st,sp,(p.findtext("title") or "").strip().casefold())

def channel_names(ch):
    return sorted({(n.text or "").strip() for n in ch.findall("display-name") if (n.text or "").strip()})

def main():
    report={"generated_utc":NOW.isoformat(),"target_days":7,"feeds":[],"summary":{"feeds_total":len(FEEDS),"feeds_passed":0,"feeds_failed":0}}
    production={}
    for code in ("US","GB","MX"):
        rt=root_from(fetch(f"{RELEASE}/{code.lower()}.xml"))
        channels={c.get("id"):c for c in rt.findall("channel") if c.get("id")}
        keys=set()
        for p in rt.findall("programme"):
            k=programme_key(p,p.get("channel",""))
            if k: keys.add(k)
        production[code]={"channels":channels,"keys":keys,"programme_count":len(rt.findall("programme"))}
    for filename,country,kind in FEEDS:
        row={"filename":filename,"intended_country":country,"feed_kind":kind}
        try:
            raw=fetch(f"{BASE}/{filename}")
            rt=root_from(raw)
            chs={c.get("id"):c for c in rt.findall("channel") if c.get("id")}
            progs=rt.findall("programme")
            daily={str(i):0 for i in range(7)}
            invalid=0; outside=0
            source_keys=set()
            for p in progs:
                k=programme_key(p,p.get("channel",""))
                if not k: invalid+=1; continue
                d=(k[1].date()-NOW.date()).days
                if d<0 or d>6: outside+=1
                else:
                    daily[str(d)]+=1
                    source_keys.add(k)
            row.update({"download":"ok","http_bytes":len(raw),"channels":len(chs),"programme_records":len(progs),"invalid_timestamps_or_intervals":invalid,"outside_day0_day6":outside,"programme_starts_by_day":daily,"channel_details":[]})
            baseline=production.get(country) if country else None
            if baseline:
                pchannels=baseline["channels"]
                exact_ids=set(chs)&set(pchannels)
                name_index=defaultdict(set)
                for pid,pch in pchannels.items():
                    for n in channel_names(pch):
                        nn=norm(n)
                        if len(nn)>=4 and not nn.isdigit(): name_index[nn].add(pid)
                tentative={}
                for sid,sch in chs.items():
                    matches=set()
                    for n in channel_names(sch):
                        nn=norm(n)
                        if len(nn)>=4 and not nn.isdigit(): matches.update(name_index.get(nn,set()))
                    if len(matches)==1: tentative[sid]=next(iter(matches))
                reverse=Counter(tentative.values())
                mapping={sid:pid for sid,pid in tentative.items() if reverse[pid]==1}
                base_keys=baseline["keys"]
                added={str(i):0 for i in range(7)}
                duplicates={str(i):0 for i in range(7)}
                mapped_channels={str(i):set() for i in range(7)}
                added_keys=set()
                for p in progs:
                    sid=p.get("channel",""); pid=mapping.get(sid)
                    if not pid: continue
                    k=programme_key(p,pid)
                    if not k: continue
                    d=(k[1].date()-NOW.date()).days
                    if d<0 or d>6: continue
                    if k in base_keys or k in added_keys: duplicates[str(d)]+=1
                    else:
                        added[str(d)]+=1; added_keys.add(k); mapped_channels[str(d)].add(pid)
                row.update({"production_channels":len(pchannels),"production_programmes":baseline["programme_count"],"exact_channel_id_matches":len(exact_ids),"exact_id_and_display_name_matches":sum(1 for cid in exact_ids if set(map(norm,channel_names(chs[cid]))) & set(map(norm,channel_names(pchannels[cid])))),"unique_one_to_one_display_name_mappings":len(mapping),"ambiguous_or_nonunique_candidates":len(tentative)-len(mapping),"candidate_new_programmes_by_day":added,"duplicates_on_mapped_channels_by_day":duplicates,"mapped_production_channels_by_day":{d:len(v) for d,v in mapped_channels.items()},"candidate_new_programmes_total":sum(added.values())})
                for sid,ch in chs.items():
                    row["channel_details"].append({"source_channel_id":sid,"display_names":channel_names(ch),"exact_id_match":sid in exact_ids,"mapped_production_id":mapping.get(sid)})
                row["unmatched_source_channels"]=[x for x in row["channel_details"] if not x["mapped_production_id"]]
            else:
                row["mapping_status"]="not_compared_no_single_country_baseline"
                row["channel_details"]=[{"source_channel_id":sid,"display_names":channel_names(ch)} for sid,ch in chs.items()]
            row["quality_checks"]={"xml_parsed":True,"gzip_or_xml_download_valid":True,"zero_invalid_timestamps":invalid==0,"has_day0_to_day6_starts":all(daily[str(i)]>0 for i in range(7))}
            report["summary"]["feeds_passed"]+=1
        except Exception as e:
            row.update({"download":"failed","error":f"{type(e).__name__}: {e}"[:500]})
            report["summary"]["feeds_failed"]+=1
        report["feeds"].append(row)
        print(f"{filename}: {row.get('download')} channels={row.get('channels')} programmes={row.get('programme_records')} days={row.get('programme_starts_by_day')} candidate_adds={row.get('candidate_new_programmes_by_day')}",flush=True)
        # Per-feed details kept in a separate file to keep the summary easy to consume.
        if "channel_details" in row:
            (OUT/(filename.replace(".xml.gz","")+"_channels.json")).write_text(json.dumps(row.pop("channel_details"),indent=2),encoding="utf-8")
    (OUT/"report.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(report["summary"],indent=2))

if __name__=="__main__": main()
