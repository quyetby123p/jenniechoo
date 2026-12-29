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
