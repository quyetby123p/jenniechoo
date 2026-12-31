"""Read aggregate counters of published content for the two configured Pages.

Never return free text, comment bodies, user identities, paging URLs or credentials.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from app.jc_ads_bridge import reason

SCHEMA = "page-posts-v1"
# The optional reference Page is fixed, not a caller-selectable Graph target.
REFERENCE = "d1789138f1846818bd110369dd8274a881979cbd33c5f3db2b1f759c72723531"
BASIC = "id,created_time,message,permalink_url,attachments{media_type,type}"
TOTALS = "reactions.limit(0).summary(true),comments.limit(0).summary(true),shares"
VIEWS = "insights.metric(post_media_view).period(lifetime)"
SPLIT = "sources:insights.metric(post_media_view).period(lifetime).breakdown(is_from_ads)"
VIEWERS = "audience:insights.metric(post_total_media_view_unique).period(lifetime)"
RATE = {4, 17, 32, 613, 80000, 80001, 80004}


def count(n):
    if type(n) is int and n >= 0:
        return n
    if isinstance(n, str) and re.fullmatch(r"[0-9]{1,16}", n):
        return int(n)
    return None


def error(exc):
    raw = str(exc)
    code = re.search(r"\bcode=(\d+)", raw)
    if code:
        return "rate_limit" if int(code[1]) in RATE else "graph_code_" + code[1]
    return reason(exc)


def view_parts(node):
    """Only accept an explicitly named paid/organic split. Never impute zeros."""
    vals = {}
    for item in node.get("data", []):
        if item.get("name") != "post_media_view":
            continue
        values = item.get("values") or []
        total = item.get("total_value") or {}
        for piece in values + [total]:
            value = piece.get("value")
            if isinstance(value, dict):
                for key, n in value.items():
                    if str(key).lower() in ("true","false","1","0"):
                        vals[str(key).lower() in ("true","1")] = count(n)
            for br in piece.get("breakdowns", []):
                if br.get("dimension_keys") != ["is_from_ads"]:
                    continue
                for rec in br.get("results", []):
                    keys = rec.get("dimension_values", [])
                    if len(keys) == 1 and str(keys[0]).lower() in ("true","false","1","0"):
                        vals[str(keys[0]).lower() in ("true","1")] = count(rec.get("value"))
    return vals.get(False), vals.get(True)


def normalize(row, page):
    story = row.get("id", "")
    if not re.fullmatch(re.escape(page) + r"_[1-9]\d{4,24}", story):
        raise ValueError("owner")
    u = urlparse(row.get("permalink_url") or "")
    path = u.path
    if (u.scheme == "https" and u.hostname in ("www.facebook.com","facebook.com","m.facebook.com")
            and re.fullmatch(r"/(?:reel/\d+|[\w.]+/(?:posts|videos)/[\w.-]+)/?", path, re.ASCII)):
        url = "https://www.facebook.com" + path
    else:
        url = "https://www.facebook.com/" + page + "/posts/" + story.split("_")[1]
    att = ((row.get("attachments") or {}).get("data") or [{}])[0]
    kind = str(att.get("media_type", "")).lower()
    if "/reel/" in url or "reel" in str(att.get("type","")).lower():
        kind = "reel"
    elif kind not in ("video","photo","album","link","multi_share"):
        kind = "other"
    seen = [m for m in (row.get("insights") or {}).get("data", [])
            if m.get("name") == "post_media_view" and m.get("period","lifetime") == "lifetime"]
    views = None
    if len(seen) == 1:
        values = seen[0].get("values") or []
        views = count(values[0].get("value")) if len(values)==1 else count((seen[0].get("total_value") or {}).get("value"))
    organic, paid = view_parts(row.get("sources") or {})
    if organic is not None and paid is not None and views is not None and organic+paid != views:
        organic = paid = None
    def total(key):
        return count(((row.get(key) or {}).get("summary") or {}).get("total_count"))
    text = str(row.get("message") or "").upper()
    skus = sorted(set(re.findall(r"(?<![A-Z0-9])JC[-_ ]?([A-Z]{1,4})[-_ ]?([0-9]{2,6})(?![A-Z0-9])", text)))
    return dict(story=story, link=url, kind=kind, skus=["JC"+a+b for a,b in skus[:20]],
                published=datetime.fromisoformat(row["created_time"]).isoformat(),
                views=views, organic=organic, paid=paid, reactions=total("reactions"),
                comments=total("comments"), shares=count((row.get("shares") or {}).get("count")))


def add_stats(c, page, token, since, now, out):
    """A denied metric must not suppress other counters or the list of posts."""
    targets = {row["story"]:row for row in out["posts"]}
    if not targets:
        return
    def collect(label, fields):
        after = None
        for _ in range(5):
            params = dict(fields="id," + fields, limit=40, since=int(since.timestamp()), until=int(now.timestamp()))
            if after:
                params["after"] = after
            try:
                batch = c._request("GET", "/"+page+"/posts",params=params,access_token=token or None)
            except Exception as exc:
                failure = error(exc)
                out["warnings"].append(label+":"+failure)
                return failure
            for raw in batch.get("data", []):
                item = targets.get(raw.get("id"))
                if not item:
                    continue
                row = normalize(dict(raw,created_time=item["published"]),page)
                for k in ("views","organic","paid","reactions","comments","shares"):
                    if row[k] is not None:
                        item[k] = row[k]
                for metric in (raw.get("audience") or {}).get("data",[]):
                    values = metric.get("values") or []
                    if metric.get("name")=="post_total_media_view_unique" and len(values)==1:
                        item["viewers"] = count(values[0].get("value"))
            paging = batch.get("paging") or {}
            if not paging.get("next"):
                return None
            after = (paging.get("cursors") or {}).get("after")
            if not after:
                break
        out["warnings"].append(label+":partial")
        return None

    stop = ("rate_limit","token_invalid","graph_code_190")
    problem = collect("engagement", TOTALS)
    if problem in stop:
        return
    if problem:
        for field in TOTALS.split(","):
            if collect(field.split(".")[0],field) in stop:
                return
    views_error = collect("views", VIEWS)
    if views_error:
        return
    if collect("split",SPLIT) in stop:
        return
    if collect("viewers",VIEWERS) in stop:
        return
    # The posts edge can silently omit expanded insights. Try only validated
    # story IDs, with the same credential and a bounded read budget.
    if not any(item["views"] is not None for item in out["posts"]):
        empty = 0
        for item in out["posts"][:20]:
            try:
                metric = c._request("GET", "/" + item["story"] + "/insights",
                                    params={"metric":"post_media_view","period":"lifetime"},
                                    access_token=token or None)
                row = normalize(dict(id=item["story"],created_time=item["published"],insights=metric),page)
                item["views"] = row["views"]
            except Exception as exc:
                out["warnings"].append("post_views:"+error(exc))
                break
            if item["views"] is None:
                empty += 1
                if empty >= 2:
                    break
    if any(item["views"] is None for item in out["posts"]):
        out["warnings"].append("views_incomplete")
    for item in out["posts"]:
        if None not in (item["organic"],item["paid"],item["views"]) and item["organic"]+item["paid"]!=item["views"]:
            item["organic"]=item["paid"]=None


def posts(c, page, token, since, now):
    out = dict(posts=[], warnings=[], complete=False)
    seen, cursors = set(), set()
    after = None
    for _ in range(5):
        params = dict(limit=40, since=int(since.timestamp()), until=int(now.timestamp()))
        if after:
            params["after"] = after
        try:
            batch = c._request("GET", "/"+page+"/posts", params=dict(params,fields=BASIC),
                               access_token=token or None)
            if not isinstance(batch.get("data"), list):
                raise ValueError("posts")
        except Exception as exc:
            out["warnings"].append("posts:"+error(exc))
            return out
        for raw in batch["data"]:
            try:
                row = normalize(raw, page)
                if row["story"] in seen or not since <= datetime.fromisoformat(row["published"]) <= now:
                    continue
            except (AttributeError, KeyError, TypeError, ValueError):
                out["warnings"].append("unverified_post")
                continue
            seen.add(row["story"])
            out["posts"].append(row)
        paging = batch.get("paging") or {}
        if not paging.get("next"):
            out["complete"] = "unverified_post" not in out["warnings"]
            break
        after = (paging.get("cursors") or {}).get("after")
        if not after or after in cursors:
            break
        cursors.add(after)
    if not out["complete"]:
        out["warnings"].append("partial")
    try:
        add_stats(c,page,token,since,now,out)
    except Exception as exc:
        out["warnings"].append("metrics:"+error(exc))
    return out


def active_stories(c):
    """Return story references only. Delivery data and names stay out of this report."""
    found = set()
    after = None
    for _ in range(5):
        params = dict(fields="effective_status,creative{object_story_id,effective_object_story_id,video_id}",
                      effective_status='["ACTIVE","PENDING_REVIEW","IN_PROCESS"]',limit=100)
        if after:
            params["after"] = after
        try:
            batch = c._request("GET", "/"+c.ad_account_id+"/ads", params=params)
        except Exception as exc:
            return sorted(found), error(exc)
        for ad in batch["data"]:
            if ad.get("effective_status") not in ("ACTIVE","PENDING_REVIEW","IN_PROCESS"):
                continue
            cr = ad.get("creative") or {}
            for key in ("object_story_id","effective_object_story_id","video_id"):
                val = str(cr.get(key,""))
                if re.fullmatch(r"(?:\d+_)?\d+",val):
                    found.add(val)
        paging = batch.get("paging") or {}
        if not paging.get("next"):
            return sorted(found), None
        after = (paging.get("cursors") or {}).get("after")
        if not after:
            break
    return sorted(found), "partial"


def page_report(c, request):
    ref = request.get("reference_page")
    if ref is not None and not (isinstance(ref,str) and re.fullmatch(r"[1-9]\d{5,23}",ref)
                                and hashlib.sha256(ref.encode()).hexdigest()==REFERENCE):
        raise ValueError("Page")
    now = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh"))
    since = (now-timedelta(days=13)).replace(hour=0,minute=0,second=0,microsecond=0)
    page = c.settings.meta_page_id
    out = dict(schema=SCHEMA, account=c.ad_account_id, page=page, observed=now.isoformat(),
               since=since.isoformat(), pages={})
    for name, node in (("thai",page),("reference",ref)):
        if not node:
            continue
        token = c.settings.meta_page_access_token if name=="thai" else None
        try:
            result = posts(c,node,token,since,now)
            if name=="thai" and not result["posts"] and not result["complete"] and token and not any(
                    "rate_limit" in w for w in result["warnings"]):
                alternate = posts(c,node,None,since,now)
                if alternate["posts"]:
                    result = alternate
            out["pages"][name] = result
        except Exception as exc:
            out["pages"][name] = dict(posts=[],complete=False,warnings=[error(exc)])
    try:
        out["active_stories"],out["active_warning"] = active_stories(c)
    except Exception as exc:
        out["active_stories"],out["active_warning"] = [], error(exc)
    return out
