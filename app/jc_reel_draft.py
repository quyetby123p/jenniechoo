"""Create a paused, original-story Messenger draft from explicitly selected audiences."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import app
from app.campaign_planner import _campaign_name, build_non_jc_hashtag_suffix
from app.exceptions import MetaApiError
from app.media_owner import normalize_media_owner
from app.models import AudienceSlot
from app.jc_ads_bridge import check_identity, duplicates, original, reason


def require(valid, name):
    if not valid:
        raise ValueError(name)


def read_node(c, object_id, fields):
    require(isinstance(object_id, str) and re.fullmatch(r"[1-9]\d{4,24}", object_id), "id")
    row = c._request("GET", "/" + object_id, params={"fields": "id," + fields})
    require(row["id"] == object_id, "identity")
    return row


def select_audience(c, source):
    row = read_node(c, source, "account_id,name,destination_type,optimization_goal,"
                    "promoted_object,targeting,attribution_spec")
    require(str(row["account_id"]) == c.settings.meta_ad_account_id, "account")
    require(row["destination_type"] in ("MESSENGER", "MESSAGING_INSTAGRAM_DIRECT_MESSENGER")
            and row["optimization_goal"] == "MESSAGING_PURCHASE_CONVERSION"
            and row["promoted_object"]["page_id"] == c.settings.meta_page_id, "messaging")
    geo = row["targeting"]["geo_locations"]
    require(geo.get("countries") == ["TH"] and not set(geo).difference({"countries", "location_types"}),
            "market")
    return row


def prepare(p, post):
    require(p["destination"] == "MESSENGER" and p["status"] == "PAUSED" and
            type(p["budget"]) is int and p["budget"] > 0, "scope")
    require(isinstance(p["sources"], list) and 1 <= len(p["sources"]) <= 20
            and len(set(p["sources"])) == len(p["sources"]), "selection")
    require(post.object_story_id == p["story"] and post.video_id == p["reel"], "story")
    sku = p["sku"]
    require(re.fullmatch(r"JC[A-Z]*[0-9]+", sku) and
            set(re.findall(r"#(JC[A-Z]*[0-9]+)\b", post.message_text.upper())) == {sku}, "sku")
    owner = normalize_media_owner(p["media_owner"])
    campaign = _campaign_name(sku, {})
    prefix = campaign.split("|" + sku + "|")[0]
    ad = f"{prefix}|SKU:{sku}|MED:Video{build_non_jc_hashtag_suffix(post.message_text)}|{owner}"
    require(len(ad) <= 400, "ad_name")
    templates = json.loads((Path(app.__file__).resolve().parents[1] / "config" /
                            "message_templates.json").read_text(encoding="utf-8-sig"))
    template = templates["default_template_name"]
    welcome = templates["templates"][template]["creative_patch"]["page_welcome_message"]
    require(template == p["template"] and welcome, "template")
    plan = SimpleNamespace(campaign_name=campaign, objective="OUTCOME_ENGAGEMENT",
           budget_daily_vnd=p["budget"], message_template_name=template,
           raw={"creative_payload_overrides": {"page_welcome_message": welcome}})
    return plan, ad


def verified_group(c, group, campaign, data):
    row = read_node(c, group, "campaign_id,status,destination_type,optimization_goal,promoted_object,attribution_spec")
    require(row["campaign_id"] == campaign and row["status"] == "PAUSED"
            and row["destination_type"] == "MESSENGER" and row["promoted_object"]["page_id"] == data["promoted_object"]["page_id"]
            and row["optimization_goal"] == data["optimization_goal"], "verify_adset")
    return row


def checked_story(c, creative, post):
    cr = read_node(c, creative, "object_story_id,effective_object_story_id,call_to_action_type,video_id")
    stories = {cr.get(k) for k in ("object_story_id", "effective_object_story_id") if cr.get(k)}
    require(stories == {post.object_story_id} and cr.get("video_id") == post.video_id, "verify_creative")
    return cr.get("call_to_action_type")


def draft(c, p):
    made = {"adsets": [], "ads": [], "creatives": []}
    stage = "profile"
    try:
        require(check_identity(c)["account"]["account_status"] == 1, "account_status")
        stage = "reel"
        post = original(c, p["reel"])
        plan, ad_name = prepare(p, post)
        stage = "audience"
        seeds = [select_audience(c, source) for source in p["sources"]]
        c.settings.meta_pixel_id = ""
        c.settings.meta_thailand_beneficiary_id = os.getenv("META_THAILAND_UNIVERSAL_BENEFICIARY_ID", "")
        c.settings.meta_thailand_payer_id = os.getenv("META_THAILAND_UNIVERSAL_PAYER_ID", "")
        c.settings.meta_instagram_user_id = os.getenv("META_INSTAGRAM_USER_ID", "")
        groups = []
        for seed in seeds:
            label = seed["name"].rsplit("|", 1)[-1].rsplit(" - ", 1)[-1].strip()
            name = plan.campaign_name + " - " + label
            slot = AudienceSlot(seed["id"], label, "", "", name, ad_name)
            data = dict(name=name, status="PAUSED", billing_event="IMPRESSIONS",
                        optimization_goal="MESSAGING_PURCHASE_CONVERSION", destination_type="MESSENGER",
                        targeting=seed["targeting"], promoted_object={"page_id": post.page_id, "smart_pse_enabled": False})
            # This Messenger purchase goal rejects legacy seven-day click windows.
            data["attribution_spec"] = [{"event_type": "CLICK_THROUGH", "window_days": 1}]
            groups.append((slot, c._apply_regional_regulation_requirements(data)))
        stage = "duplicates"
        matches = duplicates(c, p["reel"], post.object_story_id)
        if matches:
            return {"blocked": stage, "matches": matches}
        stage = "campaign"
        partial = p.get("partial")
        repair = "repair" in p
        require((("resume" in p) + repair) == int(bool(partial))
                and repair == bool((partial or {}).get("adset")), "resume")
        campaign = made["campaign"] = partial["campaign"] if partial else c.create_campaign(plan)
        stage = "verify_campaign"
        saved = read_node(c, campaign, "account_id,status,daily_budget,objective,name")
        require(str(saved["account_id"]) == c.settings.meta_ad_account_id and saved["status"] == "PAUSED"
                and int(saved["daily_budget"]) == p["budget"] and saved["objective"] == plan.objective
                and saved["name"] == plan.campaign_name, stage)
        if repair:
            stage = "verify_empty_adset"
            require(len(groups) == 1, stage)
            group = partial["adset"]
            verified_group(c, group, campaign, groups[0][1])
            children = c._request("GET", f"/{group}/ads", params={"fields": "id", "limit": 1})
            require(children["data"] == [] and not children.get("paging", {}).get("next"), stage)
            require(not checked_story(c, partial["creative"], post), "existing_cta")
        elif partial:
            stage = "verify_empty"
            children = c._request("GET", f"/{campaign}/adsets", params={"fields": "id", "limit": 1})
            require(children["data"] == [] and not children.get("paging", {}).get("next"), stage)
        stage = "creative"
        # A welcome message alone doesn't supply the Messenger action. Keep
        # the exact post, never upload video_data or update an existing object.
        cta = {"type": "MESSAGE_PAGE", "value": {"app_destination": "MESSENGER"}}
        creative = (partial["creative"] if partial and not repair else
                    c.create_ad_creative(plan, groups[0][0], post, destination_type_override="MESSENGER",
                                         extra_payload_overrides={"call_to_action": cta}))
        made["creatives"].append(creative)
        stage = "verify_creative"
        recorded = checked_story(c, creative, post)
        require(recorded in (None, "MESSAGE_PAGE"), stage)
        windows = []
        for slot, data in groups:
            stage = "adset"
            # One create only. Never retry with a different destination.
            group = (partial["adset"] if repair else
                     c._request("POST", f"/{c.ad_account_id}/adsets", data=dict(data, campaign_id=campaign))["id"])
            made["adsets"].append(group)
            stage = "verify_adset"
            row = verified_group(c, group, campaign, data)
            windows.append(row.get("attribution_spec"))
            stage = "ad"
            ad = c.create_ad(plan, slot, group, creative, destination_type_override="MESSENGER")
            made["ads"].append(ad)
            stage = "verify_ad"
            row = read_node(c, ad, "name,adset_id,status,creative{id}")
            require(row["status"] == "PAUSED" and row["adset_id"] == group
                    and row["creative"]["id"] == creative and row["name"] == ad_name, stage)
        return dict(verified=True, created=made, status="PAUSED", name=saved["name"], budget=int(saved["daily_budget"]),
                    story=post.object_story_id, ad_name=ad_name, audiences=[slot.label for slot, _ in groups],
                    destination="MESSENGER", template=plan.message_template_name,
                    requested_click_days=1, attribution_readback=windows, cta=recorded)
    except Exception as exc:
        # No blind retries or destructive actions on ambiguous Graph writes.
        # Return the IDs of only this attempt for inspection and cleanup.
        detail = re.findall(r"\b(?:sub)?code=\d+", str(exc))
        failed = dict(verified=False, created=made, stage=stage, problem=reason(exc), codes=detail)
        if "recorded" in locals():
            failed["cta"] = recorded
        if isinstance(exc, MetaApiError) and re.match(r"Meta API loi \(4\d\d\):", str(exc)):
            msg = str(exc)[:350]
            if not re.search(r"(?i)https?://|access.token|bearer|[\w-]{40,}", msg):
                failed["message"] = msg
        return failed
