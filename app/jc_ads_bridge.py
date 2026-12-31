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


def switch_existing_album(c, envelope):
    """Narrow, expiring state-only change. No creation and no edits to timing or media."""
    from app.jc_reel_draft import require
    p=json.loads(envelope["fixed"])
    at=p["at"]
    end=at+300
    require(isinstance(at,int) and envelope["expires"]==end and at-960<=time.time()<end,"clock")
    require(c.settings.retry_max==1 and p["budget"]>0,"profile")
    allowed=(p["campaign"],p["group"],p["ad"])
    require(len(set(allowed))==3 and all(re.fullmatch(r"[1-9]\d{5,23}",k) for k in allowed),"identity")
    out=dict(verified=False,stage="before",changes=[],schema="midnight-state-v1")
    def checked():
        data=check_identity(c)
        acct=data["account"]
        require(acct["account_status"]==1 and acct["timezone_name"]=="Asia/Ho_Chi_Minh","account")
        fields=("id,account_id,name,objective,status,effective_status,daily_budget,lifetime_budget,stop_time,"
                "adsets.limit(2){id,campaign_id,status,effective_status,start_time,end_time,daily_budget,lifetime_budget,"
                "targeting,destination_type,optimization_goal,attribution_spec,promoted_object},"
                "ads.limit(2){id,name,adset_id,campaign_id,status,effective_status,creative{id,account_id,"
                "object_story_id,effective_object_story_id,page_welcome_message,call_to_action_type}}")
        camp=c._request("GET","/"+p["campaign"],params={"fields":fields})
        require(camp["id"]==p["campaign"] and camp["account_id"]==envelope["account"]
            and camp["name"]==p["name"] and camp["objective"]=="OUTCOME_ENGAGEMENT"
            and int(camp["daily_budget"])==p["budget"] and not int(camp.get("lifetime_budget") or 0)
            and not camp.get("stop_time"),"campaign")
        for edge in ("adsets","ads"):
            require(len(camp[edge]["data"])==1 and not camp[edge].get("paging",{}).get("next"),"children")
        g=camp["adsets"]["data"][0]
        a=camp["ads"]["data"][0]
        cr=a["creative"]
        require(g["id"]==a["adset_id"]==p["group"] and a["id"]==p["ad"] and
            a["campaign_id"]==g["campaign_id"]==p["campaign"] and a["name"]==p["ad_name"],"links")
        require(g["destination_type"]=="MESSENGER" and g["promoted_object"]["page_id"]==envelope["page"]
            and g["optimization_goal"]=="MESSAGING_PURCHASE_CONVERSION"
            and g["attribution_spec"]==[dict(event_type="CLICK_THROUGH",window_days=1)]
            and int(datetime.fromisoformat(g["start_time"]).timestamp())==p["start"] and not g.get("end_time")
            and not int(g.get("daily_budget") or 0) and not int(g.get("lifetime_budget") or 0),"settings")
        t=g["targeting"]
        require(t.get("age_min")==25 and t.get("age_max")==65 and t.get("age_range")==[35,54]
            and t.get("genders")==[2] and t.get("geo_locations",{}).get("countries")==["TH"]
            and t.get("targeting_automation",{}).get("advantage_audience")==1 and
            t.get("publisher_platforms")==["facebook"] and t.get("facebook_positions")==["feed"] and
            not any(t.get(k) for k in ("interests","flexible_spec","custom_audiences","excluded_custom_audiences","behaviors")),"target")
        require(cr["account_id"]==envelope["account"] and cr["id"]==p["creative"] and
                cr["object_story_id"]==cr["effective_object_story_id"]==p["story"] and
                cr["call_to_action_type"]=="MESSAGE_PAGE","original")
        greeting=greeting_check(cr.get("page_welcome_message"))
        require(greeting.get("digest")==p["approved_greeting"] and
            greeting.get("reminder_disabled") is True and greeting.get("template_id_match") is True,"greeting")
        return dict(budget=int(camp["daily_budget"]),status=[i["status"] for i in (camp,g,a)],
                    effective=[i["effective_status"] for i in (camp,g,a)],greeting=True,original=True,
                    observed=int(time.time()))
    def check_review(s):
        require(not set(s["effective"]).intersection({"DISAPPROVED","WITH_ISSUES","ARCHIVED","DELETED"}),"review")
    def wait_until(t):
        delay=t-time.time()
        if delay>0: time.sleep(delay)
    def enable(identifier):
        require(at<=time.time()<end and identifier in allowed and
                identifier==allowed[2-len(out["changes"])],"boundary")
        result=c._request("POST","/"+identifier,data={"status":"ACTIVE"})
        require(result.get("success") is True,"status")
        out["changes"].append(dict(level=("ad","group","campaign")[len(out["changes"])],at=time.time()))
    def reread(label,status):
        for delay in (0,2,4,6):
            if delay:time.sleep(delay)
            current=checked()
            out[label]=current
            check_review(current)
            if current["status"]==status:return
        raise ValueError("readback")
    try:
        wait_until(at-20)
        before=out["before"]=checked()
        check_review(before)
        require(before["status"]==["PAUSED"]*3,"already_changed")
        post=c._request("GET","/"+p["story"],params={"fields":"id,is_published,attachments{media_type}"},
                access_token=c.settings.meta_page_access_token or None)
        require(post.get("id")==p["story"] and post.get("is_published") is not False
                and post["attachments"]["data"][0]["media_type"]=="album","album")
        out["stage"]="children"
        wait_until(at)
        enable(p["ad"])
        enable(p["group"])
        out["stage"]="confirm_children"
        reread("children",["PAUSED","ACTIVE","ACTIVE"])
        out["stage"]="campaign"
        enable(p["campaign"])
        out["stage"]="readback"
        time.sleep(5)
        reread("after",["ACTIVE"]*3)
        if any(x=="IN_PROCESS" for x in out["after"]["effective"]):
            time.sleep(20)
            reread("after",["ACTIVE"]*3)
        out.update(verified=True,stage="complete")
    except Exception as exc:
        out.update(problem=reason(exc),codes=re.findall(r"\b(?:sub)?code=\d+",str(exc)))
        if isinstance(exc,ValueError) and re.fullmatch("[a-z_]{1,40}",str(exc)):out["failure"]=str(exc)
    return out




def execute(p):
    if p.get("op")=="verified_album_switch":
        blob=json.dumps(p,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()
        if hashlib.sha256(blob).hexdigest()!="4f75012e8f626fa227b8b6fb860fa9a94a97c32e4fece7b99a6ac5bb19d53826" or time.time()>=p["expires"]:
            raise ValueError("Denied")
        return switch_existing_album(client_for(p),p)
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
