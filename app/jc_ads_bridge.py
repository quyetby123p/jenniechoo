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


# Never return preview HTML, signed iframe URLs or customer text to the caller.
_FEEDS = ("MOBILE_FEED_STANDARD", "DESKTOP_FEED_STANDARD")
_BUTTON_NAMES = {"send message", "send a message", "gửi tin nhắn", "ส่งข้อความ"}


def _preview_controls(html):
    """Only inspect actionable elements. Ignore captions, scripts and hidden markup."""
    from html.parser import HTMLParser

    class Preview(HTMLParser):
        def __init__(self):
            super().__init__()
            self.frames, self.stack, self.controls = [], [], []

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            style = re.sub(r"\s+", "", a.get("style") or "").lower()
            hidden = (tag in {"script", "template", "noscript", "style", "head"} or
                      "disabled" in a or "hidden" in a or a.get("aria-hidden") == "true" or
                      a.get("aria-disabled") == "true" or "display:none" in style or
                      "visibility:hidden" in style or bool(self.stack and self.stack[-1][1]))
            control = None
            if not hidden:
                if tag == "iframe" and a.get("src"):
                    self.frames.append(a["src"])
                if (tag == "button" or a.get("role") == "button" or
                        (tag == "a" and a.get("href")) or
                        (tag == "input" and a.get("type") in ("button", "submit"))):
                    control = [a.get("aria-label") or a.get("value") or "", []]
                    self.controls.append(control)
            if tag not in {"area","base","br","col","embed","hr","img","input","link",
                           "meta","param","source","track","wbr"}:
                if len(self.stack) >= 256:
                    raise ValueError("Preview depth")
                self.stack.append((tag, hidden, control))

        def handle_endtag(self, tag):
            for i in range(len(self.stack)-1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break

        def handle_data(self, data):
            for _, hidden, control in reversed(self.stack):
                if hidden:
                    return
                if control is not None:
                    control[1].append(data)
                    return

    doc = Preview()
    doc.feed(html)
    doc.close()
    if doc.frames:
        return "frame", doc.frames
    for label, chunks in doc.controls:
        text = label or " ".join(chunks)
        if " ".join(text.casefold().split()) in _BUTTON_NAMES:
            return "send_message", []
    return ("not_confirmed" if doc.controls else "unreadable"), doc.frames


def _preview_markup(html):
    # A noninteractive label or script is evidence of an incomplete render, never a button.
    state, frames = _preview_controls(html)
    if state == "unreadable":
        if re.search(r"(?i)<(?:script|noscript)\b", html):
            state = "script_only"
        if re.search(r"(?i)>\s*(?:send message|gửi tin nhắn|ส่งข้อความ)\s*<", html):
            state = "label_only"
    return state, frames


def _feed_button(c, ad, placement, fallback=False):
    from urllib.parse import urlsplit
    limit = 2000000
    params = {"ad_format": placement, "locale": "en_US", "fields": "body"}
    if fallback:
        params["render_type"] = "FALLBACK"
    rows = c._request("GET", "/" + ad + "/previews", params=params)
    if len(rows.get("data") or []) != 1 or rows.get("paging", {}).get("next"):
        return "unavailable"
    html = rows["data"][0].get("body") or ""
    if len(html) > limit:
        return "unreadable"
    state, frames = _preview_markup(html)
    if not frames:
        return state
    if len(frames) != 1:
        return "ambiguous"
    url = frames[0]
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in ("www.facebook.com", "business.facebook.com")
            or parts.path != "/ads/api/preview_iframe.php" or not parts.query):
        return "unsupported_frame"
    # This is the read-only iframe issued by the Marketing API. Never forward credentials.
    with requests.get(url, allow_redirects=False, stream=True, timeout=(4, 10)) as resp:
        if resp.status_code != 200 or "text/html" not in resp.headers.get("Content-Type", "").lower():
            return "unavailable"
        buf = bytearray()
        for chunk in resp.iter_content(32768):
            if len(buf) + len(chunk) > limit:
                return "unreadable"
            buf.extend(chunk)
    inner, _ = _preview_markup(buf.decode("utf-8", "replace"))
    return inner


def feed_buttons(c, ad):
    if not isinstance(ad, str) or not re.fullmatch(r"[1-9]\d{4,24}", ad):
        raise ValueError("Ad")
    results, secondary = {}, {}
    for placement in _FEEDS:
        try:
            results[placement] = _feed_button(c, ad, placement)
        except Exception as exc:
            results[placement] = reason(exc)
        if results[placement] in ("script_only", "unreadable", "label_only"):
            try:
                secondary[placement] = _feed_button(c, ad, placement, fallback=True)
            except Exception as exc:
                secondary[placement] = reason(exc)
    return {"formats": results, "fallback": secondary,
            "confirmed": all(results[k] == "send_message" or secondary.get(k) == "send_message"
                             for k in _FEEDS)}


def message_button(c, p):
    """Check only an account-owned Messenger ad tied to the specified Page story."""
    from app.jc_reel_draft import read_node, require
    ad = read_node(c, p["reference"], "account_id,adset_id,status,effective_status,creative{id}")
    require(ad["account_id"] == c.settings.meta_ad_account_id and
            ad["creative"]["id"] == p["diagnose"], "ad")
    group = read_node(c, ad["adset_id"], "account_id,promoted_object,destination_type")
    page = c.settings.meta_page_id
    require(group["account_id"] == ad["account_id"] and group["destination_type"] == "MESSENGER"
            and group["promoted_object"]["page_id"] == page, "destination")
    cr = read_node(c, p["diagnose"], "account_id,object_story_id,effective_object_story_id,"
                   "call_to_action_type,video_id")
    stories = {cr[k] for k in ("object_story_id", "effective_object_story_id") if cr.get(k)}
    require(cr["account_id"] == ad["account_id"] and re.fullmatch(page + r"_\d+", p["story"])
            and stories == {p["story"]} and (not cr.get("video_id") or cr["video_id"] == p["reel"]), "story")
    previews = feed_buttons(c, ad["id"])
    recorded = cr.get("call_to_action_type")
    return dict(schema="mess-feed-v1", observed=datetime.now(ZoneInfo("Asia/Ho_Chi_Minh")).isoformat(),
                destination=group["destination_type"], status=ad["status"], effective=ad["effective_status"],
                cta=recorded, previews=previews, verified=recorded == "MESSAGE_PAGE" and previews["confirmed"])


def separate_image_sales(c, envelope):
    """Single-use, expiring request. Only new paused objects can be released."""
    from html import unescape
    from urllib.parse import urlsplit, unquote
    p = json.loads(envelope["fixed"])
    account, page = envelope["account"], envelope["page"]
    home, entries = p["home"], p["items"]
    made=p["made"]
    hashes=p["hashes"]
    created=[]
    known={made["campaign"],made["group"],*made["creatives"],*made["ads"]}
    out = dict(verified=False, stage="profile", created=created, proofs={}, enabled=[],activated={}, started=int(time.time()))
    def need(ok, msg):
        if not ok:
            raise ValueError(msg)
    def clock():
        need(envelope["expires"] - 1200 <= time.time() < envelope["expires"], "expired")
    def node(k, fields):
        need(re.fullmatch(r"[1-9][0-9]{4,23}", k), "key")
        r=c._request("GET", "/"+k, params={"fields":"id,account_id,"+fields})
        need(r["id"]==k and r["account_id"]==account,"identity")
        return r
    def clean(r):
        need(r["effective_status"] not in ("DELETED","ARCHIVED","WITH_ISSUES","PENDING_BILLING_INFO","DISAPPROVED"),"delivery")
    def record(r):
        return [r["status"],r["effective_status"]]
    def check_image(key,index):
        cr=node(key,"object_story_spec,call_to_action_type,url_tags")
        spec=cr["object_story_spec"]
        d=spec["link_data"]
        ct=d.get("call_to_action") or {}
        data=entries[index]
        need(spec["page_id"]==page and d["image_hash"]==hashes[index] and not d.get("child_attachments"),"photo")
        need(d["message"].strip()==data["body"].strip() and d["name"]==data["title"],"copy")
        need(cr.get("call_to_action_type")==ct.get("type")=="SHOP_NOW","cta")
        need(d.get("link")==home and not cr.get("url_tags") and (ct.get("value") or {}).get("link")==home,"home")
        return dict(link=d["link"],button=ct["type"],button_link=(ct.get("value") or {}).get("link",d["link"]),
                    explicit=bool((ct.get("value") or {}).get("link")),photo=True,page=True,caption=True)
    def confirm(made,states,index=None):
        title=p["name"] if index is None else p["names"][index]
        fields=("name,status,effective_status,objective,daily_budget,lifetime_budget,spend_cap,stop_time,"
                "adsets.limit(3){id,name,status,effective_status,campaign_id,daily_budget,lifetime_budget,end_time,"
                "destination_type,optimization_goal,promoted_object,targeting,ad_set_goal,value_rules_applied,value_rule_set_id,attribution_spec},"
                "ads.limit(4){id,campaign_id,name,adset_id,status,effective_status,creative{id}}")
        r=node(made["campaign"],fields)
        clean(r)
        need(r["name"]==title and r["objective"]=="OUTCOME_SALES" and int(r["daily_budget"])==p["budget"]
             and not int(r.get("lifetime_budget") or 0) and not int(r.get("spend_cap") or 0) and not r.get("stop_time"),"budget")
        for edge,ids in (("adsets",[made["group"]]),("ads",made["ads"])):
            rows=r[edge]
            need(len(rows["data"])==len(ids) and not rows.get("paging",{}).get("next")
                 and {x["id"] for x in rows["data"]}==set(ids),"structure")
        g=r["adsets"]["data"][0]
        clean(g)
        need(g["campaign_id"]==r["id"] and g["name"]==title+" | Feed + Stories" and not g.get("end_time")
             and not int(g.get("daily_budget") or 0) and not int(g.get("lifetime_budget") or 0),"group")
        need(g["optimization_goal"]=="OFFSITE_CONVERSIONS" and g["destination_type"]=="WEBSITE"
             and g["promoted_object"]["pixel_id"]==p["pixel"] and g["promoted_object"]["custom_event_type"]=="PURCHASE","pixel")
        need(g.get("ad_set_goal",{}).get("type")==0 and g.get("value_rules_applied") is False and not g.get("value_rule_set_id"),"lifecycle")
        t=g["targeting"]
        need(t["geo_locations"]["countries"]==["TH"] and t["genders"]==[2] and t["age_min"]==25 and t["age_max"]==65
             and t.get("age_range")==[25,54] and t["targeting_automation"]["advantage_audience"]==1
             and not any(t.get(k) for k in ("flexible_spec","interests","custom_audiences","excluded_custom_audiences","behaviors")),"audience")
        need(set(t["publisher_platforms"])=={"facebook","instagram"} and t["facebook_positions"]==["feed"]
             and t["instagram_positions"]==["story"],"placements")
        attrib={v["event_type"]:v["window_days"] for v in g["attribution_spec"]}
        need(attrib.get("CLICK_THROUGH")==7 and attrib.get("VIEW_THROUGH")==1,"attribution")
        snapshot=dict(campaign=record(r),group=record(g),ads=[],checks=[],budget=r["daily_budget"],end=False,
                      website=True,purchase=True,lifecycle=0,rules=False,placements=True,ages=t["age_range"],attribution=attrib)
        for n,key in enumerate(made["ads"]):
            a=next(v for v in r["ads"]["data"] if v["id"]==key)
            need(a["campaign_id"]==r["id"] and a["adset_id"]==g["id"] and a["name"]==entries[n if index is None else index]["name"]
                 and a["creative"]["id"]==made["creatives"][n],"attached")
            clean(a)
            snapshot["ads"].append(record(a))
            snapshot["checks"].append(check_image(made["creatives"][n],n if index is None else index))
        out["last"]=snapshot
        need([r["status"],g["status"]]+[a[0] for a in snapshot["ads"]]==states,"states")
        return snapshot
    def preview(key,fmt,n,variant):
        q={"ad_format":fmt,"fields":"body","locale":"en_US"}
        if variant==1: q["render_type"]="FALLBACK"
        if variant==2:
            key=made["creatives"][n]
            q["locale"]="th_TH"
        res=c._request("GET","/"+key+"/previews",params=q)
        need(len(res.get("data",[]))==1 and not res.get("paging",{}).get("next"),"preview")
        markup=res["data"][0]["body"]
        need(0<len(markup)<2000000,"markup")
        _,frames=_preview_controls(markup)
        if frames:
            need(len(frames)==1,"ambiguous")
            u=urlsplit(frames[0])
            need(u.scheme=="https" and u.netloc in ("www.facebook.com","business.facebook.com") and
                 u.path=="/ads/api/preview_iframe.php" and u.query,"frame")
            with requests.get(frames[0],allow_redirects=False,stream=True,timeout=(5,12)) as resp:
                need(resp.status_code==200 and "text/html" in resp.headers.get("Content-Type","").lower(),"unavailable")
                raw=bytearray()
                for part in resp.iter_content(32768):
                    need(len(raw)+len(part)<4194304,"size")
                    raw.extend(part)
                markup=raw.decode("utf-8","replace")
        data=unquote(unescape(markup)).replace("\\/","/").replace('\\"','"').replace("\\u002F","/").replace("\\u002f","/")
        code=entries[n]["codes"][0]
        product=code in data or entries[n]["title"].rsplit(" ",2)[0] in data
        shop=bool(re.search(r'(?i)(?:[>"]\s*(?:shop now|mua ngay|เลือกซื้อเลย|ซื้อเลย)\s*[<"]|"(?:call_to_action_type|cta_type|type)"\s*:\s*"SHOP_NOW")',data))
        dest=urlsplit(home).netloc in data
        blocked=bool(re.search(r"(?i)ad cannot be previewed|unable to generate preview|preview isn't available|this ad can't be shown|invalid creative|error generating preview",data))
        opaque=bool(frames and not (product or shop or dest or blocked) and "<script" in data and len(data)>500)
        return dict(frame=bool(frames),product=product,shop=shop,host=dest,blocked=blocked,opaque=opaque,confirmed=bool(shop and product and dest and not blocked))
    def held():
        snapshot=confirm(made,["PAUSED","ACTIVE","ACTIVE","ACTIVE"])
        need(snapshot["campaign"]==["PAUSED","PAUSED"] and
             all(x[1]=="CAMPAIGN_PAUSED" for x in [snapshot["group"],*snapshot["ads"]]),"hold")
        return snapshot
    def create(edge, obj):
        clock()
        need(edge in ("campaigns","adsets","ads") and obj["status"]=="PAUSED","scope")
        key=c._request("POST","/"+c.ad_account_id+"/"+edge,data=obj)["id"]
        need(re.fullmatch(r"[1-9][0-9]{4,23}",key) and key not in known,"new")
        known.add(key)
        return key
    def enable(job,k):
        clock()
        need(job in created and k in job["ads"]+[job["group"],job["campaign"]] and k not in out["enabled"]
             and k not in [made["campaign"],made["group"],*made["ads"],*made["creatives"]],"new_only")
        if k==job["campaign"]:
            old=node(made["campaign"],"status,effective_status")
            need(old["status"]==old["effective_status"]=="PAUSED","hold")
        need(c._request("POST","/"+k,data={"status":"ACTIVE"}).get("success") is True,"release")
        out["enabled"].append(k)
        if k==job["campaign"]:
            out["activated"][k]=int(time.time())
    def today(k):
        try:
            return c._request("GET","/"+k+"/insights",params={"fields":"spend,impressions","date_preset":"today"})["data"]
        except Exception as ex:return {"error":reason(ex)}
    try:
        clock()
        ident=check_identity(c)
        need(ident["account"]["id"]=="act_"+account and ident["page"]["id"]==page and ident["account"]["account_status"]==1
             and ident["account"]["timezone_name"] in ("Asia/Ho_Chi_Minh","Asia/Saigon") and len(entries)==2,"profile")
        need(re.fullmatch(r"https://[a-zA-Z0-9.-]+/",home) and len({j["name"] for j in entries})==2,"destination")
        ref=p["reference"]
        out["stage"]="anchor"
        g=node(ref["group"],"campaign_id,optimization_goal,promoted_object,ad_set_goal,value_rules_applied,value_rule_set_id")
        need(g["campaign_id"]==ref["camp"] and g["promoted_object"]["pixel_id"]==p["pixel"]
             and g["promoted_object"]["custom_event_type"]=="PURCHASE" and g["optimization_goal"]=="OFFSITE_CONVERSIONS"
             and g["ad_set_goal"]["type"]==0 and g["value_rules_applied"] is False and not g.get("value_rule_set_id"),"anchor")
        prior=node(ref["ad"],"campaign_id,adset_id,creative{object_story_spec,instagram_user_id}")
        spec=prior["creative"].get("object_story_spec") or {}
        need(prior["campaign_id"]==ref["camp"] and prior["adset_id"]==ref["group"] and spec.get("page_id")==page,"reference")
        out["stage"]="original"
        out["held"]=held()
        out["stage"]="duplicates"
        codes=set(s for item in entries for s in item["codes"])
        need(len(set(p["names"]))==len(made["ads"])==len(made["creatives"])==len(hashes)==2,"scope")
        for row in list_edge(c,"campaigns","id,name,status"):
            known.add(row["id"])
            if row["id"]!=made["campaign"]:
                need(row["name"] not in p["names"] and not (row.get("status")=="ACTIVE" and any(x in re.sub("[^A-Z0-9]","",row["name"].upper()) for x in codes)),"duplicate")
        for row in list_edge(c,"ads","id,name,status,creative{id,image_hash}"):
            known.add(row["id"])
            if row["id"] not in made["ads"] and row.get("status")=="ACTIVE":
                cr=row.get("creative") or {}
                need(not any(x in re.sub("[^A-Z0-9]","",row["name"].upper()) for x in codes)
                     and cr.get("image_hash") not in hashes and cr.get("id") not in made["creatives"],"active_duplicate")
        c.settings.meta_thailand_beneficiary_id=os.getenv("META_THAILAND_UNIVERSAL_BENEFICIARY_ID","")
        c.settings.meta_thailand_payer_id=os.getenv("META_THAILAND_UNIVERSAL_PAYER_ID","")
        for n,item in enumerate(entries):
            job={"creatives":[made["creatives"][n]],"ads":[]}
            created.append(job)
            out["stage"]="campaign"
            title=p["names"][n]
            job["campaign"]=create("campaigns",dict(name=title,status="PAUSED",objective="OUTCOME_SALES",buying_type="AUCTION",
                       daily_budget=p["budget"],special_ad_categories=[],bid_strategy="LOWEST_COST_WITHOUT_CAP"))
            out["stage"]="group"
            target=dict(geo_locations=dict(countries=["TH"]),age_min=25,age_max=65,age_range=[25,54],genders=[2],
                    publisher_platforms=["facebook","instagram"],facebook_positions=["feed"],instagram_positions=["story"],
                    targeting_automation={"advantage_audience":1})
            params=dict(name=title+" | Feed + Stories",campaign_id=job["campaign"],status="PAUSED",billing_event="IMPRESSIONS",
                   optimization_goal="OFFSITE_CONVERSIONS",destination_type="WEBSITE",ad_set_goal={"type":0},
                   attribution_spec=[dict(event_type="CLICK_THROUGH",window_days=7),dict(event_type="VIEW_THROUGH",window_days=1)],
                   targeting=target,promoted_object=dict(pixel_id=p["pixel"],custom_event_type="PURCHASE"))
            job["group"]=create("adsets",c._apply_regional_regulation_requirements(params))
            out["stage"]="ad"
            job["ads"].append(create("ads",dict(name=item["name"],adset_id=job["group"],status="PAUSED",
                     creative={"creative_id":job["creatives"][0]},contextual_multi_ads={"enroll_status":"OPT_OUT"})))
        out["stage"]="verify_both"
        time.sleep(4)
        out["drafts"]=[confirm(job,["PAUSED"]*3,n) for n,job in enumerate(created)]
        out["stage"]="preview"
        for n,job in enumerate(created):
            k=job["ads"][0]
            checks=out["proofs"][k]={}
            for fmt in ("MOBILE_FEED_STANDARD","DESKTOP_FEED_STANDARD","INSTAGRAM_STORY"):
                attempts=checks[fmt]=[]
                for variant in range(3):
                    try:
                        score=preview(k,fmt,n,variant)
                    except Exception as ex:
                        score=dict(confirmed=False,error=reason(ex))
                    attempts.append(score)
                    if score["confirmed"] or score.get("blocked"):
                        break
        for checks in out["proofs"].values():
            for placement in ("MOBILE_FEED_STANDARD","INSTAGRAM_STORY"):
                need(checks[placement][-1]["confirmed"],"preview")
            # Feed is verified on mobile. Some desktop responses are empty script shells.
            # A conflicting or readable desktop result always prevents release.
            desktop=checks["DESKTOP_FEED_STANDARD"]
            need(desktop[-1]["confirmed"] or (desktop[0].get("opaque") and all(
                  x.get("opaque") or x.get("error") for x in desktop)),"desktop")
        out["stage"]="preflight"
        held()
        for n,job in enumerate(created):
            confirm(job,["PAUSED"]*3,n)
        out["stage"]="children"
        for job in created:
            enable(job,job["ads"][0])
            enable(job,job["group"])
        time.sleep(3)
        out["stage"]="gates"
        for n,job in enumerate(created):
            confirm(job,["PAUSED","ACTIVE","ACTIVE"],n)
        held()
        out["stage"]="activate"
        for job in created:
            enable(job,job["campaign"])
        out["stage"]="verify_live"
        for delay in (5,10,15):
            time.sleep(delay)
            out["live"]=[confirm(job,["ACTIVE"]*3,n) for n,job in enumerate(created)]
            if all(st[1]!="IN_PROCESS" for v in out["live"] for st in (v["campaign"],v["group"],v["ads"][0])):break
        out["original_final"]=held()
        out["today"]={key:today(key) for key in [made["campaign"],*[job["campaign"] for job in created]]}
        out.update(verified=True,stage="complete")
    except Exception as ex:
        out.update(problem=reason(ex),codes=re.findall(r"\b(?:sub)?code=\d+",str(ex)))
        if isinstance(ex,(ValueError,KeyError)) and re.fullmatch(r"[a-z_]{1,42}",str(ex).strip("'")):
            out["detail"]=str(ex).strip("'")
        if isinstance(ex,MetaApiError):
            out["fields"]=[v for v in ("instagram","targeting","identity","image","placement","url","budget","attribution","permission","creative","adset") if v in str(ex).lower()]
    out["observed"]=int(time.time())
    return out




def execute(p):
    if p.get("op")=="separate_image_sales":
        blob=json.dumps(p,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()
        if hashlib.sha256(blob).hexdigest()!="6904dfe2319d264b779356e05ce1b5c84b13f1db11ff8c9e695b3e9a4156fa85" or time.time()>=p["expires"]:
            raise ValueError("Denied")
        return separate_image_sales(client_for(p),p)
    if (not re.fullmatch(r"[1-9]\d{5,23}", p["reel"]) or type(p["days"]) is not int
            or not 1 <= p["days"] <= 45):
        raise ValueError("Request")
    if p["op"] == "inspect":
        if p.get("view") == "mess_feed":
            return message_button(client_for(p), p)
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
