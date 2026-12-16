#!/usr/bin/env python3
"""Isolated candidate XMLTV merge test. Never publishes or changes production."""
from __future__ import annotations
import copy, gzip, io, json, re, urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path

RELEASE = "https://github.com/AT78/worldepg/releases/download/latest"
NOW = datetime.now(timezone.utc)
OUT = Path("extended-provider-merge-test")
OUT.mkdir(exist_ok=True)
SOURCES = [
    {"provider":"EPGTalk","feed":"US_guide","country":"US","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/US_guide.xml.gz"},
    {"provider":"EPGTalk","feed":"UK_guide","country":"GB","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/UK_guide.xml.gz"},
    {"provider":"EPGTalk","feed":"Latino_guide","country":"MX","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/Latino_guide.xml.gz"},
    {"provider":"Freeview-EPG","feed":"epg","country":"GB","url":"https://raw.githubusercontent.com/dp247/Freeview-EPG/master/epg.xml"},
]

def get(url):
    req=urllib.request.Request(url,headers={"User-Agent":"worldepg-isolated-merge-test/1.0"})
    with urllib.request.urlopen(req,timeout=180) as r:
        data=r.read(250*1024*1024+1)
        if len(data)>250*1024*1024: raise RuntimeError("download exceeds 250 MiB")
        return data

def xml_root(data):
    if data[:2]==b"\x1f\x8b": data=gzip.decompress(data)
    return ET.fromstring(data)

def norm(s): return re.sub(r"[^a-z0-9]+","",(s or "").casefold())

def ts(s):
    m=re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?",s or "")
    if not m: return None
    try:
        d=datetime.strptime(m.group(1),"%Y%m%d%H%M%S")
        if m.group(2):
            off=(int(m.group(3))*60+int(m.group(4)))*(1 if m.group(2)=="+" else -1)
            return d.replace(tzinfo=timezone(timedelta(minutes=off))).astimezone(timezone.utc)
        return d.replace(tzinfo=timezone.utc)
    except ValueError: return None

def key_for(p,cid=None):
    st=ts(p.get("start","")); sp=ts(p.get("stop",""))
    if not st or not sp or sp<=st: return None
    channel=cid if cid is not None else p.get("channel","")
    title=(p.findtext("title") or "").strip().casefold()
    return (channel,st,sp,title)

def day_index(dt): return (dt.date()-NOW.date()).days

def main():
    report={"generated_utc":NOW.isoformat(),"target_days":7,"mapping_policy":"exact normalized full source display-name to production primary display-name; unique one-to-one only; no fuzzy/substring matching","countries":{}}
    by_country={}
    for s in SOURCES: by_country.setdefault(s["country"],[]).append(s)
    for country,sources in by_country.items():
        base_data=get(f"{RELEASE}/{country.lower()}.xml")
        base_root=xml_root(base_data)
        base_channels={c.get("id"):c for c in base_root.findall("channel") if c.get("id")}
        primary_index={}
        for cid,ch in base_channels.items():
            names=[(n.text or "").strip() for n in ch.findall("display-name")]
            primary=norm(names[0]) if names else ""
            if len(primary)>=4 and not primary.isdigit():
                primary_index.setdefault(primary,[]).append(cid)
        base_keys=set()
        for p in base_root.findall("programme"):
            k=key_for(p)
            if k: base_keys.add(k)
        merged_root=copy.deepcopy(base_root)
        seen=set(base_keys)
        country_row={"production_channels":len(base_channels),"production_programmes":len(base_root.findall("programme")),"sources":[]}
        country_new=0
        for s in sources:
            source_root=xml_root(get(s["url"]))
            source_channels={c.get("id"):c for c in source_root.findall("channel") if c.get("id")}
            candidates={}
            for sid,ch in source_channels.items():
                matches=set()
                for dn in ch.findall("display-name"):
                    n=norm(dn.text or "")
                    if len(n)>=4 and not n.isdigit():
                        matches.update(primary_index.get(n,[]))
                if len(matches)==1: candidates[sid]=next(iter(matches))
            reverse=Counter(candidates.values())
            mapping={sid:pid for sid,pid in candidates.items() if reverse[pid]==1}
            source_row={"provider":s["provider"],"feed":s["feed"],"source_channels":len(source_channels),"one_to_one_name_mappings":len(mapping),"programme_records":len(source_root.findall("programme")),"added_by_day":{str(i):0 for i in range(7)},"new_channels_by_day":{str(i):set() for i in range(7)},"duplicates_by_day":{str(i):0 for i in range(7)},"invalid_or_outside_window":0,"unmapped_channel_programmes":0}
            before=len(seen)
            for p in source_root.findall("programme"):
                sid=p.get("channel","")
                pid=mapping.get(sid)
                if not pid:
                    source_row["unmapped_channel_programmes"]+=1
                    continue
                k=key_for(p,pid)
                if not k:
                    source_row["invalid_or_outside_window"]+=1
                    continue
                day=day_index(k[1])
                if day<0 or day>6:
                    source_row["invalid_or_outside_window"]+=1
                    continue
                if k in seen:
                    source_row["duplicates_by_day"][str(day)]+=1
                    continue
                clone=copy.deepcopy(p)
                clone.set("channel",pid)
                merged_root.append(clone)
                seen.add(k)
                source_row["added_by_day"][str(day)]+=1
                source_row["new_channels_by_day"][str(day)].add(pid)
            source_row["new_channels_by_day"]={k:len(v) for k,v in source_row["new_channels_by_day"].items()}
            source_row["unique_added_total"]=len(seen)-before
            country_new+=source_row["unique_added_total"]
            country_row["sources"].append(source_row)
        # Validate generated XML and target-window programme refs/duplicates.
        out=OUT/f"{country.lower()}.xml"
        ET.ElementTree(merged_root).write(out,encoding="utf-8",xml_declaration=True)
        checked=ET.parse(out).getroot()
        channel_ids={c.get("id") for c in checked.findall("channel")}
        window_keys=[]
        missing_refs=0; invalid=0
        for p in checked.findall("programme"):
            k=key_for(p)
            if not k:
                invalid+=1; continue
            d=day_index(k[1])
            if 0<=d<=6:
                if p.get("channel") not in channel_ids: missing_refs+=1
                window_keys.append(k)
        dupes=len(window_keys)-len(set(window_keys))
        country_row.update({"candidate_added_total":country_new,"candidate_programmes":len(checked.findall("programme")),"candidate_file_bytes":out.stat().st_size,"xml_reparse_valid":True,"invalid_programmes_total":invalid,"missing_channel_references":missing_refs,"duplicate_window_keys":dupes,"seven_day_starts_by_day":{str(i):0 for i in range(7)}})
        for k in window_keys: country_row["seven_day_starts_by_day"][str(day_index(k[1]))]+=1
        report["countries"][country]=country_row
        print(f"{country}: +{country_new} programmes; XML valid; missing refs={missing_refs}; duplicate window keys={dupes}",flush=True)
    (OUT/"report.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"countries":{c:{"added":v["candidate_added_total"],"duplicates":v["duplicate_window_keys"],"missing_refs":v["missing_channel_references"],"valid":v["xml_reparse_valid"]} for c,v in report["countries"].items()}},indent=2))

if __name__=="__main__": main()
