"""Private companion to the main bot. No free-form Graph paths or Telegram messages."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import requests

from app.exceptions import MetaApiError, ValidationError
from app.meta_ads_client import MetaAdsClient


def callback(ticket, action, **args):
    data = dict(id=ticket, action=action, owner=os.environ["TELEGRAM_ALLOWED_USER_ID"].strip(),
                ts=int(time.time()), **args)
    body = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip().encode()
    sig = hmac.new(token, b"jc-ads-v1\n" + body, hashlib.sha256).hexdigest()
    url = "https://fb-ads-telegram-dispatcher.quyetby123p.workers.dev/jc-ads/task"
    r = requests.post(url, data=body, headers={"X-JC-Auth": sig, "Content-Type": "application/json"},
                      allow_redirects=False, timeout=25)
    if r.status_code != 200 or r.json().get("ok") is not True:
        raise ValueError("Callback unavailable")
    return r.json()


def client_for(p):
    account = os.environ["META_AD_ACCOUNT_ID"].strip().removeprefix("act_")
    page = os.environ["META_PAGE_ID"].strip()
    version = os.getenv("META_API_VERSION", "").strip() or "v21.0"
    if (account != p.get("account") or page != p.get("page") or
            not re.fullmatch(r"\d+", account) or not re.fullmatch(r"\d+", page) or
            not re.fullmatch(r"v\d+\.\d+", version)):
        raise ValueError("Profile")
    settings = SimpleNamespace(meta_access_token=os.environ["META_ACCESS_TOKEN"].strip(),
            meta_page_access_token=os.getenv("META_PAGE_ACCESS_TOKEN", "").strip(),
            meta_ad_account_id=account, meta_page_id=page, meta_api_version=version, retry_max=1)
    log = logging.Logger("private-ads")
    log.disabled = True
    return MetaAdsClient(settings, log)


def list_edge(c, edge, fields, **params):
    cursor = set()
    params.update(fields=fields, limit=400 if "breakdowns" in params else 100)
    while True:
        page = c._request("GET", f"/{c.ad_account_id}/{edge}", params=params)
        yield from page["data"]
        paging = page.get("paging", {})
        if not paging.get("next"):
            return
        after = paging.get("cursors", {}).get("after")
        if not after or after in cursor or len(cursor) >= 120:
            raise ValueError("Pagination")
        cursor.add(after)
        params = dict(params, after=after)


def check_identity(c):
    account = c._request("GET", "/" + c.ad_account_id,
                         params={"fields": "id,currency,timezone_name,account_status"})
    if account["id"] != c.ad_account_id or account["currency"] != "VND":
        raise ValueError("Account")
    page = c._request("GET", "/" + c.settings.meta_page_id, params={"fields": "id,name"},
                      access_token=c.settings.meta_page_access_token or None)
    if page["id"] != c.settings.meta_page_id:
        raise ValueError("Page")
    return dict(account=account, page=page)


def original(c, reel):
    post = c.resolve_post("https://www.facebook.com/reel/" + reel)
    if not (post.page_id == c.settings.meta_page_id and
            re.fullmatch(post.page_id + r"_\d+", post.object_story_id) and
            (post.video_id == reel or re.search(r"/reel/" + reel + r"(?:[/?#]|$)", post.permalink_url)) and
            (not post.video_id or post.video_id == reel)):
        raise ValueError("Reel identity")
    return post


def duplicates(c, reel, story):
    fields = "id,campaign_id,adset_id,status,effective_status,creative{object_story_id,effective_object_story_id,video_id}"
    matches = []
    for ad in list_edge(c, "ads", fields):
        cr = ad.get("creative") or {}
        if (str(cr.get("video_id")) == reel or
                (story and story in (cr.get("object_story_id"), cr.get("effective_object_story_id")))):
            matches.append(ad)
    return matches


def measurements(c, today, days):
    fields = "campaign_id,adset_id,ad_id,ad_name,spend,impressions,actions,action_values,video_play_actions"
    result = []
    for end in (today - timedelta(days=1), today - timedelta(days=days+1)):
        period = dict(since=str(end-timedelta(days=days-1)), until=str(end))
        items = []
        for row in list_edge(c, "insights", fields, level="ad", time_range=json.dumps(period),
                             use_unified_attribution_setting="true"):
            if float(row.get("spend") or 0) <= 0:
                continue
            for key in ("actions", "action_values"):
                row[key] = [{k: v for k, v in obj.items() if k in ("action_type", "value")}
                            for obj in row.get(key, []) if obj["action_type"] in
                            {"omni_purchase", "purchase", "offsite_conversion.fb_pixel_purchase",
                             "onsite_conversion.messaging_conversation_started_7d",
                             "onsite_conversion.purchase", "onsite_conversion.messaging_purchase"}]
            row["video"] = bool(row.pop("video_play_actions", []))
            items.append(row)
        result.append(dict(period=period, rows=items))
    return result


def reason(exc):
    # Never return raw exception text, request URLs or access tokens.
    msg = str(exc).lower()
    if any(v in msg for v in ("expired", "hết hạn", "invalid oauth", "validating access token")):
        return "token_invalid"
    if isinstance(exc, ValidationError):
        return "post_or_page_unverified"
    if isinstance(exc, MetaApiError):
        return "graph_" + (re.findall(r"\((\d{3})\)", msg) or ["error"])[0]
    return type(exc).__name__


def greeting_check(raw):
    """Compare the actual rendered greeting and reminder without returning private message bodies."""
    import app
    config = json.loads((Path(app.__file__).resolve().parents[1] / "config" /
                         "message_templates.json").read_text(encoding="utf-8-sig"))
    label = config["default_template_name"]
    expected = config["templates"][label]["creative_patch"]["page_welcome_message"]
    try:
        actual = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        actual = None
    if not isinstance(actual, dict):
        return {"match": False, "parsed": False}
    media = actual.get("media_type")
    current = actual.get("text_format") or {}
    standard = expected["text_format"]
    text = (current.get("message") or {}).get("text")
    reminder = (actual.get("reengagement") or {}).get("text")
    same = (media == expected["media_type"] == "text" and
            actual.get("landing_screen_type") == expected["landing_screen_type"] and
            actual.get("type") == expected["type"] and
            str(actual.get("template_id")) == str(expected["template_id"]) and
            current.get("customer_action_type") == standard.get("customer_action_type") and
            bool(text) and text == standard["message"]["text"])
    return dict(match=same, parsed=True, template=label if same else None,
                template_id_match=str(actual.get("template_id")) == str(expected["template_id"]),
                greeting_match=bool(text) and text == standard["message"]["text"],
                media=media if media in ("text","image","video") else None,
                reminder_matches=reminder == expected["reengagement"]["text"],
                reminder_disabled=actual.get("reengagement_disabled"),
                complete_match=actual == expected,
                digest=hashlib.sha256(json.dumps(actual, sort_keys=True).encode()).hexdigest())


def creative_summary(c, node, *, reference=False):
    from app.jc_reel_draft import read_node, require
    account = c.settings.meta_ad_account_id
    info = {}
    if reference:
        ad = read_node(c, node, "account_id,adset_id,creative{id}")
        require(ad["account_id"] == account, "ad")
        group = read_node(c, ad["adset_id"], "account_id,destination_type,optimization_goal,promoted_object")
        require(group["account_id"] == account and group["promoted_object"]["page_id"] == c.settings.meta_page_id, "group")
        info["destination"] = group["destination_type"]
        node = ad["creative"]["id"]
    cr = read_node(c, node, "account_id,object_story_id,effective_object_story_id,call_to_action_type,"
                   "object_type,video_id,page_welcome_message,asset_feed_spec,instagram_user_id,object_story_spec")
    require(cr["account_id"] == account, "account")
    for key in ("object_story_id", "effective_object_story_id", "object_type", "video_id", "call_to_action_type"):
        info[key] = cr.get(key)
    feed = cr.get("asset_feed_spec") or {}
    info["greeting"] = greeting_check(cr.get("page_welcome_message"))
    info.update(welcome=bool(cr.get("page_welcome_message")), instagram=bool(cr.get("instagram_user_id")),
                story_fields=sorted(cr.get("object_story_spec") or {}), feed_fields=sorted(feed),
                optimization=feed.get("optimization_type"), ct_types=feed.get("call_to_action_types"),
                ctas=[(v.get("type"), (v.get("value") or {}).get("app_destination"))
                      for v in feed.get("call_to_actions", [])])
    return info


def delivery(c, period, groups, dimension, window):
    """Read independent, additive spend and action breakdowns. Never join the two dimensions."""
    fields = "adset_id,spend,actions"
    options = (dict(use_unified_attribution_setting="true") if window == "unified"
               else dict(action_attribution_windows=json.dumps(["1d_click"])))
    rows = []
    for row in list_edge(c, "insights", fields, level="adset", time_range=json.dumps(period),
                         breakdowns=dimension, **options):
        if row["adset_id"] not in groups:
            continue
        if (row["date_start"], row["date_stop"]) != (period["since"], period["until"]):
            raise ValueError("dates")
        events = {a["action_type"]: a for a in row.get("actions", [])}
        values = [events.get(k, {}).get("value" if window == "unified" else "1d_click")
                  for k in ("onsite_conversion.purchase", "omni_purchase",
                            "offsite_conversion.fb_pixel_purchase")]
        if float(row.get("spend") or 0) > 0 or any(values):
            rows.append([row["adset_id"], *(row.get(k) for k in dimension.split(",")),
                         row.get("spend"), *values])
    return rows


def audience_summary(t):
    safe = {k: t[k] for k in ("age_min", "age_max", "age_range", "genders", "publisher_platforms",
            "facebook_positions", "instagram_positions", "messenger_positions", "device_platforms",
            "targeting_automation") if k in t}
    safe["countries"] = (t.get("geo_locations") or {}).get("countries")
    safe["interests"] = [i.get("name") for block in [t, *t.get("flexible_spec", [])]
                         for i in block.get("interests", [])]
    safe["fields"] = sorted(t)
    return safe


def matching_groups(c, result):
    from app.jc_reel_draft import read_node, require
    ids = {r["adset_id"] for r in result["duplicates"]}
    require(len(ids) <= 20, "groups")
    for item in sorted(ids):
        group = read_node(c, item, "account_id,campaign_id,status,promoted_object,targeting")
        require(group["account_id"] == c.settings.meta_ad_account_id and
                group["promoted_object"]["page_id"] == c.settings.meta_page_id and
                all(r["campaign_id"] == group["campaign_id"] for r in result["duplicates"]
                    if r["adset_id"] == item), "identity")
        result.setdefault("audiences", {})[item] = audience_summary(group["targeting"])
        result.setdefault("configured", {})[item] = group["status"]


def segments(c, result):
    groups = {s["id"] for s in result["adsets"]}
    try:
        for s in list_edge(c, "adsets", "id,targeting"):
            if s["id"] in groups:
                result.setdefault("audiences", {})[s["id"]] = audience_summary(s.get("targeting") or {})
    except Exception as exc:
        result["audiences_error"] = reason(exc)
    for period in result["periods"]:
        for dimension in ("age", "publisher_platform,platform_position"):
            for window in ("unified", "1d_click"):
                key = ("age" if dimension == "age" else "placement") + "_" + window
                try:
                    period[key] = delivery(c, period["period"], groups, dimension, window)
                except Exception as exc:
                    period[key + "_error"] = reason(exc)


def inspect(c, p):
    result = check_identity(c)
    today = datetime.now(ZoneInfo(result["account"]["timezone_name"])).date()
    story = ""
    try:
        post = original(c, p["reel"])
        story = post.object_story_id
        result["post"] = dict(story=story, video=post.video_id, text=post.message_text[:2400])
        result["attachment"] = getattr(post, "video_attachment_type", "")
    except Exception as exc:
        result["post_error"] = reason(exc)
    checks = {
        "duplicates": lambda: duplicates(c, p["reel"], story),
        "periods": lambda: measurements(c, today, p["days"]),
        "campaigns": lambda: list(list_edge(c, "campaigns", "id,name,effective_status,objective,daily_budget")),
        "adsets": lambda: list(list_edge(c, "adsets", "id,campaign_id,name,effective_status,destination_type,"
                                        "optimization_goal,attribution_spec,daily_budget,promoted_object")),
    }
    if p.get("diagnose"):
        checks["creative"] = lambda: creative_summary(c, p["diagnose"])
        checks["reference"] = lambda: creative_summary(c, p["reference"], reference=True)
    for key, read in checks.items():
        try:
            result[key] = read()
        except Exception as exc:
            result[key + "_error"] = reason(exc)
    active = {row["id"] for row in result.get("campaigns", []) if row["effective_status"] == "ACTIVE"}
    recent = {row["campaign_id"] for block in result.get("periods", []) for row in block["rows"]}
    if p.get("segments") is True or p.get("diagnose"):
        recent.update(ad["campaign_id"] for ad in result.get("duplicates", []))
    for key, field in (("campaigns", "id"), ("adsets", "campaign_id")):
        if key in result:
            result[key] = [r for r in result[key] if r[field] in active | recent]
    for row in result.get("adsets", []):
        row["promoted_object"] = {k: v for k, v in (row.get("promoted_object") or {}).items()
                                  if k in ("custom_event_type", "page_id", "pixel_id")}
    if p.get("segments") is True:
        try:
            segments(c, result)
        except Exception as exc:
            result["segments_error"] = reason(exc)
    if p.get("diagnose") and result.get("duplicates"):
        try:
            matching_groups(c, result)
        except Exception as exc:
            result["matching_groups_error"] = reason(exc)
    return result


def bounded_changes(c, envelope):
    """Apply only an individually signed, expiring set of changes. No generic write routes."""
    from app.jc_reel_draft import require
    p=json.loads(envelope["fixed"])
    account=c.settings.meta_ad_account_id
    page=c.settings.meta_page_id
    at=p["midnight"]
    run=p["mode"]
    out={"schema":"sales-release-v1","jobs":{}}
    def ready():
        require(time.time()<min(at-240,envelope["expires"]),"expired")
    ready()
    require(run=="scheduled" and p["greeting_mode"]=="keep","scope")
    chk=check_identity(c)["account"]
    require(chk["account_status"]==1 and chk["currency"]=="VND" and chk["timezone_name"]=="Asia/Ho_Chi_Minh","profile")
    def sha(value):
        return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    def stamp(s):
        return int(datetime.fromisoformat(s).timestamp()) if s else 0
    def node(key,fields):
        require(re.fullmatch(r"[1-9]\d{4,24}",key),"node")
        row=c._request("GET","/"+key,params={"fields":"id,account_id,"+fields})
        require(row["id"]==key and row["account_id"]==account,"identity")
        return row
    def edit(key,body):
        ready()
        require(re.fullmatch(r"[1-9]\d{4,24}",key),"node")
        response=c._request("POST","/"+key,data=body)
        require(response.get("success") is True,"update")
        job["changes"].append([key,list(body)])
    def create(edge,data):
        ready()
        require(edge in ("campaigns","adsets","ads","adcreatives") and
                (edge=="adcreatives" or data["status"]=="PAUSED"),"create")
        response=c._request("POST","/"+c.ad_account_id+"/"+edge,data=data)
        uid=response["id"]
        require(re.fullmatch(r"[1-9]\d{4,24}",uid),"created")
        job["created"][edge]=uid
        return uid
    def children(root,key,ids):
        child=root[key]
        require(not child.get("paging",{}).get("next") and len(child["data"])==len(ids)
                and {v["id"] for v in child["data"]}==set(ids),"children")
        return {v["id"]:v for v in child["data"]}
    def read(x,kind):
        web=kind!="mess"
        fields=("name,status,effective_status,objective,daily_budget,lifetime_budget,spend_cap,stop_time,"
          "adsets.limit(4){id,name,campaign_id,status,effective_status,start_time,end_time,daily_budget,lifetime_budget,"
          "promoted_object,optimization_goal,destination_type,targeting,attribution_spec"
          +(",value_rules_applied,value_rule_set_id,ad_set_goal" if web else "")+"},"
          "ads.limit(5){id,campaign_id,name,status,effective_status,adset_id,creative{id}}")
        root=node(x["campaign"],fields)
        require(root["name"]==x["name"] and root["objective"]==("OUTCOME_SALES" if web else "OUTCOME_ENGAGEMENT")
                and int(root.get("daily_budget") or 0)==x["budget"] and
                not int(root.get("lifetime_budget") or 0) and not int(root.get("spend_cap") or 0),"budget")
        pairs=list(zip(x["groups"],x["ads"])) if kind=="legacy" else [(x["group"],x["ad"])]
        sets=children(root,"adsets",[g for g,a in pairs])
        ads=children(root,"ads",[a for g,a in pairs])
        for i,(g,a) in enumerate(pairs):
            group,ad=sets[g],ads[a]
            require(group["campaign_id"]==ad["campaign_id"]==root["id"] and ad["adset_id"]==g
                    and ad["creative"]["id"]==x["creative"] and ad.get("name")==x.get("ad_name",ad["name"]),"links")
            require(not int(group.get("daily_budget") or 0),"daily")
            if kind=="legacy":
                require(int(group["lifetime_budget"])==x["budget_old"] and stamp(group["start_time"])==x["start"]+86400*i
                         and stamp(group["end_time"])==x["start"]+86400*(i+1),"timing")
            else:
                require(not group.get("end_time") and not int(group.get("lifetime_budget") or 0)
                        and not root.get("stop_time"),"end")
            t=group["targeting"]
            require(t["geo_locations"]["countries"]==["TH"] and t["age_min"]==25 and t["genders"]==[2]
                   and t["facebook_positions"]==["feed"] and t["publisher_platforms"]==["facebook"]
                   and not any(t.get(k) for k in ("flexible_spec","interests","custom_audiences","excluded_custom_audiences","behaviors")),"target")
            if kind in ("new","legacy"):
                require(t["age_max"]==44 and not t.get("targeting_automation",{}).get("advantage_audience"),"ages")
            else:
                require(t["age_max"]==65 and t["age_range"]==([25,54] if web else [35,54]) and
                        t["targeting_automation"]["advantage_audience"]==1,"ages")
            dest=group.get("promoted_object") or {}
            if web:
                require(group["optimization_goal"]=="OFFSITE_CONVERSIONS" and group["destination_type"] in ("UNDEFINED","WEBSITE")
                     and dest["pixel_id"]==p["pixel"] and dest["custom_event_type"]=="PURCHASE"
                     and group.get("value_rules_applied") is False and not group.get("value_rule_set_id"),"sales")
            else:
                require(dest["page_id"]==page and group["destination_type"]=="MESSENGER" and
                    group["optimization_goal"]=="MESSAGING_PURCHASE_CONVERSION" and
                    group["attribution_spec"]==[dict(event_type="CLICK_THROUGH",window_days=1)],"messenger")
        return root,sets,ads
    def snap(x,rows):
        r,gs,ads=rows
        return dict(budget=x["budget"],state=[r["status"]]+[v["status"] for v in (*gs.values(),*ads.values())],
                effective=[r["effective_status"]]+[v["effective_status"] for v in (*gs.values(),*ads.values())],
                start=[stamp(g.get("start_time")) for g in gs.values()],end=[stamp(g.get("end_time")) for g in gs.values()],
                goals=[(g.get("ad_set_goal") or {}).get("type") for g in gs.values()],
                rules=[g.get("value_rules_applied") for g in gs.values()])
    def active(x,kind,when):
        job["stage"]="check_schedule"
        s=snap(x,read(x,kind))
        require(s["start"]==[when] if when else s["start"][0]<=time.time()+60,"schedule")
        require(s["state"]==["PAUSED"]*3,"was_paused")
        job["stage"]="enable_children"
        edit(x["ad"],{"status":"ACTIVE"})
        edit(x["group"],{"status":"ACTIVE"})
        time.sleep(3)
        job["stage"]="verify_children"
        for iteration in range(4):
            s=snap(x,read(x,kind))
            job["children"]=s
            if s["state"]==["PAUSED","ACTIVE","ACTIVE"]:break
            time.sleep(5)
        require(s["state"]==["PAUSED","ACTIVE","ACTIVE"] and
            not set(s["effective"]).intersection({"DISAPPROVED","WITH_ISSUES","ARCHIVED","DELETED"}),"not_ready")
        if when: require(s["start"]==[when],"schedule")
        if kind=="new":
            require(s["goals"]==[0],"broad")
            require(when==at and job["prior"]["state"]==["ACTIVE"]*5,"protect")
        job["stage"]="enable_campaign"
        edit(x["campaign"],{"status":"ACTIVE"})
        job["stage"]="final"
        for iteration in range(4):
            time.sleep(3+iteration)
            after=snap(x,read(x,kind))
            job["after"]=after
            if after["state"]==["ACTIVE"]*3:break
        require(after["state"]==["ACTIVE"]*3 and not set(after["effective"]).intersection({"DISAPPROVED","WITH_ISSUES"}),"status")
        if when:require(after["start"]==[when],"time")
        if kind=="new":
            require(after["goals"]==[0] and after["start"]==[at],"goal")
            job["stage"]="stop_previous"
            old=p["legacy"]
            before=snap(old,read(old,"legacy"))
            require(before["state"]==["ACTIVE"]*5,"prior_status")
            edit(old["campaign"],{"status":"PAUSED"})
            for iteration in range(5):
                time.sleep(3+iteration)
                prior=snap(old,read(old,"legacy"))
                job["prior_final"]=prior
                if prior["state"][0]=="PAUSED" and prior["effective"][0]=="PAUSED":break
            require(prior["state"][0]=="PAUSED" and prior["effective"][0]=="PAUSED","prior")

    def jade():
        x=dict(p["jade"])
        job["stage"]="album"
        actual=node(x["ad"],"campaign_id,adset_id,creative{id}")
        require(actual["campaign_id"]==x["campaign"] and actual["adset_id"]==x["group"],"parents")
        x["creative"]=actual["creative"]["id"]
        job["attached"]=x["creative"]
        def verify_creative(key,original=False):
            cr=node(key,"object_story_id,effective_object_story_id,call_to_action_type,page_welcome_message")
            ids={cr[k] for k in ("object_story_id","effective_object_story_id") if cr.get(k)}
            require(ids=={x["story"]} and cr.get("call_to_action_type")=="MESSAGE_PAGE","story")
            g=greeting_check(cr.get("page_welcome_message"))
            job["greeting"]=[g.get("complete_match"),g.get("reminder_disabled")]
            if original:
                require(g.get("complete_match"),"original_greeting")
            else:
                require(g.get("digest")==p["current_greeting"] and g.get("template_id_match") and g.get("reminder_disabled") is True,"greeting_changed")
        verify_creative(x["creative"])
        job["stage"]="check_draft"
        state=snap(x,read(x,"mess"))
        job["before"]=state
        require(state["state"]==["PAUSED"]*3,"not_paused")
        require(not set(state["effective"]).intersection({"DISAPPROVED","WITH_ISSUES"}),"review")
        job["stage"]="verify_post"
        post=c._request("GET","/"+x["story"],params={"fields":"id,is_published,attachments{media_type}"},
                        access_token=c.settings.meta_page_access_token or None)
        require(post["id"]==x["story"] and post.get("is_published") is not False and
                post["attachments"]["data"][0]["media_type"]=="album","post")
        job["stage"]="schedule"
        if state["start"]!=[at]:
            edit(x["group"],{"start_time":at})
            time.sleep(3)
        for i in range(3):
            after=snap(x,read(x,"mess"))
            job["scheduled"]=after
            if after["start"]==[at]:break
            time.sleep(4)
        require(after["start"]==[at] and after["state"]==["PAUSED"]*3,"time")
        job["stage"]="current_creative"
        verify_creative(x["creative"])
        active(x,"mess",at)
        verify_creative(x["creative"])
    def reference():
        template=p["manual"]
        group=node(template["group"],"campaign_id,ad_set_goal,value_rules_applied,optimization_goal,promoted_object")
        require(group["campaign_id"]==template["campaign"] and group.get("ad_set_goal",{}).get("type")==0 and
                group.get("value_rules_applied") is False and group["promoted_object"]["pixel_id"]==p["pixel"] and
                group["promoted_object"]["custom_event_type"]=="PURCHASE" and group["optimization_goal"]=="OFFSITE_CONVERSIONS","reference")
    def festive():
        job["stage"]="reference"
        reference()
        x=p["festive"]
        job["stage"]="check"
        rows=read(x,"festive")
        before=snap(x,rows)
        job["before"]=before
        require(before["state"]==["ACTIVE"]*3 and before["goals"] in ([None],[0]),"scope")
        cr=node(x["creative"],"object_story_spec,call_to_action_type")
        spec=cr["object_story_spec"]
        button=spec["video_data"]["call_to_action"]
        require(spec["page_id"]==page and cr["call_to_action_type"]==button["type"]=="SHOP_NOW" and
                button["value"]["link"]==x["url"],"button")
        job["stage"]="set_broad"
        if before["goals"]==[None]:
            edit(x["group"],{"ad_set_goal":{"type":0}})
            time.sleep(3)
        job["stage"]="verify"
        for i in range(4):
            after=snap(x,read(x,"festive"))
            job["after"]=after
            if after["goals"]==[0]:break
            time.sleep(4)
        require(after["goals"]==[0] and before["state"]==after["state"] and after["start"]==before["start"],"goal")
    def cream():
        job["stage"]="reference"
        reference()
        old=p["legacy"]
        x=dict(p["new"])
        job["stage"]="prior"
        job["prior"]=snap(old,read(old,"legacy"))
        require(job["prior"]["state"]==["ACTIVE"]*5,"prior")
        require(old["budget_old"]==x["budget"] and x["name"]!=old["name"],"scope")
        def creative(key,shared):
            cr=node(key,"object_story_spec,call_to_action_type")
            spec=cr["object_story_spec"]
            data=spec["link_data"]
            cards=data["child_attachments"]
            require(spec["page_id"]==page and sha(data["message"])==x["copy"] and len(cards)==3
                    and [v["image_hash"] for v in cards]==x["hashes"] and data["link"]==x["url"]
                    and sha([v["name"] for v in cards])==x["titles"]
                    and all(v["link"]==x["url"] and v["call_to_action"]["type"]=="SHOP_NOW" for v in cards),"cards")
            if shared:
                act=data.get("call_to_action") or {}
                job["button"]={"ad":cr.get("call_to_action_type"),"link":act.get("type"),"cards":len(cards)}
                require("SHOP_NOW" in (cr.get("call_to_action_type"),act.get("type")) and
                        (act.get("value") or {}).get("link",x["url"])==x["url"],"shared_button")
            return data
        base=creative(old["creative"],False)
        job["stage"]="check_duplicates"
        result=c._request("GET","/"+c.ad_account_id+"/campaigns",params=dict(fields="id,name,status",limit=100))
        require(not any(v["name"]==x["name"] for v in result["data"]),"duplicate")
        job["stage"]="creative"
        button=dict(type="SHOP_NOW",value=dict(link=x["url"]))
        cards=[dict(image_hash=card["image_hash"],name=card["name"],link=x["url"],call_to_action=button)
               for card in base["child_attachments"]]
        payload=dict(name=x["ad_name"]+"_CR",object_story_spec={"page_id":page,"link_data":{
            "message":base["message"],"link":x["url"],"call_to_action":button,"child_attachments":cards,
            "multi_share_end_card":False,"multi_share_optimized":False}},contextual_multi_ads={"enroll_status":"OPT_OUT"})
        x["creative"]=create("adcreatives",payload)
        job["stage"]="verify_button"
        creative(x["creative"],True)
        job["stage"]="campaign"
        x["campaign"]=create("campaigns",dict(name=x["name"],objective="OUTCOME_SALES",buying_type="AUCTION",
             special_ad_categories=[],bid_strategy="LOWEST_COST_WITHOUT_CAP",status="PAUSED",daily_budget=x["budget"]))
        job["stage"]="group"
        c.settings.meta_thailand_beneficiary_id=os.getenv("META_THAILAND_UNIVERSAL_BENEFICIARY_ID","")
        c.settings.meta_thailand_payer_id=os.getenv("META_THAILAND_UNIVERSAL_PAYER_ID","")
        target=dict(geo_locations=dict(countries=["TH"]),age_min=25,age_max=44,genders=[2],publisher_platforms=["facebook"],
                      facebook_positions=["feed"],targeting_automation={"advantage_audience":0})
        group=dict(name=x["name"]+" - Facebook Feed",campaign_id=x["campaign"],status="PAUSED",billing_event="IMPRESSIONS",
               optimization_goal="OFFSITE_CONVERSIONS",destination_type="WEBSITE",ad_set_goal={"type":0},
               targeting=target,promoted_object={"pixel_id":p["pixel"],"custom_event_type":"PURCHASE"})
        group["start_time"]=at
        x["group"]=create("adsets",c._apply_regional_regulation_requirements(group))
        job["stage"]="ad"
        x["ad"]=create("ads",dict(name=x["ad_name"],adset_id=x["group"],status="PAUSED",
               creative={"creative_id":x["creative"]},contextual_multi_ads={"enroll_status":"OPT_OUT"}))
        time.sleep(4)
        job["stage"]="proof"
        before=snap(x,read(x,"new"))
        job["draft"]=before
        require(before["state"]==["PAUSED"]*3 and before["goals"]==[0],"proof")
        creative(x["creative"],True)
        active(x,"new",at)
    for key,action in [("album",jade),("video",festive),("carousel",cream)]:
        if key not in p["jobs"]:continue
        job=out["jobs"][key]={"verified":False,"changes":[],"created":{},"stage":"before"}
        try:
            ready()
            action()
            job.update(verified=True,stage="complete")
        except Exception as exc:
            job.update(problem=reason(exc),codes=re.findall(r"\b(?:sub)?code=\d+",str(exc)))
            if isinstance(exc,MetaApiError) and re.match(r"Meta API loi \(4\d\d\):",str(exc)):
                clean=str(exc)[:300]
                if not re.search(r"(?i)https?://|access.token|bearer|[\w-]{36,}|\d{10,}",clean):job["message"]=clean
            if isinstance(exc,ValueError) and re.fullmatch("[a-z_]{1,36}",str(exc)): job["failure"]=str(exc)
        job["checked"]=int(time.time())
    return out



def execute(p):
    if p.get("op")=="fixed_sales_schedule":
        blob=json.dumps(p,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()
        if hashlib.sha256(blob).hexdigest()!="5c2d0474d707b410144ab9e6a59814ccf0ed371a3230a3e0d7ae9fc0090d1053" or time.time()>=p["expires"]:
            raise ValueError("Denied")
        return bounded_changes(client_for(p),p)
    if (not re.fullmatch(r"[1-9]\d{5,23}", p["reel"]) or type(p["days"]) is not int
            or not 1 <= p["days"] <= 45):
        raise ValueError("Request")
    if p["op"] == "inspect":
        if p.get("view") == "collection_history":
            from app.jc_collection_history import history
            return history(client_for(p), p)
        if p.get("view") == "page_posts":
            from app.jc_post_insights import page_report
            return page_report(client_for(p), p)
        if p.get("view") == "daily_ad":
            from app.jc_performance import monitor
            return monitor(client_for(p))
        return inspect(client_for(p), p)
    if p["op"] == "draft_reel":
        from app.jc_reel_draft import draft
        return draft(client_for(p), p)
    if p["op"] == "extend_reel":
        from app.jc_reel_draft import extend
        return extend(client_for(p), p)
    raise ValueError("Unsupported operation")


def run_ticket(ticket):
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", ticket):
            return 1
        if (os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or
                os.environ.get("GITHUB_REF") != "refs/heads/main" or
                os.environ.get("GITHUB_REPOSITORY") != "quyetby123p/jenniechoo"):
            return 1
        inputs = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["inputs"]
        if (inputs.get("task"), inputs.get("source"), inputs.get("bot")) != ("telegram-update", "jc-ads-v1", "main"):
            return 1
        p = callback(ticket, "claim")["request"]
        try:
            result = execute(p)
            if len(json.dumps(result).encode()) > 950000:
                result = {"error": "narrow_period"}
        except Exception as exc:
            result = {"error": reason(exc)}
        callback(ticket, "report", result=result)
        return 0
    except Exception:
        print("Private companion task unavailable. Check the authenticated channel before retrying.")
        return 1
