from unittest.mock import Mock
import json
import pytest
from app import jc_ads_bridge as bridge
from app.jc_performance import events, EVENTS


def test_scoped_daily_reads_only(monkeypatch):
    c = Mock(ad_account_id="act_101")
    c.settings.meta_page_id = "111"
    def get(method,path,params,**kwargs):
        assert method == "GET"
        if path == "/act_101":
            return dict(id="act_101",currency="VND",timezone_name="Asia/Bangkok")
        if path == "/111":
            return dict(id="111")
        if path == "/act_101/insights":
            assert params["use_unified_attribution_setting"] == "true"
            if "breakdowns" in params:
                return dict(data=[])
            assert params["time_increment"]==1
            day = json.loads(params["time_range"])["since"]
            return dict(data=[dict(date_start=day,date_stop=day,ad_id="a",adset_id="g",campaign_id="c",
                    spend="33",impressions="20",actions=[dict(action_type="post_engagement",value="5"),
                    dict(action_type="purchase",value="3"),dict(action_type="onsite_conversion.purchase",value="2")])])
        return dict(data=[{"/act_101/ads":dict(id="a",adset_id="g",status="PAUSED"),
                           "/act_101/adsets":dict(id="g",campaign_id="c",promoted_object={"private":"secret"}),
                           "/act_101/campaigns":dict(id="c",status="PAUSED")}[path]])
    c._request.side_effect=get
    monkeypatch.setattr(bridge,"client_for",lambda _:c)
    output=bridge.execute(dict(op="inspect",days=7,reel="12345678",view="daily_ad"))
    assert output["rows"][0]["actions"] == {"onsite_conversion.purchase":"2","post_engagement":"5"}
    assert output["ads"][0]["status"]=="PAUSED" and "secret" not in str(output)
    assert output["control"][0]["date"]==output["period"]["since"]
    assert "duplicates" not in output and "periods" not in output


def test_do_not_double_count():
    action = dict(action_type="link_click",value="3")
    with pytest.raises(ValueError):
        events({"actions":[action,action]},"actions",EVENTS)
