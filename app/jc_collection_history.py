"""Read-only collection ad history. Fixed account, Page and event definitions."""
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import re
import unicodedata

from app.jc_ads_bridge import check_identity, audience_summary, reason

MARK = re.compile(r"(?<![A-Z0-9])(?:ALL|BST|ALBUM|COLLECTIONS?|B[OỘ] S[ƯU]U T[AẬ]P|LOOKBOOK)(?![A-Z0-9])", re.I)
SKU = re.compile(r"(?<![A-Z0-9])JC[-_ ]?[A-Z]{1,4}[-_ ]?\d{2,6}", re.I)
MESSAGE = {"MESSENGER", "MESSAGING_INSTAGRAM_DIRECT_MESSENGER", "INSTAGRAM_DIRECT",
           "MESSAGING_INSTAGRAM_DIRECT_MESSENGER_WHATSAPP", "MESSAGING_MESSENGER_WHATSAPP"}
TYPES = ("onsite_conversion.purchase","onsite_conversion.messaging_conversation_started_7d")
DIMS = {"age":"age","placement":"publisher_platform,platform_position","months":None}
ID = re.compile(r"[1-9]\d{4,23}")


def problem(exc):
    match = re.search(r"\bcode=(\d+)", str(exc))
    return "code_" + match[1] if match else reason(exc)


def insights(c, options):
    params = dict(options, action_attribution_windows=json.dumps(["1d_click"]),
                  level="ad", limit=300)
    path = "/" + c.ad_account_id + "/insights"
    cursors = set()
    for _ in range(80):
        page = c._request("GET", path, params=params)
        yield from page["data"]
        paging = page.get("paging") or {}
        if not paging.get("next"):
            return
        cursor = (paging.get("cursors") or {}).get("after")
        if not cursor or cursor in cursors:
            break
        cursors.add(cursor)
        params = dict(params, after=cursor)
    raise ValueError("Incomplete pagination")


def counts(row):
    events = {e["action_type"]:e for e in row.get("actions",[])}
    return [row.get("spend")] + [events.get(name,{}).get("1d_click") for name in TYPES]


def nodes(c, ids, fields, warnings, label, token=None):
    # IDs originate from this account's Insights or a story verified against its Page.
    keys = sorted(set(ids))
    result = {}
    for i in range(0,len(keys),25):
        group = keys[i:i+25]
        if not all(re.fullmatch(r"(?:[1-9]\d{4,23}_)?[1-9]\d{4,23}", s) for s in group):
            raise ValueError("Bad ID")
        try:
            data = c._request("GET","/",params=dict(ids=",".join(group),fields="id,"+fields),
                              access_token=token or None)
        except Exception as exc:
            warnings.append(label+":"+problem(exc))
            break
        for id_ in group:
            if data.get(id_,{}).get("id")==id_:
                result[id_] = data[id_]
    if len(result)!=len(keys):
        warnings.append(label+":missing:"+str(len(keys)-len(result)))
    return result


def label(name):
    return " ".join(str(name or "").split())[:120]


def catalog(c, out, offset):
    fields = "campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,objective,spend,actions"
    candidates = []
    dates = set()
    total = 0
    for row in insights(c,dict(fields=fields,date_preset="maximum")):
        if float(row.get("spend") or 0)<=0:
            continue
        total+=1
        dates.add((row.get("date_start"),row.get("date_stop")))
        names = " ".join(str(row.get(k,"")) for k in ("campaign_name","adset_name","ad_name"))
        explicit = bool(MARK.search(names))
        if not explicit and (SKU.search(names) or row.get("objective") in
                ("OUTCOME_TRAFFIC","LINK_CLICKS","REACH","OUTCOME_AWARENESS","VIDEO_VIEWS")):
            continue
        if not all(ID.fullmatch(row[key]) for key in ("ad_id","adset_id","campaign_id")):
            raise ValueError("Identity")
        candidates.append((explicit,row))
    candidates.sort(key=lambda x:(not x[0],-float(x[1]["spend"]),x[1]["ad_id"]))
    rows=candidates[offset:offset+150]
    out.update(dates=sorted(dates),spent_ads=total,candidates=len(candidates),offset=offset,
               more=offset+len(rows)<len(candidates))
    warnings=out["warnings"]
    groups=nodes(c,[r["adset_id"] for _,r in rows],
        "account_id,campaign_id,destination_type,optimization_goal,promoted_object,targeting,attribution_spec",
        warnings,"groups")
    own=c.settings.meta_page_id
    valid={}
    keep={}
    for explicit,r in rows:
        g=groups.get(r["adset_id"])
        if not g:
            continue
        if (g.get("account_id")!=c.settings.meta_ad_account_id or g.get("campaign_id")!=r["campaign_id"]
            or (g.get("promoted_object") or {}).get("page_id")!=own
            or g.get("destination_type") not in MESSAGE):
            continue
        valid[g["id"]] = dict(campaign=r["campaign_id"],name=label(r.get("adset_name")),
            campaign_name=label(r.get("campaign_name")),destination=g["destination_type"],
            goal=g.get("optimization_goal"),window=g.get("attribution_spec"),
            audience=audience_summary(g.get("targeting") or {}))
        keep[r["ad_id"]]=dict(group=g["id"],marked=explicit,totals=counts(r))
    out["groups"]=valid
    ads=nodes(c,keep,"account_id,adset_id,created_time,creative{object_story_id,effective_object_story_id,video_id}",warnings,"ads")
    stories=set()
    for ad_id, record in keep.items():
        ad=ads.get(ad_id,{})
        if ad.get("account_id")!=c.settings.meta_ad_account_id or ad.get("adset_id")!=record["group"]:
            continue
        cr=ad.get("creative") or {}
        originals={cr[k] for k in ("object_story_id","effective_object_story_id") if cr.get(k)}
        record.update(created=ad.get("created_time"),video=bool(cr.get("video_id")))
        if len(originals)==1 and re.fullmatch(re.escape(own)+r"_[1-9]\d{4,23}",next(iter(originals))):
            record["story"]=next(iter(originals))
            stories.update(originals)
    out["ads"]=keep
    out["stories"]={}
    observed=nodes(c,stories,"created_time,message,attachments{media_type,type}",warnings,"stories",
                   c.settings.meta_page_access_token)
    for key,post in observed.items():
        # Never export the caption, profile details or comment bodies.
        caption=unicodedata.normalize("NFKC",str(post.get("message") or ""))
        media=((post.get("attachments") or {}).get("data") or [{}])[0]
        out["stories"][key]=dict(date=post.get("created_time"),collection=bool(MARK.search(caption)),
               skus=len(set(SKU.findall(caption.upper()))),kind=label(media.get("media_type")),
               subtype=label(media.get("type")))


def details(c,out,ids,scope):
    # Scope all supplied filters to this account; only return matching Page ads.
    dimensions = DIMS if scope=="all" else {scope:DIMS[scope]}
    options=dict(fields="ad_id,adset_id,campaign_id,spend,actions",date_preset="maximum",
                 filtering=json.dumps([{"field":"ad.id","operator":"IN","value":ids}]))
    selected=list(insights(c,options))
    keys={r["ad_id"]:r["adset_id"] for r in selected if r["ad_id"] in ids}
    groups=nodes(c,keys.values(),"account_id,promoted_object,destination_type",out["warnings"],"groups")
    for a,g in list(keys.items()):
        row=groups.get(g,{})
        if (row.get("account_id")!=c.settings.meta_ad_account_id or
            (row.get("promoted_object") or {}).get("page_id")!=c.settings.meta_page_id or
            row.get("destination_type") not in MESSAGE):
            del keys[a]
    if not keys:
        raise ValueError("Missing Page match")
    out["summary"]={r["ad_id"]:counts(r) for r in selected if r["ad_id"] in keys}
    out["dates"]=sorted(set((r["date_start"],r["date_stop"]) for r in selected if r["ad_id"] in keys))
    for label_,dim in dimensions.items():
        opts=dict(options,breakdowns=dim) if dim else dict(options,time_increment="monthly")
        values=[]
        try:
            for r in insights(c,opts):
                if keys.get(r["ad_id"])!=r["adset_id"]:
                    continue
                part=[r[k] for k in dim.split(",")] if dim else [r["date_start"],r["date_stop"]]
                values.append([r["ad_id"],*part,*counts(r)])
            out[label_]=values
        except Exception as exc:
            out["warnings"].append(label_+":"+problem(exc))


def history(c,p):
    if p.get("op")!="inspect":
        raise ValueError("Read only")
    out=check_identity(c)
    now=datetime.now(ZoneInfo(out["account"]["timezone_name"]))
    out.update(schema="collections-v1",observed=now.isoformat(),warnings=[],window="1d_click")
    scope=p.get("scope","catalog")
    if scope=="catalog":
        offset=p.get("offset",0)
        if type(offset)!=int or not 0<=offset<24000 or offset%150:
            raise ValueError("Offset")
        catalog(c,out,offset)
    elif scope in (*DIMS,"all"):
        ids=p.get("ad_filter")
        if not isinstance(ids,list) or not 1<=len(ids)<=30 or not all(
                isinstance(k,str) and ID.fullmatch(k) for k in ids) or len(set(ids))!=len(ids):
            raise ValueError("Invalid selection")
        details(c,out,ids,scope)
    else:
        raise ValueError("Unknown scope")
    return out
