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


def guarded_ad_pause(c,envelope):
    """Single-use request checked by both gateways. No parent mutation or retry."""
    p=json.loads(envelope["fixed"])
    out={"stage":"identity","attempted":False,"verified":False}
    def need(ok):
        if not ok:
            raise ValueError("Guard")
    def stamp():
        return datetime.now(ZoneInfo("Asia/Ho_Chi_Minh"))
    def valid():
        need(stamp().date().isoformat()==p["until"] and envelope["expires"]-900<=time.time()<envelope["expires"])
    def get(node,fields):
        x=c._request("GET","/"+node,params={"fields":fields})
        need(x["id"]==node and x["account_id"]==envelope["account"])
        return x
    def inspect():
        fields="id,name,account_id,status,effective_status"
        camp=get(p["campaign"],fields+",daily_budget,objective")
        group=get(p["group"],fields+",campaign_id,optimization_goal,destination_type,promoted_object,attribution_spec,daily_budget,lifetime_budget")
        ad=get(p["ad"],fields+",adset_id,campaign_id,creative{id}")
        need([camp["name"],group["name"],ad["name"]]==p["names"])
        need(camp["id"]==group["campaign_id"]==ad["campaign_id"] and group["id"]==ad["adset_id"])
        need(camp["objective"]=="OUTCOME_SALES" and int(camp["daily_budget"])==p["budget"])
        need(not int(group.get("daily_budget") or 0) and not int(group.get("lifetime_budget") or 0))
        need(group["optimization_goal"]==p["goal"] and group["destination_type"]==p["destination"])
        need(group["promoted_object"]["pixel_id"]==p["pixel"] and group["promoted_object"]["custom_event_type"]=="PURCHASE")
        need(sorted((e["event_type"],e["window_days"]) for e in group["attribution_spec"])==sorted((e["event_type"],e["window_days"]) for e in p["attr"]))
        need(ad["creative"]["id"]==p["creative"] and all(x["status"]==x["effective_status"]=="ACTIVE" for x in (camp,group)))
        out.update(campaign_status=camp["effective_status"],group_status=group["effective_status"],status=ad["status"],effective=ad["effective_status"])
        return camp,group,ad
    def children():
        r=c._request("GET","/"+p["campaign"]+"/ads",params={"fields":"id,adset_id,campaign_id,status,effective_status","limit":100})
        need(not (r.get("paging") or {}).get("next"))
        items={a["id"]:a for a in r["data"]}
        need(len(items)==len(r["data"]) and set(p["linked"])<=set(items))
        for k,a in items.items():
            need(a["campaign_id"]==p["campaign"])
            if k in p["linked"]:
                need(a["adset_id"]==p["linked"][k])
            if k==p["ad"]:
                need(a["status"]==a["effective_status"]=="ACTIVE")
            else:
                need(a["status"] in ("PAUSED","ARCHIVED","DELETED") and a["effective_status"] not in ("ACTIVE","PENDING_REVIEW","IN_PROCESS"))
        return items
    def events(row,field,after):
        values={}
        for a in row.get(field,[]):
            typ=a["action_type"]
            if "purchase" not in typ.lower() and "order_completed" not in typ.lower():
                continue
            need(typ not in values and re.fullmatch(r"[0-9]+(?:[.][0-9]+)?",str(a["value"])))
            values[typ]=float(a["value"])
        if after:
            need(not any(values.values()))
        return values
    def report(kind,conversion=False):
        node=p[kind]
        start=p["after"] if conversion else p["since"]
        first=datetime.fromisoformat(start).date()
        fields="campaign_id,spend,impressions,actions,action_values"
        if kind=="ad":
            fields+=",ad_id,adset_id"
        opts=dict(fields=fields,level=kind,time_range=json.dumps({"since":start,"until":p["until"]}),
                  time_increment=1,use_unified_attribution_setting="true",limit=100)
        if conversion:
            opts["action_report_time"]="conversion"
        r=c._request("GET","/"+node+"/insights",params=opts)
        need(not (r.get("paging") or {}).get("next"))
        days={str(first+timedelta(days=i)) for i in range((stamp().date()-first).days+1)}
        need(0<len(days)<=20)
        purchases={}
        cost=0
        recent=0
        pixel="offsite_conversion.fb_pixel_purchase"
        site="onsite_conversion.purchase"
        for row in r["data"]:
            date=row["date_start"]
            need(date==row["date_stop"] and date in days and row["campaign_id"]==p["campaign"])
            days.remove(date)
            if kind=="ad":
                need(row["ad_id"]==node and row["adset_id"]==p["group"])
            need(int(row["impressions"])>0 and int(row["spend"])>0)
            need(isinstance(row.get("actions"),list) and row["actions"])
            now=date>=p["after"]
            a=events(row,"actions",now)
            b=events(row,"action_values",now)
            if not conversion:
                seen=[a.get(pixel,0),a.get(site,0),b.get(pixel,0),b.get(site,0)]
                if any(seen):
                    purchases[date]=seen
                allowed=sum(seen[:2])
                need(all(v<=allowed for v in a.values()))
            cost+=int(row["spend"])
            if now:
                recent+=int(row["spend"])
        need(not days)
        if not conversion:
            need(purchases==p["expected"][kind] and recent>=p["recent_min"] and cost>=p["minimum"][kind])
        out[kind+("_conversion_check" if conversion else "_check")]={"days":len(r["data"]),"spend":cost,"recent":recent,"checked":stamp().isoformat()}
    try:
        valid()
        need(c.settings.retry_max==1)
        identity=check_identity(c)["account"]
        need(identity["account_status"]==1 and identity["timezone_name"] in ("Asia/Ho_Chi_Minh","Asia/Saigon"))
        state=inspect()
        ad=state[-1]
        if ad["effective_status"]==ad["status"]=="PAUSED":
            out.update(stage="already_paused",verified=True)
            return out
        need(ad["status"]==ad["effective_status"]=="ACTIVE")
        out["stage"]="siblings"
        kids=children()
        for kind in ("campaign","ad"):
            out["stage"]=kind+"_conversions"
            report(kind,True)
        for kind in ("campaign","ad"):
            out["stage"]=kind+"_purchases"
            report(kind)
        out["stage"]="recheck"
        need(children()==kids and inspect()==state)
        valid()
        out.update(stage="pause",attempted=True,at=stamp().isoformat())
        receipt=c._request("POST","/"+p["ad"],data={"status":"PAUSED"})
        need(receipt.get("success") is True)
        out["stage"]="readback"
        for delay in (0,3,6,10,15):
            if delay:time.sleep(delay)
            now=inspect()
            need(now[:2]==state[:2] and now[-1]["creative"]==ad["creative"])
            if now[-1]["status"]==now[-1]["effective_status"]=="PAUSED":
                out.update(verified=True,stage="done",unchanged=True,readback=stamp().isoformat())
                break
    except Exception as exc:
        out["problem"]=reason(exc)
    return out



def execute(p):
    if p.get("op")=="guarded_ad_pause":
         blob=json.dumps(p,ensure_ascii=False,separators=(",",":"),sort_keys=True).encode()
         if hashlib.sha256(blob).hexdigest()!="0b5cb3f151457d6f23c29b6cacaf3fd63ceea0c66ef4ef47ac6e37a988b0e8f5" or time.time()>=p["expires"]:
             raise ValueError("Denied")
         return guarded_ad_pause(client_for(p),p)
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
