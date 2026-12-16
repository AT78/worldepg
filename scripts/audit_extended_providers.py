#!/usr/bin/env python3
"""Read-only audit of longer-range XMLTV candidate providers."""
# Audit-only workflow; production feeds are never modified here.
from __future__ import annotations
import gzip, io, json, re, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from pathlib import Path

RELEASE = "https://github.com/AT78/worldepg/releases/download/latest"
NOW = datetime.now(timezone.utc)
OUT = Path("extended-provider-audit.json")
SOURCES = [
    {"provider":"EPGTalk","feed":"US_guide","country":"US","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/US_guide.xml.gz"},
    {"provider":"EPGTalk","feed":"UK_guide","country":"GB","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/UK_guide.xml.gz"},
    {"provider":"EPGTalk","feed":"Latino_guide","country":"MX","url":"https://raw.githubusercontent.com/acidjesuz/EPGTalk/master/Latino_guide.xml.gz"},
    {"provider":"Freeview-EPG","feed":"epg","country":"GB","url":"https://raw.githubusercontent.com/dp247/Freeview-EPG/master/epg.xml"},
]

def get(url, limit=250*1024*1024):
    req=urllib.request.Request(url,headers={"User-Agent":"worldepg-extended-provider-audit/1.0"})
    with urllib.request.urlopen(req,timeout=180) as r:
        data=r.read(limit+1)
        if len(data)>limit: raise RuntimeError(f"download exceeds {limit} bytes")
        return data, r.status, r.headers.get("Last-Modified"), r.geturl()

def parse_ts(value):
    m=re.match(r"^(\d{14})(?:\s*([+-])(\d{2})(\d{2}))?",value or "")
    if not m: return None
    try:
        d=datetime.strptime(m.group(1),"%Y%m%d%H%M%S")
        if m.group(2):
            mins=(int(m.group(3))*60+int(m.group(4)))*(1 if m.group(2)=="+" else -1)
            return d.replace(tzinfo=timezone(timedelta(minutes=mins))).astimezone(timezone.utc)
        return d.replace(tzinfo=timezone.utc)
    except ValueError: return None

def norm(s):
    return re.sub(r"[^a-z0-9]+","",(s or "").casefold())

def inspect(data):
    stream=gzip.GzipFile(fileobj=io.BytesIO(data)) if data[:2]==b"\x1f\x8b" else io.BytesIO(data)
    channels={}
    keys=set()
    day_starts={str(i):0 for i in range(7)}
    day_channels={str(i):set() for i in range(7)}
    invalid=0; programmes=0; min_start=None; max_stop=None
    root=None
    with stream as src:
        for event,el in ET.iterparse(src,events=("start","end")):
            if event=="start":
                if root is None: root=el
                continue
            if el.tag=="channel":
                cid=el.get("id","")
                names=[(n.text or "").strip() for n in el.findall("display-name") if (n.text or "").strip()]
                if cid: channels[cid]=names
                el.clear()
            elif el.tag=="programme":
                programmes+=1
                st=parse_ts(el.get("start","")); sp=parse_ts(el.get("stop",""))
                if not st or not sp or sp<=st: invalid+=1
                else:
                    delta=(st.date()-NOW.date()).days
                    min_start=st if min_start is None or st<min_start else min_start
                    max_stop=sp if max_stop is None or sp>max_stop else max_stop
                    if 0<=delta<=6:
                        cid=el.get("channel","")
                        title=(el.findtext("title") or "").strip().casefold()
                        key=(cid,el.get("start",""),el.get("stop",""),title)
                        keys.add(key); day_starts[str(delta)]+=1; day_channels[str(delta)].add(cid)
                el.clear()
                if root is not None: root.clear()
    return {"channels":channels,"keys":keys,"programme_count":programmes,"invalid_times":invalid,
            "programme_starts_by_day":day_starts,
            "channels_with_programmes_by_day":{k:len(v) for k,v in day_channels.items()},
            "earliest_programme_start_utc":min_start.isoformat() if min_start else None,
            "latest_programme_stop_utc":max_stop.isoformat() if max_stop else None}

def run_one(source):
    row={k:v for k,v in source.items() if k!="url"}
    started=time.monotonic()
    try:
        data,status,modified,final=get(source["url"])
        parsed=inspect(data)
        row.update({"result":"valid","http_status":status,"last_modified":modified,"final_url":final,
                    "download_bytes":len(data),"compressed":data[:2]==b"\x1f\x8b",
                    "channel_count":len(parsed["channels"]), "programme_count":parsed["programme_count"],
                    "invalid_times":parsed["invalid_times"],
                    "programme_starts_by_day":parsed["programme_starts_by_day"],
                    "channels_with_programmes_by_day":parsed["channels_with_programmes_by_day"],
                    "earliest_programme_start_utc":parsed["earliest_programme_start_utc"],
                    "latest_programme_stop_utc":parsed["latest_programme_stop_utc"]})
        baseline_data,_,_,_=get(f"{RELEASE}/{source['country'].lower()}.xml")
        base=inspect(baseline_data)
        exact=set(parsed["channels"]) & set(base["channels"])
        name_matches=set()
        mismatches=[]
        for cid in sorted(exact):
            sn={norm(n) for n in parsed["channels"][cid] if norm(n)}
            bn={norm(n) for n in base["channels"][cid] if norm(n)}
            if sn & bn: name_matches.add(cid)
            elif len(mismatches)<100:
                mismatches.append({"id":cid,"source_names":parsed["channels"][cid][:5],"production_names":base["channels"][cid][:5]})
        source_keys={k for k in parsed["keys"] if k[0] in name_matches}
        base_keys={k for k in base["keys"] if k[0] in name_matches}
        new=source_keys-base_keys
        def daily(keys):
            starts={str(i):0 for i in range(7)}; chans={str(i):set() for i in range(7)}
            for key in keys:
                dt=parse_ts(key[1])
                if dt:
                    day=(dt.date()-NOW.date()).days
                    if 0<=day<=6:
                        starts[str(day)]+=1; chans[str(day)].add(key[0])
            return starts,{k:len(v) for k,v in chans.items()}
        matched_starts,matched_chans=daily(source_keys)
        new_starts,new_chans=daily(new)
        # Conservative name-only audit: a source display-name alias must match
        # the production channel's primary display name. Ignore short/numeric
        # names, and reject one-to-many or many-to-one mappings.
        base_primary_index={}
        for bcid,bnames in base["channels"].items():
            primary=norm(bnames[0]) if bnames else ""
            if len(primary)>=4 and not primary.isdigit():
                base_primary_index.setdefault(primary,set()).add(bcid)
        source_candidates={}
        for scid,snames in parsed["channels"].items():
            matches={}
            for source_name in snames:
                key=norm(source_name)
                if len(key)>=4 and not key.isdigit() and key in base_primary_index:
                    for bcid in base_primary_index[key]:
                        matches.setdefault(bcid,set()).add(key)
            if matches: source_candidates[scid]=matches
        # Keep only one source-to-production match and one-to-one production IDs.
        proposed=[(scid,bcid,next(iter(names))) for scid,matches in source_candidates.items()
                  if len(matches)==1 for bcid,names in matches.items()]
        production_use={}
        for scid,bcid,matched_name in proposed: production_use.setdefault(bcid,set()).add(scid)
        unique_name_map={scid:bcid for scid,bcid,_ in proposed if len(production_use[bcid])==1}
        name_map_detail={scid:{"production_id":bcid,"matched_name":matched_name}
                         for scid,bcid,matched_name in proposed if unique_name_map.get(scid)==bcid}
        mapped_source_keys={(unique_name_map[k[0]],k[1],k[2],k[3]) for k in parsed["keys"] if k[0] in unique_name_map}
        name_mapped_overlap=mapped_source_keys & base["keys"]
        name_mapped_new=mapped_source_keys-base["keys"]
        name_new_starts,name_new_chans=daily(name_mapped_new)
        exact_match_details=[{"id":cid,"source_names":parsed["channels"][cid][:5],
                              "production_names":base["channels"][cid][:5]}
                             for cid in sorted(name_matches)]
        row.update({"production_baseline":"available","production_channels":len(base["channels"]),
                    "exact_channel_id_matches":len(exact),"exact_id_and_name_matches":len(name_matches),
                    "exact_id_name_match_details":exact_match_details,
                    "unique_normalized_name_pairs":len(unique_name_map),
                    "unique_normalized_name_pair_details":[{"source_id":scid,"production_id":bcid,
                        "matched_name":name_map_detail[scid]["matched_name"],
                        "source_names":parsed["channels"][scid][:5],"production_names":base["channels"][bcid][:5]}
                        for scid,bcid in sorted(unique_name_map.items())],
                    "programme_keys_overlap_via_unique_name_mapping":len(name_mapped_overlap),
                    "programme_keys_new_via_unique_name_mapping":len(name_mapped_new),
                    "new_programme_keys_via_unique_name_mapping_by_day":name_new_starts,
                    "new_channels_via_unique_name_mapping_by_day":name_new_chans,
                    "exact_id_name_mismatches":len(exact)-len(name_matches),
                    "name_mismatch_examples":mismatches,
                    "source_unmatched_channel_count":len(set(parsed["channels"])-set(base["channels"])),
                    "source_unmatched_channels":[{"id":cid,"display_names":parsed["channels"][cid][:5]} for cid in sorted(set(parsed["channels"])-set(base["channels"]))],
                    "production_unmatched_channel_count":len(set(base["channels"])-set(parsed["channels"])),
                    "programme_keys_overlap":len(source_keys & base_keys),
                    "new_programme_keys_total":len(new),
                    "matched_channel_programme_starts_by_day":matched_starts,
                    "matched_channel_count_by_day":matched_chans,
                    "new_programme_keys_by_day":new_starts,
                    "new_channels_with_new_programmes_by_day":new_chans})
    except Exception as e:
        row.update({"result":"failed","error":f"{type(e).__name__}: {e}"[:500]})
    row["elapsed_seconds"]=round(time.monotonic()-started,2)
    print(f"{row['provider']} {row['feed']}: {row['result']} channels={row.get('channel_count','-')} programmes={row.get('programme_count','-')}",flush=True)
    return row

def main():
    results=[run_one(s) for s in SOURCES]
    report={"generated_utc":NOW.isoformat(),"target_days":7,"method":"read-only live download; XMLTV/gzip validation; exact channel ID plus normalized display-name matching; unique programme-key comparison against latest production country assets","results":results}
    OUT.write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({"generated_utc":report["generated_utc"],"valid":sum(r["result"]=="valid" for r in results),"failed":[r for r in results if r["result"]!="valid"]},indent=2))

if __name__=="__main__": main()
