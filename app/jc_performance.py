"""Read-only account monitoring. The caller cannot choose API paths, fields or time ranges."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.jc_ads_bridge import check_identity, delivery, list_edge, reason

EVENTS = {"onsite_conversion.purchase", "offsite_conversion.fb_pixel_purchase",
          "onsite_conversion.messaging_conversation_started_7d", "link_click", "post_engagement",
          "post_reaction", "comment", "post", "onsite_conversion.post_save", "landing_page_view",
          "offsite_conversion.fb_pixel_add_to_cart", "offsite_conversion.fb_pixel_initiate_checkout"}
PURCHASES = {"onsite_conversion.purchase", "offsite_conversion.fb_pixel_purchase"}


def events(row, field, allowed):
    out = {}
    for action in row.get(field, []):
        key = action["action_type"]
        if key not in allowed or action.get("value") is None:
            continue
        if key in out:
            raise ValueError("ambiguous action")
        out[key] = action["value"]
    return out


def monitor(c):
    result = check_identity(c)
    now = datetime.now(ZoneInfo(result["account"]["timezone_name"]))
    today = now.date()
    dates = dict(since=str(today-timedelta(days=14)), until=str(today))
    options = dict(time_range=json.dumps(dates), time_increment=1, use_unified_attribution_setting="true")
    result.update(schema="daily-ad-v1", observed=now.isoformat(), period=dates)
    daily, seen = [], set()
    fields = "campaign_id,adset_id,ad_id,spend,impressions,actions,action_values"
    for row in list_edge(c, "insights", fields, level="ad", **options):
        date = row["date_start"]
        key = (date, row["ad_id"])
        if (date != row["date_stop"] or not dates["since"] <= date <= dates["until"] or key in seen):
            raise ValueError("daily rows")
        seen.add(key)
        daily.append(dict(date=date, ad=row["ad_id"], group=row["adset_id"], camp=row["campaign_id"],
                          spend=row["spend"], impressions=row.get("impressions"), actions=events(row,"actions",EVENTS),
                          values=events(row,"action_values",PURCHASES)))
    result["rows"] = daily
    result["control"] = [dict(date=r["date_start"], spend=r["spend"], impressions=r.get("impressions"))
                         for r in list_edge(c,"insights","spend,impressions", level="account", **options)]
    ad_ids = {r["ad"] for r in daily}
    group_ids = {r["group"] for r in daily}
    camp_ids = {r["camp"] for r in daily}
    base = "id,name,status,effective_status"
    ads = [r for r in list_edge(c,"ads", base+",campaign_id,adset_id,created_time")
           if r["id"] in ad_ids or r["effective_status"] == "ACTIVE"]
    group_ids.update(a["adset_id"] for a in ads)
    groups = [r for r in list_edge(c,"adsets",base+",campaign_id,destination_type,optimization_goal,"
                                    "attribution_spec,daily_budget,promoted_object")
              if r["id"] in group_ids or r["effective_status"]=="ACTIVE"]
    for row in groups:
        row["promoted_object"] = {k:v for k,v in (row.get("promoted_object") or {}).items()
                                  if k in ("custom_event_type","page_id","pixel_id")}
    camp_ids.update(r["campaign_id"] for r in groups)
    campaigns = [r for r in list_edge(c,"campaigns",base+",daily_budget,objective")
                 if r["id"] in camp_ids or r["effective_status"]=="ACTIVE"]
    result.update(ads=ads, adsets=groups, campaigns=campaigns)
    period = dict(since=str(today-timedelta(days=7)),until=str(today-timedelta(days=1)))
    result["segments"] = {"period":period}
    for name, key in (("age","age"),("placement","publisher_platform,platform_position")):
        try:
            result["segments"][name] = delivery(c,period,group_ids,key,"unified")
        except Exception as exc:
            result["segments"][name+"_error"] = reason(exc)
    if len(json.dumps(result).encode()) > 940000:
        result["segments"] = {"error":"size"}
    return result
