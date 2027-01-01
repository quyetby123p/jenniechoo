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


def create_page_video(c,envelope):
    """Use only the original videos and a verified greeting. Release only newly created objects."""
    from app.jc_reel_draft import (require,read_node,select_audience,configure_groups,
        verify_target,planned_target,require_children)
    p=json.loads(envelope["fixed"])
    result=dict(verified=False,stage="profile",jobs=[],started=int(time.time()))
    account,page=envelope["account"],envelope["page"]
    ref=p["reference"]
    jobs=p["items"]
    def clock():
        require(envelope["expires"]-900<=time.time()<envelope["expires"],"clock")
    def ready(obj):
        require(obj.get("effective_status") not in ("DELETED","ARCHIVED","DISAPPROVED","WITH_ISSUES","PENDING_BILLING_INFO"),"review")
    def fresh_id(x):
        require(isinstance(x,str) and re.fullmatch(r"[1-9]\d{5,23}",x) and x not in known,"id")
        known.add(x)
        return x
    def greeting(raw):
        check=greeting_check(raw)
        require(check.get("digest")==ref["digest"] and check.get("reminder_disabled") is True
                and check.get("template_id_match") is True,"welcome")
        return json.loads(raw) if isinstance(raw,str) else raw
    def source():
        a=read_node(c,ref["ad"],"account_id,campaign_id,adset_id,creative{id,account_id,object_story_id,effective_object_story_id,page_welcome_message,call_to_action_type}")
        cr=a["creative"]
        require(a["account_id"]==cr["account_id"]==account and a["campaign_id"]==ref["campaign"] and a["adset_id"]==ref["group"]
            and cr["id"]==ref["creative"] and cr["object_story_id"]==cr["effective_object_story_id"]==ref["story"]
            and cr["call_to_action_type"]=="MESSAGE_PAGE","anchor")
        return greeting(cr["page_welcome_message"])
    def confirm_reel(j):
        auth=c.settings.meta_page_access_token
        require(auth and c._request("GET","/me",params={"fields":"id"},access_token=auth)["id"]==page,"owner")
        def owner(key,fields):
            node=c._request("GET","/"+key,params={"fields":"id,"+fields},access_token=auth)
            require(node["id"]==key,"owner_key")
            return node
        post=owner(j["story"],"message,is_published,attachments{type,media_type,target}")
        files=post["attachments"]["data"]
        require(j["story"].startswith(page+"_") and post.get("is_published") is True,"published")
        require(len(files)==1,"media_count")
        at=files[0]
        require(at.get("type") in ("video_inline","video_direct_response") and at.get("media_type") in (None,"video"),"video_kind")
        require((at.get("target") or {}).get("id")==j["reel"],"video_key")
        result["attachment"]=at["type"]
        require(not owner(j["story"],"is_hidden,is_expired").get("is_hidden"),"hidden")
        vid=owner(j["reel"],"status,picture")
        require(vid["status"]["video_status"]=="ready","video_status")
        state=vid["status"].get("copyright_check_status") or {}
        require(not state.get("matches_found") and str(state.get("status","")).lower() not in ("blocked","failed","error","restricted"),"video_review")
        message=post["message"]
        require(hashlib.sha256(message.strip().encode()).hexdigest()==p["caption_hash"],"caption_changed")
        return SimpleNamespace(message_text=message,object_story_id=j["story"],video_id=j["reel"],page_id=page,
                               video_thumbnail_url=vid.get("picture",""),video_attachment_type=at["type"])
    def check_cr(obj,j):
        spec=obj.get("object_story_spec") or {}
        v=spec.get("video_data") or {}
        require(obj["account_id"]==account and spec.get("page_id")==page and v.get("video_id")==j["reel"]
                and obj.get("video_id") in (None,j["reel"]) and obj.get("object_story_id")!=j["story"]
                and obj.get("effective_object_story_id")!=j["story"],"video")
        require(v.get("message")==caption and (v.get("call_to_action") or {}).get("type")=="MESSAGE_PAGE"
                and obj.get("call_to_action_type") in (None,"MESSAGE_PAGE"),"content")
        greeting(obj.get("page_welcome_message") or v.get("page_welcome_message"))
        features=(obj.get("degrees_of_freedom_spec") or {}).get("creative_features_spec") or {}
        for opt in ("music_generation","text_optimizations"):
            require((features.get(opt) or {}).get("enroll_status")!="OPT_IN","enhancement")
    fields="account_id,object_story_spec,object_story_id,effective_object_story_id,video_id,call_to_action_type,page_welcome_message,degrees_of_freedom_spec"
    def check_campaign(row,j,state):
        require(row["account_id"]==account and row["status"]==state and row["objective"]=="OUTCOME_ENGAGEMENT"
            and row["name"]==j["name"] and int(row["daily_budget"])==p["budget"]
            and not int(row.get("lifetime_budget") or 0) and not row.get("stop_time"),"budget")
        ready(row)
    def check_group(row,made,data,state):
        require(row["campaign_id"]==made["campaign"] and row["status"]==state and row["name"]==data["name"]
            and row["destination_type"]=="MESSENGER" and row["promoted_object"]["page_id"]==page
            and row["optimization_goal"]=="MESSAGING_PURCHASE_CONVERSION" and row["attribution_spec"]==data["attribution_spec"]
            and not int(row.get("daily_budget") or 0) and not int(row.get("lifetime_budget") or 0) and not row.get("end_time"),"group")
        verify_target(row["targeting"],data["targeting"])
        ready(row)
    camp_fields="account_id,status,effective_status,objective,name,daily_budget,lifetime_budget,stop_time"
    group_fields="campaign_id,status,effective_status,name,optimization_goal,destination_type,promoted_object,targeting,attribution_spec,daily_budget,lifetime_budget,end_time"
    def verify(j,made,data,states):
        config=camp_fields+",adsets.limit(2){id,"+group_fields+"},ads.limit(2){id,account_id,name,adset_id,campaign_id,status,effective_status,creative{id,"+fields+"}}"
        row=read_node(c,made["campaign"],config)
        check_campaign(row,j,states[0])
        for kind in ("adsets","ads"):
            require(len(row[kind]["data"])==1 and not row[kind].get("paging",{}).get("next"),"children")
        g=row["adsets"]["data"][0]
        a=row["ads"]["data"][0]
        require(g["id"]==made["group"]==a["adset_id"] and a["id"]==made["ad"] and a["campaign_id"]==made["campaign"]
              and a["account_id"]==account and a["name"]==j["ad_name"] and a["status"]==states[2]
              and a["creative"]["id"]==made["creative"],"ad")
        check_group(g,made,data,states[1])
        check_cr(a["creative"],j)
        ready(a)
        return dict(configured=[i["status"] for i in (row,g,a)],effective=[i["effective_status"] for i in (row,g,a)],
                    greeting=True,reminder_disabled=True,original=True,cta=True,target=True,
                    budget=int(row["daily_budget"]),checked=int(time.time()))
    def readback(j,made,data,states):
        for delay in (0,2,4,6):
            if delay:time.sleep(delay)
            try:return verify(j,made,data,states)
            except ValueError:
                if delay==6:raise
    def no_conflict(j,expected=None):
        found=duplicates(c,j["reel"],j["story"])
        require(not found or (expected and len(found)==1 and found[0]["id"]==expected),"duplicate")
    try:
        clock()
        dispatch=c._request
        waits=iter((35,65,110))
        def guarded(method,path,**kw):
            clock()
            if method=="POST":
                return dispatch(method,path,**kw)
            require(method=="GET","read")
            while True:
                clock()
                try:return dispatch(method,path,**kw)
                except MetaApiError as exc:
                    if not re.search(r"\bcode=17\b|\bsubcode=2446079\b",str(exc)):raise
                    delay=next(waits,None)
                    if delay is None:raise
                    time.sleep(delay)
        c._request=guarded
        acct=check_identity(c)["account"]
        require(acct["account_status"]==1 and acct["timezone_name"] in ("Asia/Ho_Chi_Minh","Asia/Saigon") and c.settings.retry_max==1,"account")
        require(len(jobs)==1 and p["mode"]=="original_library_reference" and type(p["budget"]) is int and p["budget"]>0 and
            all(len({j[f] for j in jobs})==len(jobs) for f in ("story","reel","name","ad_name")),"pair")
        result["stage"]="verify_reference"
        welcome=source()
        result["stage"]="existing"
        existing=list(list_edge(c,"campaigns","id,name"))
        known={v["id"] for v in existing}|set(ref.values())|{account,page}
        for j in jobs:
            known.update([j["reel"],j["source"],j["story"]])
            require([v["id"] for v in existing if v["name"]==j["name"]]==[j["draft"]["campaign"]],"name")
            known.update(j["draft"].values())
        prepared=[]
        for j in jobs:
            result["stage"]="verify_original"
            post=confirm_reel(j)
            require(post.page_id==page and post.object_story_id==j["story"] and post.video_id==j["reel"] and
                len(j["codes"])==2 and set(re.findall(r"#(JC[A-Z]*[0-9]+)\b",post.message_text.upper()))==set(j["codes"]),"sku")
            no_conflict(j,j["draft"].get("ad"))
            result["stage"]="audience"
            seed=select_audience(c,j["source"])
            target=planned_target(seed["targeting"],j["selection"])
            plan=SimpleNamespace(campaign_name=j["name"],objective="OUTCOME_ENGAGEMENT",budget_daily_vnd=p["budget"],
                message_template_name="validated",raw={"creative_payload_overrides":{"page_welcome_message":welcome}})
            slot,data=configure_groups(c,[dict(id=seed["id"],name=j["label"],targeting=target)],plan,post,j["ad_name"])[0]
            require(data["status"]=="PAUSED" and data["destination_type"]=="MESSENGER"
                and data["optimization_goal"]=="MESSAGING_PURCHASE_CONVERSION"
                and data["promoted_object"]["page_id"]==page and data["attribution_spec"]==[dict(event_type="CLICK_THROUGH",window_days=1)]
                and not set(data).intersection({"daily_budget","lifetime_budget","end_time"}),"configuration")
            prepared.append((j,post,plan,slot,data))
        for j,post,plan,slot,data in prepared:
            made=dict(j["draft"])
            item=dict(created=made,changes=[],verified=False)
            result["jobs"].append(item)
            result["stage"]="identity"
            require(len(jobs)==1 and j is jobs[0] and set(made)=={"campaign","group","creative"},"scope")
            def pending():
                check_campaign(read_node(c,made["campaign"],camp_fields),j,"PAUSED")
                check_group(read_node(c,made["group"],group_fields),made,data,"PAUSED")
                require_children(c,made["campaign"],"adsets",[made["group"]])
                require_children(c,made["campaign"],"ads",[])
            pending()
            caption=post.message_text
            from urllib.parse import urlparse
            thumb=post.video_thumbnail_url
            url=urlparse(thumb)
            require(url.scheme=="https" and url.hostname and url.hostname.endswith((".fbcdn.net",".facebook.com",".fbsbx.com")),"thumbnail")
            result["stage"]="page_video"
            item["existing_asset"]=True
            item["caption_length"]=len(caption)
            no_conflict(j)
            body=dict(name=slot.ad_name+"_CR",
                object_story_spec=dict(page_id=page,video_data=dict(video_id=j["reel"],message=caption,image_url=thumb,
                   call_to_action=dict(type="MESSAGE_PAGE"))),page_welcome_message=welcome,
                degrees_of_freedom_spec=dict(creative_features_spec={k:{"enroll_status":"OPT_OUT"} for k in ("music_generation","text_optimizations")}),
                contextual_multi_ads={"enroll_status":"OPT_OUT"})
            clock()
            created=c._request("POST","/"+c.ad_account_id+"/adcreatives",data=body)
            made["creative"]=fresh_id(created["id"])
            result["stage"]="verify_creative"
            for delay in (0,4,10):
                if delay:time.sleep(delay)
                newcr=read_node(c,made["creative"],fields)
                try:check_cr(newcr,j);break
                except ValueError:
                    if delay==10:raise
            item["media_verified"]=True
            result["stage"]="create_ad"
            pending()
            clock()
            made["ad"]=fresh_id(c.create_ad(plan,slot,made["group"],made["creative"],destination_type_override="MESSENGER"))
            result["stage"]="verify_draft"
            item["draft"]=readback(j,made,data,["PAUSED"]*3)
            result["stage"]="guard"
            require(confirm_reel(j).message_text==caption,"caption_changed")
            source()
            no_conflict(j,made["ad"])
            verify(j,made,data,["PAUSED"]*3)
            for key in ("ad","group","campaign"):
                result["stage"]="enable_"+key
                if key=="campaign":
                    readback(j,made,data,["PAUSED","ACTIVE","ACTIVE"])
                clock()
                activated=c._request("POST","/"+made[key],data={"status":"ACTIVE"})
                require(activated.get("success") is True,"publish")
                item["changes"].append(key)
            result["stage"]="confirm"
            item["after"]=readback(j,made,data,["ACTIVE"]*3)
            item["verified"]=True
            item["after"]["original_reference"]=True
        result.update(stage="complete",verified=True)
    except Exception as exc:
        result.update(problem=reason(exc),codes=re.findall(r"\b(?:sub)?code=\d+",str(exc)))
        if isinstance(exc,ValueError) and re.fullmatch("[A-Za-z_]{2,28}",str(exc)):
            result["detail"]=str(exc)
        if isinstance(exc,MetaApiError) and re.match(r"Meta API loi \(4\d\d\):",str(exc)) and not re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}",str(exc)):
            result["message"]=re.sub(r"\d{5,}","[ref]",str(exc))[:225]
    result["finished"]=int(time.time())
    return result


def execute(p):
    if p.get("op")=="scoped_page_video":
        blob=json.dumps(p,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()
        if hashlib.sha256(blob).hexdigest()!="52e14c1e76c0fb26932fe7a36bf20d8d5e112c1fc645063bf29ff283a1539789" or time.time()>=p["expires"]:
            raise ValueError("Denied")
        return create_page_video(client_for(p),p)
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
