"""离线模拟学校周边、门店缓存、景点证据与逐轮提示词。"""
import json
from datetime import date

import pytest

from agent_harness import AgentHarness
from agent_harness.prompts import VACATION_SYSTEM_PROMPT, prompt_for_turn
from agent_harness.tools import _geo, _tencent, _travel_cache, build_default_registry
from agent_harness.tools import hotel_match as hm, travel


@pytest.fixture
def hotels(monkeypatch):
    monkeypatch.setattr(_tencent, "get_map_key", lambda: "test")
    monkeypatch.setattr(hm.live_price, "_china_today", lambda: date(2026, 1, 1))
    rows = [{"title": f"创景路测试酒店{i}", "id": str(i), "category": "住宿服务:酒店",
             "location": {"lat": 22.7 + i * .0005, "lng": 114.39}, "_distance": i * 60}
            for i in range(1, 10)]
    monkeypatch.setattr(_geo, "poi_search", lambda *a, **kw: ({"status": 0, "data": rows}, None))
    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", lambda *a: [])
    monkeypatch.setattr(hm.live_price, "_stayapi_fallback_json", lambda *a, **kw: (None, "offline"))
    offers = [{"name": row["title"], "location": row["location"], "hotel_id": row["id"],
               "total_price_cny": 200 + i} for i, row in enumerate(rows)]
    return offers


def _near(end="2027-01-03", **kw):
    return json.loads(hm.search_nearby_prices("深圳", "22.7,114.39", "2027-01-01", end, **kw))


def test_recommend_vs_nearest_vs_original(hotels, monkeypatch):
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *a: json.dumps({
        "hotels": hotels[4:], "is_live": True, "currency": "CNY", "fetched_at": "test"}))
    assert [x["poi_id"] for x in _near()["results"]] == ["1", "2", "3"]
    rec = _near(prefer_priced=True)
    assert [x["poi_id"] for x in rec["results"]] == ["5", "6", "7"]
    assert (rec["pool_count"], rec["pool_matched"], rec["matched_count"]) == (9, 5, 3)
    pinned = _near(prefer_priced=True, poi_ids=["7", "1", "gone"])
    assert [x["poi_id"] for x in pinned["results"]] == ["7", "1"]
    assert pinned["missing_count"] == 1
    assert _near(poi_ids=["gone"]).get("error")
    assert _near(hotel_name="创景路测试酒店8")["results"][0]["poi_id"] == "8"
    assert _near(hotel_name="创景路测试酒店")["error"]


def test_named_fallback_and_mapping_recheck(hotels, monkeypatch):
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *a: '{"error":"offline", "city_id":38}')
    calls = []
    def candidates(city, words, *args):
        calls.append(words)
        return [{"hotel_id": "1", "query": words[0], "city_id": city}]
    def named(city, hid, word, start, end, *args):
        return [dict(hotels[0], total_price_cny=200 if end.endswith("03") else 400)], "url"
    monkeypatch.setattr(hm.live_price, "keyword_hotel_candidates", candidates)
    monkeypatch.setattr(hm.live_price, "search_named_hotel_rows", named)
    assert _near(limit=1)["results"][0]["quote"]["total_price_cny"] == 200
    assert _near("2027-01-04", limit=1)["results"][0]["quote"]["total_price_cny"] == 400
    assert len(calls) == 1
    hotels[0]["name"] = "其他分店"
    assert _near(limit=1)["matched_count"] == 0
    monkeypatch.setattr(hm.live_price, "_hotel_search", lambda *a: '{"error":"blocked","blocked":true}')
    calls.clear()
    assert _near(limit=1)["matched_count"] == 0 and not calls


def test_expiry_and_disable(monkeypatch):
    _travel_cache.put("hotel", ["x"], {"id": 1}, -1)
    assert _travel_cache.get("hotel", ["x"]) is None
    monkeypatch.setenv("TRAVEL_CACHE_PATH", "")
    _travel_cache.put("hotel", ["x"], {"id": 1}, 60)
    assert _travel_cache.get("hotel", ["x"]) is None


def test_guide_ignores_neighboring_places_and_joins_split_times():
    from agent_harness.tools._poi_evidence import _index_section, _join_lines
    text = "甲馆\n详情>>\n票价70元\n购票入口\n乙馆\n详情>>\n免费"
    assert _index_section(text, "甲馆") == "甲馆\n票价70元"
    assert not _index_section(text, "丙馆")
    assert _join_lines("16:30停止\n进馆,\n17:0\n0\n正式闭馆") == "16:30停止进馆,17:00正式闭馆"


def test_redirects_fall_through_to_direct_sources(monkeypatch):
    from agent_harness.tools import web_search, web_fetch
    monkeypatch.setattr(travel._webimg, "official_pages", lambda *a, **kw: [])
    monkeypatch.setattr(travel, "search", lambda *a, **kw: json.dumps({
        "source": "bing", "results": [{"title": "测试公园", "url": "https://www.bing.com/ck/a?a"}]}))
    monkeypatch.setattr(web_search, "_search_ddgs", lambda *a: [{"url": "https://test.example/park"}])
    def read(url, **kw):
        assert url == "https://test.example/park" and web_fetch.poi_static.get()
        return json.dumps({"content": "测试公园\n淡季\n开放入馆时间：\n8:30\n闭馆时间：\n16:30"})
    monkeypatch.setattr(travel, "fetch", read)
    result = json.loads(travel.poi_info("测试公园", "广州", ["hours"]))
    assert "淡季 闭馆时间：16:30" in result["pages"][0]["facts"]
    assert not web_fetch.poi_static.get()


def test_field_lookup_skips_irrelevant_and_caches_success(monkeypatch):
    log = []
    def search(q, **kw):
        log.append(q)
        return json.dumps({"results": [{"url": "https://test.example/" + k} for k in "abcd"]})
    def fetch(url, **kw):
        return json.dumps({"content": {"a": "其他景区门票12元", "b": "测试馆门票见官网",
                                      "c": "测试馆风景很好", "d": "测试馆成人票60元"}[url[-1]]})
    monkeypatch.setattr(travel, "search", search)
    monkeypatch.setattr(travel, "fetch", fetch)
    monkeypatch.setattr(travel._webimg, "official_pages", lambda *a, **kw: [])
    monkeypatch.setattr(travel, "_locate", lambda *a: pytest.fail("不应定位"))
    monkeypatch.setattr(travel, "_spot_photo", lambda *a: pytest.fail("不应配图"))
    first = json.loads(travel.poi_info("测试馆", "深圳", ["hours", "tickets"]))
    assert first["missing"] == ["hours"]
    assert first["fields"]["tickets"]["sources"][0]["url"].endswith("/d")
    second = json.loads(travel.poi_info("测试馆", "深圳", ["hours", "tickets"]))
    assert second["cached_fields"] == ["tickets"] and len(log) == 3
    other = json.loads(travel.poi_info("测试馆", "北京", ["tickets"]))
    assert not other["cached_fields"]


def test_official_survives_search_failure_and_dates_are_isolated(monkeypatch):
    monkeypatch.setattr(travel, "search", lambda *a, **kw: '{"error":"offline"}')
    monkeypatch.setattr(travel._webimg, "official_pages", lambda *a, **kw: ["https://test.example/"])
    monkeypatch.setattr(travel, "fetch", lambda *a, **kw: json.dumps({
        "content": "测试馆开放时间 09:00-17:00。2027年1月1日临时闭馆。"}))
    def visit(day):
        return json.loads(travel.poi_info("测试馆", "深圳", ["hours"], day))
    assert set(visit("2027-01-01")["fields"]) == {"hours", "notice"}
    assert visit("2027-01-01")["cached_fields"] == ["hours", "notice"]
    next_day = visit("2027-01-02")
    assert not next_day["cached_fields"] and "notice" in next_day["missing"]
    assert "临时闭馆" not in str(next_day["pages"])
    assert "error" in visit("2027-12-32")


def test_routing_preserves_persona_and_restores_prompt(monkeypatch, dummy_config):
    harness = AgentHarness(object(), build_default_registry(), dummy_config)
    harness.set_persona("测试画像")
    monkeypatch.setattr(harness, "_run_turn", lambda text: harness.messages[0].content)
    hotel = harness.run("深技大附近酒店多少钱")
    assert "prefer_priced" in hotel and "测试画像" in hotel and len(hotel) < len(VACATION_SYSTEM_PROMPT)
    poi = harness.run("博物馆门票和开放时间")
    assert "visit_date" in poi and "prefer_priced" not in poi
    assert harness.messages[0].content == harness.system_prompt
    assert prompt_for_turn("帮我规划酒店和景点行程") == VACATION_SYSTEM_PROMPT
    assert prompt_for_turn("那这几家呢") == VACATION_SYSTEM_PROMPT
