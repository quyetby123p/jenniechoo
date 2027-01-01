import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from app import jc_ads_bridge as bridge


def test_private_only(monkeypatch, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps(dict(inputs=dict(task="telegram-update", source="jc-ads-v1", bot="main"))))
    for k, v in dict(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REF="refs/heads/main",
                     GITHUB_REPOSITORY="quyetby123p/jenniechoo", GITHUB_EVENT_PATH=str(event)).items():
        monkeypatch.setenv(k, v)
    with patch.object(bridge, "callback", return_value={"request": {}}) as cb:
        assert bridge.run_ticket("not-an-id") == 1
        assert not cb.called
        with patch.object(bridge, "execute", side_effect=RuntimeError("private URL")):
            assert bridge.run_ticket("a"*32) == 0
            assert cb.call_args.kwargs == {"result": {"error": "RuntimeError"}}
        monkeypatch.setenv("GITHUB_REF", "refs/heads/other")
        assert bridge.run_ticket("a"*32) == 1
        assert cb.call_count == 2


def test_deny_foreign_and_publishing(monkeypatch):
    with pytest.raises(ValueError):
        bridge.execute(dict(op="publish", reel="12345678", days=3))
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_123")
    monkeypatch.setenv("META_PAGE_ID", "456")
    with pytest.raises(ValueError):
        bridge.client_for(dict(account="999", page="456"))


def test_inspect_original_and_history():
    c = Mock(ad_account_id="act_123")
    c.settings.meta_page_id = "123"
    c.resolve_post.return_value = SimpleNamespace(page_id="123", object_story_id="123_56",
        video_id="12345678", permalink_url="https://www.facebook.com/reel/12345678", message_text="abc")
    def get(method, path, **kwargs):
        assert method == "GET"
        return {"/act_123": dict(id="act_123", currency="VND", timezone_name="Asia/Bangkok"),
                "/123": dict(id="123"), "/act_123/ads": dict(data=[dict(creative=dict(video_id="12345678"))]),
                "/act_123/campaigns": dict(data=[dict(id="camp", effective_status="PAUSED")]),
                "/act_123/adsets": dict(data=[]),
                "/act_123/insights": dict(data=[dict(campaign_id="camp", spend="41")])}[path]
    c._request.side_effect = get
    result = bridge.inspect(c, dict(reel="12345678", days=7))
    assert result["post"]["story"] == "123_56"
    assert len(result["duplicates"]) == 1 and len(result["campaigns"]) == 1
    assert result["periods"][1]["period"]["until"] < result["periods"][0]["period"]["since"]
    with pytest.raises(ValueError):
        bridge.original(c, "88888888")


def test_read_matching_groups_without_full_targeting_export():
    c = Mock()
    c.settings.meta_ad_account_id = "10000"
    c.settings.meta_page_id = "20000"
    row = dict(id="30000", account_id="10000", campaign_id="40000", status="PAUSED",
               promoted_object={"page_id":"20000"}, targeting={"age_min":22, "custom_audiences":[{"id":"secret"}]})
    c._request.return_value = row
    result = dict(duplicates=[dict(adset_id="30000", campaign_id="40000")])
    bridge.matching_groups(c, result)
    assert c._request.call_args.args == ("GET", "/30000")
    assert result["audiences"]["30000"]["age_min"] == 22
    assert result["configured"] == {"30000":"PAUSED"}
    assert "secret" not in json.dumps(result)
    with patch.dict(row, account_id="22222"), pytest.raises(ValueError):
        bridge.matching_groups(c, result)


def test_delivery_separate_breakdowns_and_attribution():
    period = dict(since="2026-01-01", until="2026-01-02")
    c = Mock(ad_account_id="act_123")
    row = dict(adset_id="demo", date_start=period["since"], date_stop=period["until"],
               spend="100", age="35-44", publisher_platform="facebook", platform_position="feed",
               actions=[{"action_type":"onsite_conversion.purchase","1d_click":"1","value":"2"}])
    c._request.return_value = dict(data=[row, dict(row, adset_id="foreign")])
    assert bridge.delivery(c, period, {"demo"}, "age", "unified") == [
        ["demo","35-44","100","2",None,None]]
    assert c._request.call_args.args[0] == "GET"
    assert bridge.delivery(c, period, {"demo"}, "publisher_platform,platform_position", "1d_click") == [
        ["demo","facebook","feed","100","1",None,None]]
    assert "use_unified_attribution_setting" not in c._request.call_args.kwargs["params"]
    with pytest.raises(ValueError):
        bridge.delivery(c, dict(period, until="2026-01-03"), {"demo"}, "age", "unified")


def test_new_draft_only_writes_paused_children_and_exact_story(monkeypatch):
    from app.jc_reel_draft import draft
    for key, val in dict(META_AD_ACCOUNT_ID="10000", META_PAGE_ID="20000", META_ACCESS_TOKEN="fake",
                         META_API_VERSION="v22.0").items():
        monkeypatch.setenv(key, val)
    p = dict(status="PAUSED", destination="MESSENGER", account="10000", page="20000", reel="345678",
             story="20000_567891", sources=["30555"], budget=123000, sku="JCV001", media_owner="Test",
             template="Chào JC")
    client = bridge.client_for(p)
    client.resolve_post = Mock(return_value=SimpleNamespace(object_story_id=p["story"], video_id=p["reel"],
                                page_id=p["page"], message_text="#JCV001 #Daily"))
    items = {"/act_10000": dict(id="act_10000", currency="VND", account_status=1),
             "/20000": dict(id="20000"), "/act_10000/ads": dict(data=[]),
             "/30555": dict(id="30555", account_id="10000", name="Demo | Audience",
               destination_type="MESSAGING_INSTAGRAM_DIRECT_MESSENGER", optimization_goal="MESSAGING_PURCHASE_CONVERSION",
               promoted_object={"page_id": "20000"}, targeting={"geo_locations": {"countries": ["TH"]}})}
    writes = []
    def request(method, path, **kwargs):
        if method == "GET" and path.endswith("/previews"):
            return {"data": [{"body": "<button>Send message</button>"}]}
        if method == "GET":
            return items[path]
        writes.append((method, path, kwargs["data"]))
        node = str(80000 + len(writes))
        items["/" + node] = dict(kwargs["data"], id=node, account_id="10000")
        if path.endswith("adcreatives"):
            items["/"+node].update(video_id=p["reel"], call_to_action_type=kwargs["data"]["call_to_action"]["type"])
        if path.endswith("/ads"):
            items["/" + node]["creative"] = {"id": kwargs["data"]["creative"]["creative_id"]}
        return {"id": node}
    client._request = request
    for bad in (dict(status="ACTIVE"), dict(story="20000_10"), dict(sku="JCV002"), dict(budget=-1),
                dict(destination="WEBSITE"), dict(sources=["30555", "30555"])):
        assert draft(client, dict(p, **bad))["verified"] is False
        assert not writes
    items["/act_10000/ads"]["data"] = [{"creative": {"effective_object_story_id": p["story"]}}]
    assert draft(client, p)["blocked"] == "duplicates"
    assert not writes
    items["/act_10000/ads"]["data"] = []
    result = draft(client, p)
    assert result["verified"], result
    assert result["ad_name"].endswith("|Test")
    assert [x[:2] for x in writes] == [("POST", "/act_10000/" + e)
                                     for e in ("campaigns", "adcreatives", "adsets", "ads")]
    assert all("PAUSED" == obj["status"] for _, path, obj in writes if not path.endswith("creatives"))
    assert writes[0][2]["daily_budget"] == p["budget"]
    assert writes[1][2]["object_story_id"] == p["story"]
    assert "object_story_spec" not in writes[1][2]
    assert writes[2][2]["destination_type"] == "MESSENGER"
    assert writes[2][2]["campaign_id"] == "80001" and writes[3][2]["adset_id"] == "80003"
    assert writes[2][2]["attribution_spec"] == [{"event_type": "CLICK_THROUGH", "window_days": 1}]
    resume = dict(p, resume="a"*32, partial={"campaign": "80001", "creative": "80002"})
    items["/80001/adsets"] = {"data": [{"id": "80003"}]}
    assert draft(client, resume)["stage"] == "verify_empty"
    assert len(writes) == 4
    items["/80001/adsets"] = {"data": []}
    assert draft(client, dict(resume, budget=500000))["stage"] == "verify_campaign"
    assert len(writes) == 4
    for missing in (None, "NO_BUTTON", "SHOP_NOW"):
        with patch.dict(items["/80002"], call_to_action_type=missing):
            failed = draft(client, resume)
            assert not failed["verified"] and failed["stage"] == "verify_creative" and len(writes) == 4
    assert draft(client, resume)["verified"]
    assert [w[1] for w in writes[4:]] == ["/act_10000/adsets", "/act_10000/ads"]
    assert writes[4][2]["campaign_id"] == "80001" and writes[5][2]["creative"]["creative_id"] == "80002"
    fix = dict(p, repair="b"*32, partial={"campaign":"80001","creative":"80002","adset":"80003"})
    items["/80002"]["call_to_action_type"] = None
    items["/80003/ads"] = {"data":[{"id":"80004"}]}
    assert draft(client,fix)["stage"]=="verify_empty_adset" and len(writes)==6
    items["/80003/ads"] = {"data":[]}
    result = draft(client,fix)
    assert result["verified"] and result["cta"]=="MESSAGE_PAGE"
    assert [w[1] for w in writes[6:]] == ["/act_10000/adcreatives", "/act_10000/ads"]
    assert writes[6][2]["call_to_action"]=={"type":"MESSAGE_PAGE","value":{"app_destination":"MESSENGER"}}
    assert writes[7][2]["adset_id"]=="80003"
    with patch("app.jc_reel_draft.feed_buttons",return_value={"confirmed":False}):
        pending=draft(client,p)
        assert not pending["verified"] and pending["stage"]=="verify_cta_preview"
        assert len(pending["created"]["ads"])==1 and writes[-1][2]["status"]=="PAUSED"


def test_greeting_compares_content_id_and_separate_followup():
    import app
    from pathlib import Path
    config = json.loads((Path(app.__file__).resolve().parents[1] / "config" /
                         "message_templates.json").read_text(encoding="utf-8-sig"))
    raw = config["templates"][config["default_template_name"]]["creative_patch"]["page_welcome_message"]
    assert bridge.greeting_check(json.dumps(raw))["complete_match"]
    assert bridge.greeting_check(raw)["match"]
    assert not bridge.greeting_check(dict(raw,template_id="wrong"))["match"]
    assert not bridge.greeting_check("bad")["match"]
    assert not bridge.greeting_check(dict(raw,reengagement={"text":"other"}))["reminder_matches"]
    raw["text_format"]["message"]["text"] = "different"
    assert not bridge.greeting_check(raw)["match"]
    assert "different" not in json.dumps(bridge.greeting_check(raw))


def test_creative_summary_does_not_return_messages_or_links():
    c = Mock()
    c.settings.meta_ad_account_id = "12345"
    c._request.return_value = dict(id="22222",account_id="12345",call_to_action_type="MESSAGE_PAGE",
        page_welcome_message="private", asset_feed_spec={"call_to_actions": [
            {"type":"MESSAGE_PAGE","value":{"app_destination":"MESSENGER","link":"private"}}]})
    summary = bridge.creative_summary(c,"22222")
    assert summary["welcome"] and "private" not in json.dumps(summary)
    assert summary["ctas"] == [("MESSAGE_PAGE","MESSENGER")]
    c.settings.meta_ad_account_id = "54321"
    with pytest.raises(ValueError):
        bridge.creative_summary(c,"22222")


def test_age_and_placement_limited_to_new_group():
    from app.jc_reel_draft import planned_target, verify_target
    audience = dict(age_min=20, age_max=65, age_range=[20, 45], genders=[2],
                    geo_locations={"countries":["TH"]}, targeting_automation={"advantage_audience":1},
                    flexible_spec=[{"interests":[{"id":"101","name":"Sample"}]}])
    options = dict(minimum=23, preferred=[30, 60], placement="facebook_feed",
                   genders=[2], interests=["Sample"])
    for invalid in (dict(minimum=17), dict(preferred=[40, 20]), dict(placement="auto"),
                    dict(status="ACTIVE"), dict(interests=["Different"]), dict(genders=[1])):
        with pytest.raises(ValueError):
            planned_target(audience, dict(options, **invalid))
    chosen = planned_target(audience, options)
    assert "facebook_positions" not in audience and audience["age_range"] == [20, 45]
    assert chosen["age_min"] == 23 and chosen["age_range"] == [30, 60]
    assert verify_target(chosen, chosen)["facebook_positions"] == ["feed"]
    with pytest.raises(ValueError):
        verify_target(dict(chosen, age_range=[20, 45]), chosen)
    with pytest.raises(ValueError):
        verify_target(dict(chosen, publisher_platforms=["facebook","instagram"]), chosen)


def test_extend_verifies_before_writing_and_reuses_original_creative(monkeypatch):
    from app.jc_reel_draft import extend, prepare
    for key, val in dict(META_AD_ACCOUNT_ID="10000", META_PAGE_ID="20000", META_ACCESS_TOKEN="fake",
                         META_API_VERSION="v22.0").items():
        monkeypatch.setenv(key, val)
    p = dict(op="extend_reel", days=5, status="PAUSED", destination="MESSENGER", account="10000",
             page="20000", reel="345678", story="20000_567891", sources=["30555"], label="Sample",
             budget=123000, sku="JCV001", media_owner="Test", template="Chào JC")
    c = bridge.client_for(p)
    post = SimpleNamespace(object_story_id=p["story"], video_id=p["reel"], page_id=p["page"],
                           message_text="#JCV001 #Daily")
    c.resolve_post = Mock(return_value=post)
    plan, ad_name = prepare(p, post)
    p["anchor"] = dict(campaign="40001",adset="40002",ad="40003",creative="40004",
                       name=plan.campaign_name,ad_name=ad_name,previous_label="Old")
    group = dict(account_id="10000", campaign_id="40001", status="PAUSED",
                 destination_type="MESSENGER", optimization_goal="MESSAGING_PURCHASE_CONVERSION",
                 attribution_spec=[{"event_type":"CLICK_THROUGH","window_days":1}],
                 promoted_object={"page_id":"20000"}, targeting={"geo_locations":{"countries":["TH"]}})
    items = {"/act_10000": dict(id="act_10000", currency="VND", account_status=1),
             "/20000":dict(id="20000"), "/30555":dict(group,id="30555",name="Demo - Sample",campaign_id="49999"),
             "/40001":dict(id="40001",account_id="10000",status="PAUSED",daily_budget="123000",
                           objective=plan.objective,name=plan.campaign_name),
             "/40002":dict(group,id="40002",name=plan.campaign_name+" - Old",targeting={"age_min":23}),
             "/40003":dict(id="40003",status="PAUSED",adset_id="40002",creative={"id":"40004"},name=ad_name),
             "/40004":dict(id="40004",effective_object_story_id=p["story"],video_id=p["reel"],
                           page_welcome_message="test",call_to_action_type="MESSAGE_PAGE"),
             "/40001/adsets":{"data":[{"id":"40002"}]}, "/40001/ads":{"data":[{"id":"40003"}]},
             "/50001/ads":{"data":[]}}
    items["/act_10000/ads"] = dict(data=[dict(id="40003", campaign_id="40001", adset_id="40002",
                                             effective_status="PAUSED", creative=items["/40004"])])
    writes = []
    def request(method,path,**kwargs):
        if method == "GET" and path.endswith("/previews"):
            return {"data": [{"body": "<button>Send message</button>"}]}
        if method == "GET":
            return items[path]
        writes.append((method,path,kwargs["data"]))
        node = str(50000+len(writes))
        items["/"+node] = dict(kwargs["data"], id=node)
        if path.endswith("/ads"):
            items["/"+node]["creative"]={"id":kwargs["data"]["creative"]["creative_id"]}
        return {"id":node}
    c._request = request
    with patch.object(bridge,"client_for",return_value=c):
        for obj, change in [("/40001",dict(status="ACTIVE")),("/40001",dict(daily_budget="125000")),
                            ("/40002",dict(status="ACTIVE")),("/40003",dict(status="ACTIVE")),
                            ("/40004",dict(video_id="123456")),("/30555",dict(name="Other")),
                            ("/30555",dict(targeting=items["/40002"]["targeting"])),
                            ("/40001/adsets",dict(data=[{"id":"40002"},{"id":"45000"}]))]:
            with patch.dict(items[obj],change):
                assert not bridge.execute(p)["verified"]
                assert not writes
        successful = bridge.execute(p)
    assert successful["verified"] and successful["original_unchanged"] and successful["previews"][0]["confirmed"]
    assert successful["created"] == {"adsets":["50001"],"ads":["50002"],"creatives":[]}
    assert [entry[:2] for entry in writes] == [("POST","/act_10000/adsets"),("POST","/act_10000/ads")]
    assert all(entry[2]["status"]=="PAUSED" and "daily_budget" not in entry[2] for entry in writes)
    assert writes[0][2]["campaign_id"] == "40001"
    assert writes[1][2]["creative"] == {"creative_id":"40004"} and writes[1][2]["adset_id"]=="50001"


def test_message_feed_checks_only_linked_ad():
    c = Mock()
    c.settings.meta_page_id="12345"
    c.settings.meta_ad_account_id="23456"
    p=dict(op="inspect", view="mess_feed", days=1, reference="345678", diagnose="456789",
           reel="567890", story="12345_678901")
    ad=dict(id=p["reference"],account_id="23456",adset_id="70000",status="ACTIVE",
            effective_status="ACTIVE",creative=dict(id=p["diagnose"]))
    group=dict(id="70000",account_id="23456",destination_type="MESSENGER",promoted_object=dict(page_id="12345"))
    cr=dict(id=p["diagnose"],account_id="23456",object_story_id=p["story"],video_id=p["reel"],call_to_action_type="MESSAGE_PAGE")
    cases={"/345678":ad,"/70000":group,"/456789":cr}
    seen=[]
    def get(method,path,params):
        assert method=="GET"
        if path=="/345678/previews":
            seen.append(params["ad_format"])
            return dict(data=[dict(body='<button><span>Gửi tin nhắn</span></button>')])
        return cases[path]
    c._request.side_effect=get
    with patch.object(bridge,"client_for",return_value=c):
        assert bridge.execute(p)["verified"]
        assert seen==["MOBILE_FEED_STANDARD","DESKTOP_FEED_STANDARD"]
        for node,key,bad in ((ad,"account_id","33333"),(group,"destination_type","WEBSITE"),
                             (cr,"object_story_id","12345_00000"),(cr,"video_id","666666")):
            with patch.dict(node,{key:bad}),pytest.raises(ValueError):
                bridge.execute(p)
        assert len(seen)==2
        with patch.dict(cr,call_to_action_type=None):
            assert not bridge.execute(p)["verified"]


def test_feed_never_confirms_from_caption_or_noninteractive_content():
    for raw in ('<p>Send message</p>', '<div>Gửi tin nhắn</div>', '<button>Buy</button>',
                '<script>Send Message</script>', '<button disabled>Send Message</button>',
                '<div hidden><a href="/">Send message</a></div>',
                '<a href="/" style="display: none">Send message</a>', '<input value="Send message">'):
        assert bridge._preview_controls(raw)[0]!="send_message"
    assert bridge._preview_controls('<div role="button" aria-label="ส่งข้อความ"></div>')[0]=="send_message"


def test_feed_only_reads_official_preview_no_credentials(monkeypatch):
    from unittest.mock import MagicMock
    c=Mock()
    reply=MagicMock()
    reply.__enter__.return_value=reply
    reply.status_code=200
    reply.headers={"Content-Type":"text/html"}
    reply.iter_content.return_value=[b'<a href="/"><span>Send Message</span></a>']
    fetch=Mock(return_value=reply)
    monkeypatch.setattr(bridge.requests,"get",fetch)
    def frame(url):
        return dict(data=[dict(body='<iframe src="'+url+'"></iframe>')])
    for url in ["https://example.org/ads/api/preview_iframe.php?d=test",
                "https://www.facebook.com/other?d=test","http://www.facebook.com/ads/api/preview_iframe.php?d=test"]:
        c._request.return_value=frame(url)
        assert not bridge.feed_buttons(c,"345678")["confirmed"]
    fetch.assert_not_called()
    c._request.side_effect=[frame("https://www.facebook.com/ads/api/preview_iframe.php?d=private"),RuntimeError("private")]
    result=bridge.feed_buttons(c,"345678")
    assert result["formats"]["MOBILE_FEED_STANDARD"]=="send_message" and not result["confirmed"]
    assert "private" not in str(result)
    assert fetch.call_args.kwargs==dict(allow_redirects=False,stream=True,timeout=(4,10))


def test_feed_uses_render_fallback_for_unreadable_markups_only():
    c=Mock()
    def get(method, path, params):
        assert method=="GET" and path=="/345678/previews"
        if params.get("render_type")=="FALLBACK":
            return dict(data=[dict(body="<button>Send message</button>")])
        return dict(data=[dict(body="<script>code()</script>")])
    c._request.side_effect=get
    report=bridge.feed_buttons(c,"345678")
    assert report["confirmed"] and len(report["fallback"])==2
    assert set(report["formats"].values())=={"script_only"}
    c._request.side_effect=None
    c._request.return_value=dict(data=[dict(body="<a href='/'>Shop now</a>")])
    assert bridge.feed_buttons(c,"345678")==dict(confirmed=False,fallback={},
            formats={"MOBILE_FEED_STANDARD":"not_confirmed","DESKTOP_FEED_STANDARD":"not_confirmed"})
