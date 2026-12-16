#!/usr/bin/env python3
"""Isolated all-nine EPGTalk candidate test. Never changes production config or releases."""
from __future__ import annotations
import copy, gzip, json, re, urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE = "https://raw.githubusercontent.com/acidjesuz/EPGTalk/master"
RELEASE = "https://github.com/AT78/worldepg/releases/download/latest"
OUT = Path("all-epgtalk-merge-test")
OUT.mkdir(exist_ok=True)
NOW = datetime.now(timezone.utc)
COUNTRY_FEEDS = {
 "US": ["US_guide.xml.gz", "US_lite.xml.gz", "US_local_guide.xml.gz"],
 "GB": ["UK_guide.xml.gz", "UK_lite.xml.gz"],
 "MX": ["Latino_guide.xml.gz", "Latino_lite.xml.gz"],
}
SPECIAL_FEEDS = ["FreeTV_guide.xml.gz", "Sports_guide.xml.gz"]
UA = "worldepg-all-epgtalk-merge-test/1.0"

def fetch(url):
 req=urllib.request.Request(url,headers={"User-Agent":UA})
 with urllib.request.urlopen(req,timeout=180) as r:
  data=r.read(300*1024*1024+1)
 if len(data)>300*1024*1024: raise ValueError("download exceeds 300 MiB")
 return data

def root(data):
 if data[:2]==b"\x1f\x8b": data=gzip.decompress(data)
 return ET.fromstring(data)

def norm(s): return re.sub(r"[^a-z0-9]+","",(s or "").casefold())

def stamp(s):
 m=re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?",s or "")
 if not m: return None
 try:
  dt=datetime.strptime(m.group(1),"%Y%m%d%H%M%S")
  if m.group(2):
   mins=(int(m.group(3))*60+int(m.group(4)))*(1 if m.group(2)=="+" else -1)
   dt=dt.replace(tzinfo=timezone(timedelta(minutes=mins))).astimezone(timezone.utc)
  else: dt=dt.replace(tzinfo=timezone.utc)
  return dt
 except ValueError: return None

def pkey(p,cid=None):
 a=stamp(p.get("start","")); b=stamp(p.get("stop",""))
 if not a or not b or b<=a: return None
 return (cid if cid is not None else p.get("channel",""),a,b,(p.findtext("title") or "").strip().casefold())

def day(dt): return (dt.date()-NOW.date()).days

def main():
 report={"generated_utc":NOW.isoformat(),"target_days":7,"production_config_modified":False,
  "mapping_policy":"unique one-to-one normalized full display-name candidate only; source channel metadata is never imported",
  "country_results":{},"special_feed_results":[]}
 for country,files in COUNTRY_FEEDS.items():
  base=root(fetch(f"{RELEASE}/{country.lower()}.xml"))
  channels={c.get("id"):c for c in base.findall("channel") if c.get("id")}
  name_index={}
  for cid,ch in channels.items():
   names=[(n.text or "").strip() for n in ch.findall("display-name")]
   primary=norm(names[0]) if names else ""
   if len(primary)>=4 and not primary.isdigit(): name_index.setdefault(primary,[]).append(cid)
  seen=set(); baseline_channel_days=defaultdict(set)
  for p in base.findall("programme"):
   k=pkey(p)
   if k:
    seen.add(k)
    d=day(k[1])
    if 0<=d<=6: baseline_channel_days[p.get("channel","")].add(d)
  merged=copy.deepcopy(base)
  country_row={"production_channels":len(channels),"production_programmes":len(base.findall("programme")),"feeds":[]}
  for filename in files:
   src=root(fetch(f"{BASE}/{filename}"))
   schs={c.get("id"):c for c in src.findall("channel") if c.get("id")}
   tentative={}
   for sid,ch in schs.items():
    hits=set()
    for dn in ch.findall("display-name"):
     n=norm(dn.text or "")
     if len(n)>=4 and not n.isdigit(): hits.update(name_index.get(n,[]))
    if len(hits)==1: tentative[sid]=next(iter(hits))
   reverse=Counter(tentative.values())
   mapping={sid:pid for sid,pid in tentative.items() if reverse[pid]==1}
   mapping_details=[]
   for sid,pid in sorted(mapping.items()):
    source_names=sorted({(n.text or "").strip() for n in schs[sid].findall("display-name") if (n.text or "").strip()})
    target_names=sorted({(n.text or "").strip() for n in channels[pid].findall("display-name") if (n.text or "").strip()})
    mapping_details.append({"source_channel_id":sid,"source_display_names":source_names,"production_channel_id":pid,"production_display_names":target_names})
   row={"feed":filename,"channels":len(schs),"programmes":len(src.findall("programme")),
        "one_to_one_name_candidates":len(mapping),"ambiguous_candidates":len(tentative)-len(mapping),
        "mapping_details":mapping_details,
        "added_by_day":{str(i):0 for i in range(7)},"duplicates_by_day":{str(i):0 for i in range(7)},
        "invalid_or_outside_window":0,"unmapped_programmes":0}
   for p in src.findall("programme"):
    pid=mapping.get(p.get("channel",""))
    if not pid: row["unmapped_programmes"]+=1; continue
    k=pkey(p,pid)
    if not k: row["invalid_or_outside_window"]+=1; continue
    d=day(k[1])
    if d<0 or d>6: row["invalid_or_outside_window"]+=1; continue
    if k in seen: row["duplicates_by_day"][str(d)]+=1; continue
    clone=copy.deepcopy(p); clone.set("channel",pid); merged.append(clone); seen.add(k)
    row["added_by_day"][str(d)]+=1
   row["unique_added_total"]=sum(row["added_by_day"].values())
   country_row["feeds"].append(row)
  out=OUT/f"{country.lower()}.xml"
  ET.ElementTree(merged).write(out,encoding="utf-8",xml_declaration=True)
  checked=ET.parse(out).getroot()
  valid_ids={c.get("id") for c in checked.findall("channel")}
  keys=[]; missing=0; invalid=0; starts={str(i):0 for i in range(7)}; channel_days=defaultdict(set)
  for p in checked.findall("programme"):
   k=pkey(p)
   if not k: invalid+=1; continue
   d=day(k[1])
   if 0<=d<=6:
    if p.get("channel") not in valid_ids: missing+=1
    keys.append(k); starts[str(d)]+=1; channel_days[p.get("channel","")].add(d)
  country_row.update({"candidate_added_total":sum(f["unique_added_total"] for f in country_row["feeds"]),
    "candidate_programmes":len(checked.findall("programme")),"candidate_bytes":out.stat().st_size,
    "xml_reparse_valid":True,"invalid_programmes_total":invalid,"missing_channel_references":missing,
    "duplicate_window_keys":len(keys)-len(set(keys)),"programme_starts_by_day":starts,
    "channels_with_programmes_by_day":{str(i):sum(1 for ds in channel_days.values() if i in ds) for i in range(7)},
    "channels_with_all_seven_days":sum(1 for ds in channel_days.values() if len(ds)==7),
    "baseline_channels_with_all_seven_days":sum(1 for ds in baseline_channel_days.values() if len(ds)==7),
    "new_all_seven_day_channels":sum(1 for cid,ds in channel_days.items() if len(ds)==7 and len(baseline_channel_days.get(cid,set()))<7),
    "channels_with_any_window_programmes":len(channel_days)})
  report["country_results"][country]=country_row
  print(country, "candidate additions",country_row["candidate_added_total"],"starts",starts,flush=True)
 # The remaining two feeds are parsed and quality checked, but are not assigned to a country.
 # Sports is a team/event channel feed; FreeTV has no reliable country partition.
 for filename in SPECIAL_FEEDS:
  src=root(fetch(f"{BASE}/{filename}"))
  chs={c.get("id") for c in src.findall("channel") if c.get("id")}
  starts={str(i):0 for i in range(7)}; invalid=0; missing=0; special_channel_days=defaultdict(set)
  for p in src.findall("programme"):
   k=pkey(p)
   if not k: invalid+=1; continue
   d=day(k[1])
   if 0<=d<=6: starts[str(d)]+=1; special_channel_days[p.get("channel","")].add(d)
   if p.get("channel") not in chs: missing+=1
  row={"feed":filename,"channels":len(chs),"programmes":len(src.findall("programme")),
       "invalid_programmes":invalid,"missing_channel_references":missing,"starts_by_day":starts,
       "channels_with_programmes_by_day":{str(i):sum(1 for ds in special_channel_days.values() if i in ds) for i in range(7)},
       "channels_with_all_seven_days":sum(1 for ds in special_channel_days.values() if len(ds)==7),
       "merged_into_country_guides":False,
       "reason":"no safe country partition" if filename.startswith("FreeTV") else "team/event channel IDs require a separate sports lineup"}
  if filename.startswith("Sports"):
   out=OUT/"sports-sidecar-candidate.xml"
   ET.ElementTree(src).write(out,encoding="utf-8",xml_declaration=True)
   row["standalone_xml_reparse_valid"]=ET.parse(out).getroot().tag=="tv"
   row["standalone_candidate_bytes"]=out.stat().st_size
  report["special_feed_results"].append(row)
  print(filename,"starts",starts,"not merged into country guides",flush=True)
 (OUT/"report.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
 print("REPORT",json.dumps({"country_additions":{c:v["candidate_added_total"] for c,v in report["country_results"].items()},
   "special_feeds":report["special_feed_results"]},indent=2))

if __name__=="__main__": main()
