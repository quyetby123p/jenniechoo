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


def web_seal(p):
    return hashlib.sha256(json.dumps(p, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def web_sample(c, p):
    from app.jc_reel_draft import require, read_node
    a = c.settings.meta_ad_account_id
    page = c.settings.meta_page_id
    require(check_identity(c)["account"]["account_status"] == 1, "account")
    ad = read_node(c, p["reference"], "account_id,adset_id,campaign_id,status,name,creative{id}")
    require(ad["account_id"] == a and ad["campaign_id"] == p["campaign"]
            and ad["adset_id"] == p["group"] and "|SKU:" + p["sku"] + "|" in ad["name"], "reference")
    group = read_node(c, p["group"], "account_id,campaign_id,optimization_goal,destination_type,"
                      "promoted_object,attribution_spec,targeting")
    pixel = os.environ["META_PIXEL_ID"].strip()
    require(group["account_id"] == a and group["campaign_id"] == p["campaign"] and
            group["optimization_goal"] == "OFFSITE_CONVERSIONS" and
            group["destination_type"] in ("WEBSITE", "UNDEFINED") and
            group["promoted_object"]["custom_event_type"] == "PURCHASE" and
            group["promoted_object"]["pixel_id"] == pixel, "pixel")
    cr = read_node(c, ad["creative"]["id"], "account_id,body,title,video_id,object_story_spec,"
                   "asset_feed_spec,effective_object_story_id")
    spec = cr.get("object_story_spec") or {}
    story = cr.get("effective_object_story_id") or ""
    require(cr["account_id"] == a and (spec.get("page_id") == page or story.startswith(page + "_")), "page")
    v = spec.get("video_data") or {}
    bodies = [v.get("message"), cr.get("body")]
    bodies += [t.get("text") for t in (cr.get("asset_feed_spec") or {}).get("bodies", [])]
    meta = dict(original=ad["id"], name=ad["name"], creative=cr["id"],
                video=v.get("video_id") or cr.get("video_id"), bodies=list(dict.fromkeys(x for x in bodies if x)),
                title=v.get("title") or cr.get("title"), cta=v.get("call_to_action"),
                audience=audience_summary(group["targeting"]), windows=group["attribution_spec"])
    return meta, group


def web_media(p):
    from app.telegram_bot import TelegramAdsBot
    reader = object.__new__(TelegramAdsBot)
    reader.settings = SimpleNamespace(web_media_max_bytes=p["size"])
    data, kind, _ = reader._download_web_media_url("https://drive.google.com/file/d/" + p["file"] + "/view")
    if kind != "video" or len(data) != p["size"] or data[4:8] != b"ftyp":
        raise ValueError("source")
    return data


def web_breakdown(c, days):
    date = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).date()
    groups = {g["id"] for g in list_edge(c, "adsets", "id,promoted_object,optimization_goal,destination_type")
              if g.get("destination_type") in ("WEBSITE", "UNDEFINED")
              and g.get("optimization_goal") in ("OFFSITE_CONVERSIONS", "VALUE")
              and (g.get("promoted_object") or {}).get("pixel_id") == os.environ["META_PIXEL_ID"].strip()
              and g["promoted_object"].get("custom_event_type") == "PURCHASE"}
    hist = []
    for end in (date - timedelta(days=1), date - timedelta(days=days + 1)):
        period = {"since": str(end - timedelta(days=days-1)), "until": str(end)}
        sample = dict(period=period)
        hist.append(sample)
        for dim in ("age", "publisher_platform,platform_position", ""):
            parts = dim.split(",") if dim else []
            label = "placement" if len(parts) == 2 else dim or "base"
            opts = {"breakdowns": dim} if dim else {}
            lines = []
            try:
                for row in list_edge(c, "insights", "adset_id,spend,actions", level="adset",
                                     time_range=json.dumps(period), use_unified_attribution_setting="true", **opts):
                    gid = row["adset_id"]
                    if gid not in groups:
                        continue
                    if row["date_start"] != period["since"] or row["date_stop"] != period["until"]:
                        raise ValueError("period")
                    act = {v["action_type"]: v["value"] for v in row.get("actions", [])}
                    lines.append([gid, *(row.get(k) for k in parts), row["spend"],
                                  act.get("offsite_conversion.fb_pixel_add_to_cart"),
                                  act.get("offsite_conversion.fb_pixel_purchase")])
                sample[label] = lines
            except Exception as exc:
                sample[label + "_error"] = reason(exc)
    return hist


def web_reference(c, p):
    result = {}
    try:
        result["ad"] = web_sample(c, p)[0]
    except Exception as exc:
        result["ad_error"] = reason(exc)
    try:
        result["media"] = hashlib.sha256(web_media(p)).hexdigest()
    except Exception as exc:
        result["media_error"] = reason(exc)
    try:
        result["periods"] = web_breakdown(c, p["days"])
    except Exception as exc:
        result["period_error"] = reason(exc)
    return result


def web_video_ready(c, video):
    from app.jc_reel_draft import read_node
    for i in range(45):
        record = read_node(c, video, "status")
        status = (record.get("status") or {}).get("video_status")
        if status == "ready":
            return
        if status == "error":
            raise ValueError("processing")
        time.sleep(4)
    raise TimeoutError("processing")


def web_verify_group(c, node, campaign, target, windows):
    from app.jc_reel_draft import read_node, require
    group = read_node(c, node, "account_id,status,name,campaign_id,optimization_goal,"
                     "promoted_object,destination_type,targeting,attribution_spec")
    require(group["account_id"] == c.settings.meta_ad_account_id and group["status"] == "PAUSED"
            and group["campaign_id"] == campaign and group["optimization_goal"] == "OFFSITE_CONVERSIONS"
            and group["destination_type"] in ("UNDEFINED", "WEBSITE")
            and group["promoted_object"]["pixel_id"] == c.settings.meta_pixel_id
            and group["promoted_object"]["custom_event_type"] == "PURCHASE", "group")
    actual = group["targeting"]
    require(actual["geo_locations"]["countries"] == ["TH"] and
            actual["targeting_automation"]["advantage_audience"] == 1 and
            all(actual.get(k) == target[k] for k in ("age_min", "age_range", "genders", "age_max",
                                                      "publisher_platforms", "facebook_positions")), "target")
    def attribution(rows):
        return {(r["event_type"], int(r["window_days"])) for r in rows}
    require(attribution(group["attribution_spec"]) == attribution(windows), "windows")
    return audience_summary(actual)


def paused_web(c, p):
    from app.jc_reel_draft import read_node, require, require_children
    from app.campaign_planner import _campaign_name
    from app.telegram_bot import TelegramAdsBot
    created, result = {}, {"verified": False}
    stage = "source"
    try:
        require(p["status"] == "PAUSED" and p["destination"] == "WEBSITE"
                and p["placement"] == "facebook_feed" and type(p["budget"]) is int and p["budget"] > 0
                and p["minimum"] <= p["low"] < p["high"] <= 65 and 18 <= p["minimum"] <= 25, stage)
        prior, source = web_sample(c, p)
        account, page = c.settings.meta_ad_account_id, c.settings.meta_page_id
        require(prior["creative"] == p["control"] and prior["video"] and len(prior["bodies"]) == 1, stage)
        old = prior["bodies"][0]
        footer = old[old.index("— Instagram:"):]
        require(p["caption"].endswith(footer) and "#" + p["sku"] in p["caption"]
                and prior["title"] == p["title"] and prior["cta"]["type"] == "SHOP_NOW"
                and p["url"].startswith(prior["cta"]["value"]["link"]), "caption")
        stage = "identity"
        c.settings.meta_pixel_id = os.environ["META_PIXEL_ID"].strip()
        c.settings.meta_thailand_beneficiary_id = os.getenv("META_THAILAND_UNIVERSAL_BENEFICIARY_ID", "").strip()
        c.settings.meta_thailand_payer_id = os.getenv("META_THAILAND_UNIVERSAL_PAYER_ID", "").strip()
        c.settings.meta_instagram_user_id = os.getenv("META_INSTAGRAM_USER_ID", "").strip()
        c.ensure_ads_token_can_access_page()
        require(c.ensure_pixel_can_access()["id"] == c.settings.meta_pixel_id, stage)
        stage = "plan"
        t = source["targeting"]
        require(t["geo_locations"]["countries"] == ["TH"] and t["genders"] == [2]
                and t["targeting_automation"]["advantage_audience"] == 1
                and not prior["audience"]["interests"], stage)
        target = dict(geo_locations={"countries": ["TH"]}, age_min=p["minimum"], age_max=65,
                      age_range=[p["low"], p["high"]], genders=t["genders"],
                      targeting_automation={"advantage_audience": 1},
                      publisher_platforms=["facebook"], facebook_positions=["feed"])
        windows = source["attribution_spec"]
        campaign = _campaign_name(p["sku"], {}, variant_suffix="|Web|" + p["label"] + "|Codex")
        name = campaign.split("|" + p["sku"] + "|")[0] + "|SKU:" + p["sku"] + "|MED:Video|" + p["label"] + "|" + p["owner"]
        slot = SimpleNamespace(label=p["label"], ad_name=name, adset_name=campaign+" - Facebook Feed")
        overrides = dict(targeting=target, destination_type=source["destination_type"], attribution_spec=windows)
        plan = SimpleNamespace(campaign_name=campaign, budget_daily_vnd=p["budget"], objective="OUTCOME_SALES",
                    media_kind="video", cta_type="SHOP_NOW", destination_url=p["url"],
                    caption=p["caption"], headline=p["title"],
                    raw=dict(customer_lifecycle_strategy="ALL_AUDIENCES", adset_payload_overrides=overrides))
        c._apply_regional_regulation_requirements(overrides)
        stage = "duplicate"
        require(not any(r.get("name") == campaign for r in list_edge(c, "campaigns", "id,name")), stage)
        require(not any(r.get("name") == name for r in list_edge(c, "ads", "id,name")), stage)
        require(not duplicates(c, p["reel"], ""), stage)
        stage = "media"
        data = web_media(p)
        require(hashlib.sha256(data).hexdigest() == p["media"], stage)
        reader = object.__new__(TelegramAdsBot)
        thumb = reader._download_web_video_thumbnail("https://drive.google.com/file/d/" + p["file"] + "/view")
        require(thumb, "image")
        require(time.time() < p["expires"], "expired")
        stage = "upload"
        created["video"] = c.upload_video_asset(data, p["sku"] + "-" + p["label"] + ".mp4")
        require(created["video"] != prior["video"], "video")
        stage = "process"
        web_video_ready(c, created["video"])
        stage = "cover"
        created["cover"] = c.upload_image_asset(thumb, "cover.jpg")
        stage = "creative"
        created["creative"] = c.create_web_ad_creative(plan, slot, created["video"],
                                                       thumbnail_image_hash=created["cover"])
        stage = "read_creative"
        def verify_creative():
            cr = read_node(c, created["creative"], "account_id,object_story_spec,body,title,video_id")
            spec = cr["object_story_spec"]
            v = spec["video_data"]
            cta = v["call_to_action"]
            require(cr["account_id"] == account and spec["page_id"] == page
                    and v["video_id"] == created["video"] and cta["type"] == plan.cta_type
                    and cta["value"]["link"] == plan.destination_url
                    and (v.get("message") or cr.get("body")) == p["caption"]
                    and (v.get("title") or cr.get("title")) == plan.headline, "creative")
        verify_creative()
        stage = "campaign"
        require(time.time() < p["expires"], "expired")
        created["campaign"] = c.create_campaign(plan)
        def verify_campaign():
            saved = read_node(c, created["campaign"], "account_id,name,status,daily_budget,objective")
            require(saved["account_id"] == account and saved["status"] == "PAUSED"
                    and int(saved["daily_budget"]) == p["budget"] and saved["objective"] == plan.objective
                    and saved["name"] == campaign, "campaign")
        verify_campaign()
        stage = "group"
        created["group"] = c.create_web_adset(plan, created["campaign"], slot)
        stage = "check_group"
        result["audience"] = web_verify_group(c, created["group"], created["campaign"], target, windows)
        stage = "ad"
        created["ad"] = c.create_web_ad(plan, slot, created["group"], created["creative"])
        stage = "verify"
        ad = read_node(c, created["ad"], "account_id,campaign_id,adset_id,status,name,creative{id}")
        require(ad["account_id"] == account and ad["campaign_id"] == created["campaign"]
                and ad["adset_id"] == created["group"] and ad["status"] == "PAUSED"
                and ad["creative"]["id"] == created["creative"] and ad["name"] == name, stage)
        require_children(c, created["campaign"], "adsets", [created["group"]])
        require_children(c, created["group"], "ads", [created["ad"]])
        verify_campaign()
        verify_creative()
        result.update(verified=True, status="PAUSED", budget=p["budget"], campaign_name=campaign,
                      ad_name=name, link=plan.destination_url, caption=plan.caption, windows=windows)
    except Exception as exc:
        result.update(stage=stage, error=reason(exc))
        if type(exc) is ValueError and re.fullmatch("[a-z_]{2,30}", str(exc)):
            result["check"] = str(exc)
        if isinstance(exc, MetaApiError) and re.match(r"Meta API loi.*?\(4\d\d\):", str(exc)):
            msg = str(exc)[:380]
            if not re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}", msg):
                result["problem"] = msg
    return dict(result, created=created)


def execute(p):
    if (not re.fullmatch(r"[1-9]\d{5,23}", p["reel"]) or type(p["days"]) is not int
            or not 1 <= p["days"] <= 45):
        raise ValueError("Request")
    if p["op"] == "web_once":
        if web_seal(p) != "b3f2091dfc6090d92d620c3aede14b01cd5871f74366fa759a9b68272361547a" or p["expires"] < time.time():
            raise ValueError("scope")
        return paused_web(client_for(p), p)
    if p["op"] == "inspect" and p.get("view") == "web_reference":
        if web_seal(p) != "606e3ab25329b9f2d7e06faad81121b5ec43383bc2eb6d5a3bc28b60113bde8a" or p["expires"] < time.time():
            raise ValueError("scope")
        return web_reference(client_for(p), p)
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
