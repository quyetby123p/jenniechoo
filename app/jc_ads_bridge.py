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


def album_draft(c,p):
    """Single approved, expiring, immutable draft. Never change an existing object."""
    import app
    import unicodedata
    from app.jc_reel_draft import read_node, require, configure_groups, verified_group, require_children
    created={"campaign":p["campaign"],"group":p["group"]}
    checks={}
    stage="profile"
    try:
        def live():
            require(time.time()<p["expires"] and p["status"]=="PAUSED", "expired")
        live()
        acct=check_identity(c)["account"]
        require(acct["account_status"]==1 and acct["currency"]=="VND"
                and acct["timezone_name"]=="Asia/Ho_Chi_Minh","account")
        require(p["destination"]=="MESSENGER" and type(p["budget"])==int and p["budget"]>0, "scope")
        page=c.settings.meta_page_id
        story=p["story"]
        require(re.fullmatch(re.escape(page)+r"_[1-9]\d{5,23}",story), "story")
        stage="verify_album"
        stamp=datetime.fromisoformat(p["published"])
        resp=c._request("GET", "/"+page+"/posts",params=dict(
                fields="id,created_time,message,attachments{type,media_type}",
                since=int(stamp.timestamp())-1800,until=int(stamp.timestamp())+1800,limit=30),
                access_token=c.settings.meta_page_access_token or None)
        matched=[v for v in resp["data"] if v["id"]==story]
        require(len(matched)==1, "identity")
        row=matched[0]
        item=row["attachments"]["data"][0]
        require(datetime.fromisoformat(row["created_time"])==stamp and item.get("media_type")=="album"
                and p["title"].upper() in unicodedata.normalize("NFKC",row["message"]).upper(), "album")
        checks["album"]=True
        stage="duplicates"
        hits=duplicates(c,"0",story)
        if hits:
            return dict(verified=False,stage=stage,matches=len(hits),created=created)
        stage="empty"
        require_children(c,created["campaign"],"adsets",[created["group"]])
        require_children(c,created["group"],"ads",[])
        checks["empty"]=True
        checks["unique"]=True
        stage="greeting"
        cfg=json.loads((Path(app.__file__).resolve().parents[1]/"config"/"message_templates.json").read_text(encoding="utf-8-sig"))
        template=cfg["default_template_name"]
        require(template==p["template"],stage)
        welcome=cfg["templates"][template]["creative_patch"]["page_welcome_message"]
        require(welcome and greeting_check(welcome).get("complete_match"),stage)
        plan=SimpleNamespace(campaign_name=p["name"],objective="OUTCOME_ENGAGEMENT",
                budget_daily_vnd=p["budget"],message_template_name=template,
                raw={"creative_payload_overrides":{"page_welcome_message":welcome}})
        post=SimpleNamespace(page_id=page,object_story_id=story,video_id=None)
        target=dict(geo_locations={"countries":["TH"]},age_min=p["minimum"],age_max=65,
            genders=[2],age_range=[p["lower"],p["upper"]],targeting_automation={"advantage_audience":1},
            publisher_platforms=["facebook"],facebook_positions=["feed"])
        stage="plan"
        slot,group_data=configure_groups(c,[dict(id="broad",name=p["label"],targeting=target)],
                                         plan,post,p["ad_name"])[0]
        require(group_data["status"]=="PAUSED" and group_data["destination_type"]=="MESSENGER"
                and group_data["promoted_object"]["page_id"]==page
                and group_data["optimization_goal"]=="MESSAGING_PURCHASE_CONVERSION"
                and group_data["attribution_spec"]==[dict(event_type="CLICK_THROUGH",window_days=1)],stage)
        def verify_campaign():
            camp=read_node(c,created["campaign"],"account_id,status,objective,daily_budget,name")
            require(camp["account_id"]==c.settings.meta_ad_account_id and camp["status"]=="PAUSED"
                and camp["name"]==plan.campaign_name and int(camp["daily_budget"])==p["budget"]
                and camp["objective"]==plan.objective, "campaign")
            checks["campaign"]=camp["status"]
        def verify_creative():
            cr=read_node(c,created["creative"],"account_id,object_story_id,effective_object_story_id,"
                        "call_to_action_type,page_welcome_message")
            require(cr["account_id"]==c.settings.meta_ad_account_id and
                {cr[k] for k in ("object_story_id","effective_object_story_id") if cr.get(k)}=={story},
                "original")
            greet=greeting_check(cr.get("page_welcome_message"))
            checks.update(story=story,cta=cr.get("call_to_action_type"),greeting=greet.get("complete_match",False))
            if not checks["cta"]:
                feed=read_node(c,created["creative"],"asset_feed_spec").get("asset_feed_spec") or {}
                types=feed.get("call_to_action_types") or []
                acts=[s["type"] for s in feed.get("call_to_actions",[]) if s.get("type")]
                checks["feed_action"]=sorted(set(types+acts))
                if set(types+acts)=={"MESSAGE_PAGE"}:
                    checks["cta"]="MESSAGE_PAGE"
            require(checks["greeting"] and checks["cta"]=="MESSAGE_PAGE","creative")
        def verify_group():
            group=verified_group(c,created["group"],created["campaign"],group_data)
            require(group.get("attribution_spec")==group_data["attribution_spec"],"window")
            actual=read_node(c,created["group"],"targeting")["targeting"]
            keys=("age_min","age_max","age_range","genders","publisher_platforms","facebook_positions")
            require(all(actual.get(key)==target[key] for key in keys) and
                    actual["targeting_automation"]["advantage_audience"]==1 and
                    actual["geo_locations"]["countries"]==["TH"] and not any(actual.get(k) for k in
                    ("interests","flexible_spec","custom_audiences","excluded_custom_audiences","behaviors")),"target")
            checks.update(group=group["status"],destination=group["destination_type"],
                          goal=group["optimization_goal"],target=audience_summary(actual),
                          window=group["attribution_spec"])
        stage="verify_campaign"
        verify_campaign()
        stage="verify_group"
        verify_group()
        live()
        stage="reference"
        ref=creative_summary(c,p["reference"],reference=True)
        require(ref.get("object_story_id")==p["reference_story"] and
                ref.get("destination")=="MESSENGER" and ref.get("call_to_action_type")=="MESSAGE_PAGE"
                and ref.get("optimization")=="DEGREES_OF_FREEDOM" and "bodies" in ref.get("feed_fields",[]),
                "reference")
        stage="creative_preflight"
        creative_name=slot.ad_name+"_CR"
        existing=c._request("GET","/"+c.ad_account_id+"/adcreatives",params=dict(
            fields="id,name,object_story_id,effective_object_story_id",limit=80))
        for prior in existing["data"]:
            require(prior.get("name")!=creative_name and story not in
                    (prior.get("object_story_id"),prior.get("effective_object_story_id")),"creative_exists")
        checks["variants"]=[]
        try:
            eligibility=c._request("GET","/"+story,params=dict(fields="id,is_published,is_eligible_for_promotion"),
                                   access_token=c.settings.meta_page_access_token or None)
        except MetaApiError:
            eligibility={}
        checks["eligible"]=eligibility.get("is_eligible_for_promotion")
        require(checks["eligible"] is not False and eligibility.get("is_published") is not False,"eligibility")
        def detail(ex):
            if not re.match(r"Meta API loi \(400\):",str(ex)):
                raise ex
            clean=str(ex)[:320]
            if re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}",clean):
                return "invalid"
            return clean
        stage="access"
        def scope_err(exc):
            return re.findall(r"\b(?:sub)?code=\d+",str(exc))[:2] or ["unavailable"]
        try:
            granted=c._request("GET","/me/permissions",params={"limit":100})
            keep={"ads_management","pages_read_engagement","pages_manage_ads","pages_messaging","pages_show_list"}
            checks["scopes"]={v["permission"]:v["status"] for v in granted["data"] if v["permission"] in keep}
        except MetaApiError as exc:
            checks["scope_read"]=scope_err(exc)
        def scrub(e):
            s=str(e)[:350]
            if re.search(r"(?i)https?://|access.token|bearer|[\w-]{36,}|\d{8,}",s):
                return scope_err(e)
            return s
        stage="check_advertising"
        try:
            advertised=c._request("GET","/me/accounts",params=dict(fields="id,tasks",limit=100))
            same=[v for v in advertised["data"] if v.get("id")==page]
            if len(same)==1:
                tasks=same[0].get("tasks") or []
                checks["advertise"]="ADVERTISE" in tasks if tasks else None
            checks["listed"]=bool(same)
        except MetaApiError as exc:
            checks["list_error"]=scope_err(exc)
        for key,node in (("current",story),("collection",p["reference_story"]),("reel",p["comparison"])):
            try:
                node_read=c._request("GET","/"+node,params={"fields":"id,created_time"})
                checks[key+"_via_ads"]=node_read.get("id")==node
            except MetaApiError as exc:
                checks[key+"_via_ads"]=scrub(exc) if key=="current" else scope_err(exc)
            try:
                state=c._request("GET","/"+node,params={"fields":"id,call_to_action,status_type"},
                                   access_token=c.settings.meta_page_access_token or None)
                require(state["id"]==node,stage)
                checks[key+"_cta"]=(state.get("call_to_action") or {}).get("type")
            except MetaApiError as exc:
                checks[key+"_via_page"]=scope_err(exc)
        require("current_cta" in checks and not checks["current_cta"],"post_changed")
        require(checks.get("advertise") is not False and
                checks.get("scopes",{}).get("ads_management")=="granted","access")
        cta={"type":"MESSAGE_PAGE","value":{"app_destination":"MESSENGER"}}
        options=[]
        page_auth=c.settings.meta_page_access_token
        if page_auth:
            try:
                me=c._request("GET","/me",params=dict(fields="id"),access_token=page_auth)
                require(me.get("id")==page,"page")
                a=c._request("GET","/"+c.ad_account_id,params=dict(fields="id,user_tasks"),
                             access_token=page_auth)
                checks["page_can_advertise"]=(a["id"]==c.ad_account_id and "ADVERTISE" in (a.get("user_tasks") or []))
            except MetaApiError as exc:
                checks["page_account_check"]=scope_err(exc)
            if checks.get("page_can_advertise"):
                options.append(("owner_authorized",{"call_to_action":cta}))
        options.append(("messenger_action",{"asset_feed_spec":{
               "optimization_type":"DEGREES_OF_FREEDOM","call_to_actions":[cta],
               "call_to_action_types":["MESSAGE_PAGE"]}}))
        options.append(("messenger_type",{"asset_feed_spec":{
               "optimization_type":"DEGREES_OF_FREEDOM","call_to_action_types":["MESSAGE_PAGE"]}}))
        original_error=c._extract_error_message
        def report(raw):
            try:
                err=json.loads(raw)["error"]
                fields=(err.get("error_data") or {}).get("blame_field_specs") or []
                step["fields"]=[k for field in fields[:5] for k in field if isinstance(k,str)
                                 and re.fullmatch("[a-z_]{1,36}",k)]
                step["transient"]=bool(err.get("is_transient"))
                for k in ("message","error_user_title"):
                    msg=str(err.get(k) or "")[:150]
                    if not re.search(r"(?i)https?://|access.token|bearer|[\w-]{36,}|\d{8,}",msg):
                        step[k]=msg
            except Exception:
                pass
            return original_error(raw)
        c._extract_error_message=report
        path="/"+c.ad_account_id+"/adcreatives"
        for label,config in options:
            live()
            stage="creative_preflight"
            body=dict(name=creative_name,object_story_id=story,page_welcome_message=welcome,**config)
            require_children(c,created["group"],"ads",[])
            auth=page_auth if label=="owner_authorized" else c._get_creative_access_token()
            step={"mode":label}
            checks["variants"].append(step)
            try:
                answer=c._request("POST",path,data=dict(body,execution_options=["validate_only"]),
                    access_token=auth)
            except MetaApiError as exc:
                step["validation"]=detail(exc)
                if not re.search(r"\bcode=100\b",str(exc)) or step.get("transient"):raise
                continue
            if answer.get("id"):
                created["creative"]=answer["id"]
                break
            require(answer.get("success") is True, "no_validation")
            step["validation"]=True
            stage="create_creative"
            live()
            try:
                created["creative"]=c._request("POST",path,data=body,
                            access_token=auth)["id"]
                break
            except MetaApiError as exc:
                step["rejected"]=detail(exc)
                if not re.search(r"\bcode=100\b",str(exc)) or step.get("transient"):raise
        require(created.get("creative"),"creative")
        stage="verify_creative"
        verify_creative()
        stage="verify_group"
        verify_campaign()
        require_children(c,created["campaign"],"adsets",[created["group"]])
        require_children(c,created["group"],"ads",[]) 
        stage="verify_group"
        verify_group()
        stage="validate_ad"
        live()
        params=dict(name=slot.ad_name,adset_id=created["group"],status="PAUSED",
                    creative={"creative_id":created["creative"]},execution_options=["validate_only"])
        pre=c._request("POST","/"+c.ad_account_id+"/ads",data=params)
        require(pre.get("success") is True and not pre.get("id"),"ad_validation")
        require_children(c,created["group"],"ads",[])
        verify_campaign()
        stage="create_ad"
        live()
        created["ad"]=c.create_ad(plan,slot,created["group"],created["creative"],destination_type_override="MESSENGER")
        stage="verify_ad"
        ad=read_node(c,created["ad"],"name,account_id,campaign_id,adset_id,status,creative{id}")
        require(ad["account_id"]==c.settings.meta_ad_account_id and ad["campaign_id"]==created["campaign"]
                and ad["status"]=="PAUSED" and ad["adset_id"]==created["group"] and ad["name"]==p["ad_name"]
                and ad["creative"]["id"]==created["creative"],stage)
        checks["ad"]=ad["status"]
        stage="readback"
        verify_campaign()
        verify_group()
        verify_creative()
        require_children(c,created["campaign"],"adsets",[created["group"]])
        require_children(c,created["group"],"ads",[created["ad"]])
        return dict(verified=True,status="PAUSED",created=created,budget=p["budget"],checks=checks,
                    template=template,observed=int(time.time()))
    except Exception as exc:
        msg=""
        if isinstance(exc,MetaApiError) and re.match(r"Meta API loi \(4\d\d\):", str(exc)):
            clean=str(exc)[:440]
            if not re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}",clean):
                msg=clean
        return dict(verified=False,stage=stage,created=created,checks=checks,problem=reason(exc),message=msg,
                    codes=re.findall(r"\b(?:sub)?code=\d+",str(exc)))





def execute(p):
    if p.get("op")=="album_paused":
        payload=json.dumps(p,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()
        if hashlib.sha256(payload).hexdigest()!="f3e064b9fa4fdf70e8c746aded2be883d041fc21ab68a1ce1632ddf357150d38" or p["expires"]<=time.time():
            raise ValueError("Denied")
        return album_draft(client_for(p),p)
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
