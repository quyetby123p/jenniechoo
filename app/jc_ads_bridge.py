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


def limited_job(c, p):
    """Authenticated, expiring requests. All write parameters must match the preapproved body."""
    import base64
    from app.jc_reel_draft import read_node, require, require_children
    from app.campaign_planner import _campaign_name

    out = {"verified": False, "changes": [], "created": {}}
    made = out["created"]
    step = "identity"
    account = p["account"]

    def live():
        require(time.time() < p["expires"], "expired")

    def read(node, fields):
        obj = read_node(c, node, "account_id," + fields)
        require(obj["account_id"] == account, "account")
        return obj

    def ack(node, desired):
        for _ in range(5):
            time.sleep(2)
            obj = read(node, "status,effective_status")
            if obj["status"] == desired:
                return obj
        raise ValueError("state")

    def status(node, desired):
        live()
        if desired == "PAUSED":
            require(p["kind"] == "pause" and node == p["ad"], "scope")
        else:
            require(p["kind"] == "test" and desired == "ACTIVE"
                    and node in [made[k] for k in ("ad", "group", "campaign")], "scope")
        c.update_status(node, desired)
        out["changes"].append(node)
        return ack(node, desired)

    def prior():
        ad = read(p["ad"], "name,status,effective_status,campaign_id,adset_id,creative{id}")
        group = read(p["group"], "status,effective_status,campaign_id,optimization_goal,promoted_object")
        camp = read(p["campaign"], "status,effective_status,objective,daily_budget")
        require(group["campaign_id"] == ad["campaign_id"] == camp["id"]
                and ad["adset_id"] == group["id"], "lineage")
        return {"ad": ad, "group": group, "campaign": camp}

    def single_pause():
        before = prior()
        out["before"] = before
        a, g, b = (before[k] for k in ("ad", "group", "campaign"))
        require(a["name"] == p["expected"] and int(b["daily_budget"]) == p["prior"]
                and b["objective"] == "OUTCOME_SALES" and g["optimization_goal"] == "OFFSITE_CONVERSIONS"
                and g["promoted_object"]["pixel_id"] == p["pixel"]
                and g["promoted_object"]["custom_event_type"] == "PURCHASE", "prior")
        if a["status"] == "PAUSED":
            out.update(verified=True, after=before)
            return
        require(all(r["status"] == r["effective_status"] == "ACTIVE" for r in (a, g, b)), "state")
        require(str(datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()) == p["until"], "date")
        dates = dict(since=p["since"], until=p["until"])
        res = c._request("GET", "/" + a["id"] + "/insights",
                params=dict(fields="ad_id,spend,actions", level="ad", time_range=json.dumps(dates),
                            use_unified_attribution_setting="true"))
        require(len(res["data"]) == 1 and not res.get("paging", {}).get("next"), "report")
        row = res["data"][0]
        require(row["ad_id"] == a["id"] and row["date_start"] == dates["since"]
                and row["date_stop"] == dates["until"] and float(row["spend"]) > 0
                and row.get("actions") and not any(e["action_type"] == "offsite_conversion.fb_pixel_purchase"
                and float(e["value"]) > 0 for e in row["actions"]), "purchase_check")
        require(prior() == before, "changed")
        status(a["id"], "PAUSED")
        after = prior()
        out["after"] = after
        require(after["ad"]["status"] == "PAUSED" and after["ad"]["creative"] == a["creative"]
                and after["group"] == g and after["campaign"] == b, "readback")
        out["verified"] = True

    try:
        live()
        identity = check_identity(c)
        require(identity["account"]["account_status"] == 1 and
                identity["account"]["timezone_name"] == "Asia/Ho_Chi_Minh", "profile")
        if p["kind"] == "pause":
            step = "pause"
            single_pause()
            return out
        step = "plan"
        t = json.loads(p["plan"])
        require(t["hours"] == 48 and t["budget"] > 0 and t["cap"] == t["budget"] * 2
                and t["objective"] == "OUTCOME_SALES" and t["status"] == "PAUSED"
                and t["country"] == "TH" and t["event"] == "PURCHASE" and t["destination"] == "WEBSITE"
                and t["placement"] == "facebook_feed" and t["cta"] == "SHOP_NOW"
                and t["url"].startswith("https://") and "#" + t["sku"] in t["caption"], "plan")
        name = _campaign_name(t["sku"], {}, variant_suffix="|Web|" + t["label"] + "|Codex")
        adname = (name.split("|" + t["sku"] + "|")[0] + "|SKU:" + t["sku"]
                  + "|MED:Carousel|" + t["label"] + "|" + t["owner"])
        slot = SimpleNamespace(label=t["label"], ad_name=adname, adset_name=name + " - Facebook Feed")
        def matches(edge):
            return [x for x in list_edge(c, edge, "id,name,status,effective_status")
                    if t["sku"].upper() in x["name"].upper() and x["status"] not in ("ARCHIVED", "DELETED")]
        def campaign():
            return read(made["campaign"], "name,status,effective_status,objective,daily_budget,spend_cap")
        def group():
            return read(made["group"], "name,status,effective_status,campaign_id,promoted_object,"
                        "targeting,optimization_goal,destination_type,start_time,end_time,attribution_spec")
        def ad():
            return read(made["ad"], "name,status,effective_status,campaign_id,adset_id,creative{id}")
        def creative():
            cr = read(made["creative"], "object_story_spec")
            spec = cr["object_story_spec"]
            data = spec["link_data"]
            cards = data["child_attachments"]
            require(spec["page_id"] == p["page"] and data["message"] == t["caption"] and data["link"] == t["url"]
                    and len(cards) == 3 and [x["name"] for x in cards] == t["titles"]
                    and all(x["link"] == t["url"] and x["call_to_action"]["type"] == "SHOP_NOW"
                            for x in cards), "content")
            photos = [x.get("image_hash") for x in cards]
            require(all(photos) and len(set(photos)) == 3 and
                    ("images" not in made or photos == made["images"]), "images")
            return dict(id=cr["id"], page=spec["page_id"], url=data["link"],
                        caption=data["message"], hashes=photos)
        def stamp(value):
            return int(datetime.fromisoformat(value).timestamp())
        def check_campaign(state):
            raw = campaign()
            require(raw["name"] == name and raw["status"] == state and raw["objective"] == t["objective"]
                    and int(raw["daily_budget"]) == t["budget"] and int(raw.get("spend_cap") or 0) == t["cap"], "cap")
            return raw
        def check_group(state):
            obj = group()
            tr = obj["targeting"]
            require(obj["name"] == slot.adset_name and obj["status"] == state
                    and obj["campaign_id"] == made["campaign"]
                    and obj["optimization_goal"] == "OFFSITE_CONVERSIONS"
                    and obj["destination_type"] in ("WEBSITE", "UNDEFINED")
                    and obj["promoted_object"]["pixel_id"] == p["pixel"]
                    and obj["promoted_object"]["custom_event_type"] == "PURCHASE", "goal")
            require(tr["age_min"] == t["low"] and tr["age_max"] == t["high"] and tr["genders"] == [t["gender"]]
                    and tr["geo_locations"]["countries"] == ["TH"] and tr["publisher_platforms"] == ["facebook"]
                    and tr["facebook_positions"] == ["feed"] and not tr.get("flexible_spec")
                    and not tr.get("targeting_automation", {}).get("advantage_audience"), "audience")
            require(stamp(obj["end_time"]) - stamp(obj["start_time"]) == 48*3600
                    and ("start" not in made or stamp(obj["start_time"]) == made["start"]), "duration")
            return obj
        def check_ad(state):
            a = ad()
            require(a["name"] == adname and a["status"] == state and a["campaign_id"] == made["campaign"]
                    and a["adset_id"] == made["group"] and a["creative"]["id"] == made["creative"], "ad")
            return a
        def tree():
            require_children(c, made["campaign"], "adsets", [made["group"]])
            require_children(c, made["group"], "ads", [made["ad"]])
        def report():
            out.update(campaign=campaign(), group=group(), ad=ad())
            out["creative"] = creative()
            tree()
            check_campaign("ACTIVE")
            check_group("ACTIVE")
            check_ad("ACTIVE")
            out.update(verified=True, checked=int(time.time()))
        step = "inventory"
        if p["kind"] == "observe":
            out["prior"] = prior()
            out["found"] = {k:matches(k) for k in ("campaigns","adsets","ads")}
            for k, edge, label in (("campaign","campaigns",name),("group","adsets",slot.adset_name),("ad","ads",adname)):
                rows = [r for r in out["found"][edge] if r["name"] == label]
                if len(rows) != 1:
                    return out
                made[k] = rows[0]["id"]
                out[k] = {"campaign":campaign,"group":group,"ad":ad}[k]()
            made["creative"] = out["ad"]["creative"]["id"]
            report()
            return out
        require(p["kind"] == "test" and not matches("campaigns") and not matches("ads"), "duplicate")
        step = "identity"
        c.settings.meta_pixel_id = os.environ["META_PIXEL_ID"].strip()
        c.settings.meta_thailand_beneficiary_id = os.getenv("META_THAILAND_UNIVERSAL_BENEFICIARY_ID", "").strip()
        c.settings.meta_thailand_payer_id = os.getenv("META_THAILAND_UNIVERSAL_PAYER_ID", "").strip()
        require(c.settings.meta_pixel_id == p["pixel"], "pixel")
        c.ensure_ads_token_can_access_page()
        require(c.ensure_pixel_can_access()["id"] == p["pixel"], "pixel")
        step = "photos"
        pixels = [base64.b64decode(data,validate=True) for data in p["photos"]]
        require(len(set(pixels)) == 3 and all(x.startswith(b"\xff\xd8") and x.endswith(b"\xff\xd9") for x in pixels), "photos")
        live()
        made["images"] = []
        for i, data in enumerate(pixels):
            made["images"].append(c.upload_image_asset(data, "item" + str(i) + ".jpg"))
        require(len(set(made["images"])) == 3, "images")
        step = "creative"
        cards = [dict(link=t["url"], image_hash=h, name=title,
                      call_to_action=dict(type="SHOP_NOW", value={"link": t["url"]}))
                 for h, title in zip(made["images"], t["titles"])]
        story = dict(page_id=p["page"],link_data=dict(link=t["url"], message=t["caption"],
                     child_attachments=cards, multi_share_end_card=False, multi_share_optimized=False))
        live()
        made["creative"] = c._request("POST","/"+c.ad_account_id+"/adcreatives",
            data=dict(name=adname+"_CR",object_story_spec=story,contextual_multi_ads={"enroll_status":"OPT_OUT"}))["id"]
        step = "read_creative"
        out["creative"] = creative()
        target = dict(geo_locations={"countries":["TH"]},age_min=t["low"],age_max=t["high"],genders=[t["gender"]],
                      targeting_automation={"advantage_audience":0},publisher_platforms=["facebook"],facebook_positions=["feed"])
        overrides = dict(targeting=target,attribution_spec=[dict(event_type="CLICK_THROUGH",window_days=7),
                                                          dict(event_type="VIEW_THROUGH",window_days=1)])
        plan = SimpleNamespace(campaign_name=name, budget_daily_vnd=t["budget"], objective=t["objective"],
             raw=dict(customer_lifecycle_strategy="ALL_AUDIENCES", campaign_payload_overrides={"spend_cap":t["cap"]},
                      adset_payload_overrides=overrides))
        step = "campaign"
        live()
        require(not matches("campaigns"), "duplicate")
        made["campaign"] = c.create_campaign(plan)
        out["campaign"] = check_campaign("PAUSED")
        step = "group"
        live()
        made["start"] = int(time.time())+180
        overrides.update(start_time=made["start"],end_time=made["start"]+48*3600)
        made["group"] = c.create_web_adset(plan, made["campaign"], slot)
        out["group"] = group()
        check_group("PAUSED")
        step = "ad"
        live()
        made["ad"] = c.create_web_ad(plan, slot, made["group"], made["creative"])
        step = "validate"
        tree()
        check_campaign("PAUSED")
        check_group("PAUSED")
        check_ad("PAUSED")
        creative()
        require(time.time() < made["start"], "start")
        step = "enable_ad"
        status(made["ad"],"ACTIVE")
        step = "enable_group"
        status(made["group"],"ACTIVE")
        step = "enable_campaign"
        tree()
        check_ad("ACTIVE")
        check_group("ACTIVE")
        check_campaign("PAUSED")
        creative()
        require(time.time() < made["start"], "start")
        status(made["campaign"],"ACTIVE")
        step = "readback"
        report()
    except Exception as exc:
        out.update(stage=step, error=reason(exc))
        if type(exc) is ValueError and re.fullmatch("[a-z_]{2,30}",str(exc)):
            out["check"] = str(exc)
        if isinstance(exc, MetaApiError):
            out["codes"] = re.findall(r"(?:sub)?code=\d+",str(exc))
            if re.match(r"Meta API loi.*?\(4\d\d\):",str(exc)) and not re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}",str(exc)):
                out["problem"] = str(exc)[:360]
    return out


def execute(p):
    if p.get("op") == "limited_ads":
        allowed = {
            "56722266d6b64d327c97c99f224162ed2178f07d9b956c2e8284b7e7dc854575",
            "19890c0fdb5db24a06f3c539b76a369916e3e5c6f76ea64244d083fca7c15352",
            "46d83200998903651df869dbd62678e97d75e9c74964926bc7f7e908f4039853",
        }
        payload = json.dumps(p, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        if hashlib.sha256(payload).hexdigest() not in allowed or time.time() >= p["expires"]:
            raise ValueError("Denied")
        return limited_job(client_for(p), p)
    if (not re.fullmatch(r"[1-9]\d{5,23}", p["reel"]) or type(p["days"]) is not int
            or not 1 <= p["days"] <= 45):
        raise ValueError("Request")
    if p["op"] == "inspect":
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
