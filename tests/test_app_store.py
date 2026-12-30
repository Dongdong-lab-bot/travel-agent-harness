"""数据层测试：建库、隔离、检索、产物、记忆。

**这个文件守的是"越权"这条线**。API 层能不能查别人的东西，取决于这里每个
``get_for_user`` / ``list_for_user`` 是否真的带了 ``user_id``。所以断言直接写在
SQL 出口上，而不是只测 API 状态码。
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app import db, store
from app.config import AppConfig


@pytest.fixture
def appdb(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "t.db")
    db.init_db(cfg)
    yield cfg
    db.reset_connections()


@pytest.fixture
def other_user():
    """第二个用户：用来证明"看不见别人的会话"。"""
    with db.tx() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (id, email, nickname, created_at)"
            " VALUES ('u_other','other@x.local','另一个人',0)",
        )
    return "u_other"


# --------------------------------------------------------------------------- #
# 建库
# --------------------------------------------------------------------------- #


def test_init_is_idempotent_and_seeds_the_demo_user(appdb):
    db.init_db(appdb)  # 第二次
    row = db.get_conn().execute(
        "SELECT nickname FROM users WHERE id = ?", (appdb.demo_user_id,)
    ).fetchone()
    assert row["nickname"] == "旅小游体验号"


def test_seed_does_not_overwrite_a_renamed_demo_user(appdb):
    with db.tx() as conn:
        conn.execute("UPDATE users SET nickname = '改过的名字' WHERE id = ?", (appdb.demo_user_id,))
    db.init_db(appdb)
    row = db.get_conn().execute("SELECT nickname FROM users WHERE id = ?", (appdb.demo_user_id,)).fetchone()
    assert row["nickname"] == "改过的名字"


# --------------------------------------------------------------------------- #
# 会话隔离
# --------------------------------------------------------------------------- #


def test_a_conversation_belongs_to_one_user(appdb, other_user):
    conv = store.create_conversation("u_demo", title="深圳两天")

    assert store.get_conversation("u_demo", conv["id"]) is not None
    # 别人拿同一个 id 查不到 —— API 层据此返回 404（不许 403，403 会泄露存在性）
    assert store.get_conversation(other_user, conv["id"]) is None


def test_listing_only_returns_my_own(appdb, other_user):
    store.create_conversation("u_demo", title="我的")
    store.create_conversation(other_user, title="他的")

    mine = store.list_conversations("u_demo")
    assert [c["title"] for c in mine] == ["我的"]


def test_rename_and_delete_are_scoped_to_the_owner(appdb, other_user):
    conv = store.create_conversation("u_demo")
    assert store.rename_conversation(other_user, conv["id"], "偷改") is False
    assert store.delete_conversation(other_user, conv["id"]) is False
    assert store.get_conversation("u_demo", conv["id"])["title"] == "新对话"


def test_soft_delete_hides_it_from_the_list_but_keeps_rows(appdb):
    conv = store.create_conversation("u_demo", title="待删")
    assert store.delete_conversation("u_demo", conv["id"]) is True
    assert store.list_conversations("u_demo") == []
    # 软删只是 archived=1，消息还在（用户可能想恢复）
    assert store.get_conversation("u_demo", conv["id"])["archived"] == 1


# --------------------------------------------------------------------------- #
# 消息
# --------------------------------------------------------------------------- #


def test_seq_increases_and_listing_is_newest_first(appdb):
    conv = store.create_conversation("u_demo")
    a = store.append_message(conv["id"], "user", "第一句")
    b = store.append_message(conv["id"], "assistant", "回答")
    c = store.append_message(conv["id"], "user", "第二句")

    assert (a["seq"], b["seq"], c["seq"]) == (1, 2, 3)
    rows = store.list_messages("u_demo", conv["id"])
    assert [r["seq"] for r in rows] == [3, 2, 1], "倒序取，前端翻转"


def test_messages_of_another_user_are_invisible(appdb, other_user):
    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "user", "私密")
    assert store.list_messages(other_user, conv["id"]) == []
    assert store.get_message(other_user, msg["id"]) is None


def test_meta_round_trips_as_json(appdb):
    conv = store.create_conversation("u_demo")
    msg = store.append_message(
        conv["id"], "assistant", "好了", meta={"tokens": {"total": 12}, "steps": 2}
    )
    back = store.get_message("u_demo", msg["id"])
    assert back["meta"]["tokens"]["total"] == 12


def test_close_stale_running_messages_marks_orphans_as_error(appdb):
    """线程没起来 / 进程重启留下的 running 占位必须收尾（2026-12-21 永远转圈）。"""
    conv = store.create_conversation("u_demo")
    stale = store.append_message(
        conv["id"], "assistant", "", status="running", meta={"run_id": "r_old"}
    )
    done = store.append_message(conv["id"], "assistant", "好了", status="done")

    assert store.close_stale_running_messages() == 1

    back = store.get_message("u_demo", stale["id"])
    assert back["status"] == "error"
    assert back["meta"]["run_id"] == "r_old"  # 原 meta 字段保留
    assert back["meta"]["interrupted"] is True
    assert store.get_message("u_demo", done["id"])["status"] == "done"
    # 幂等：第二次没有可收的
    assert store.close_stale_running_messages() == 0


# --------------------------------------------------------------------------- #
# 搜索
# --------------------------------------------------------------------------- #


def test_chinese_substring_search_works_with_trigram(appdb):
    conv = store.create_conversation("u_demo")
    store.append_message(conv["id"], "user", "深圳技术大学图书馆怎么走")

    hits = store.search_messages("u_demo", "技术大学")
    assert len(hits) == 1
    assert hits[0]["conversation_id"] == conv["id"]


def test_two_character_query_falls_back_to_like(appdb):
    """trigram 按 3 字符切，两字查询必须走 LIKE，否则「西湖」永远搜不到。"""
    conv = store.create_conversation("u_demo")
    store.append_message(conv["id"], "user", "西湖怎么玩")

    assert len(store.search_messages("u_demo", "西湖")) == 1


def test_a_quote_in_the_query_does_not_blow_up(appdb):
    conv = store.create_conversation("u_demo")
    store.append_message(conv["id"], "user", '他说"这里不错"然后走了')

    hits = store.search_messages("u_demo", '"这里不错"')
    assert isinstance(hits, list)  # 不抛就是通过


def test_search_does_not_leak_other_users_messages(appdb, other_user):
    conv = store.create_conversation("u_demo")
    store.append_message(conv["id"], "user", "我的秘密行程")
    assert store.search_messages(other_user, "秘密行程") == []


# --------------------------------------------------------------------------- #
# 产物 / 出处
# --------------------------------------------------------------------------- #


def test_artifacts_are_scoped_and_filterable(appdb, other_user):
    conv = store.create_conversation("u_demo")
    store.add_artifact(conv["id"], None, "itinerary", {"days": 2}, title="深圳")
    store.add_artifact(conv["id"], None, "budget", {"total": 100})

    assert len(store.list_artifacts("u_demo", conv["id"])) == 2
    assert len(store.list_artifacts("u_demo", conv["id"], kind="budget")) == 1
    assert store.list_artifacts(other_user, conv["id"]) == []


def test_citations_are_kept_in_order(appdb):
    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "assistant", "答")
    store.add_citations(
        msg["id"],
        [
            {"tool": "search", "url": "https://a.example/1", "title": "一", "kind": "web"},
            {"tool": "search", "url": "https://b.example/2", "title": "二", "kind": "web"},
        ],
    )
    rows = store.list_citations(msg["id"])
    assert [r["url"] for r in rows] == ["https://a.example/1", "https://b.example/2"]


# --------------------------------------------------------------------------- #
# 画像 / 记忆
# --------------------------------------------------------------------------- #


def test_profile_patch_only_touches_given_fields(appdb):
    store.update_profile("u_demo", {"home_city": "深圳", "transport_pref": "transit"})
    store.update_profile("u_demo", {"home_city": "广州"})
    profile = store.get_profile("u_demo")
    assert profile["home_city"] == "广州"
    assert profile["transport_pref"] == "transit"


def test_companions_is_stored_as_json_object(appdb):
    store.update_profile("u_demo", {"companions": {"with": "family", "count": 3}})
    assert store.get_profile("u_demo")["companions"]["count"] == 3


def test_memory_add_and_delete_are_scoped(appdb, other_user):
    mem = store.add_memory("u_demo", "作息", "喜欢早起")
    assert store.delete_memory(other_user, mem["id"]) is False
    assert len(store.list_memories("u_demo")) == 1
    assert store.delete_memory("u_demo", mem["id"]) is True
    assert store.list_memories("u_demo") == []


def test_inferred_memories_keep_their_source(appdb):
    store.add_memory("u_demo", "爬山", "不太喜欢", source="inferred", confidence=0.6)
    rows = store.list_memories("u_demo")
    assert rows[0]["source"] == "inferred"
    assert rows[0]["confidence"] == 0.6


def test_search_500_messages_stays_under_50ms(appdb):
    """契约 M6 的可执行验收：500 条消息下搜索 < 50ms。

    计时用 ``perf_counter`` 取中位数（跑 5 次），单次抖动不至于让用例变红 ——
    但也别放到慢机器上硬跑：这里的意义是"没有走全表扫描"，不是精确基准。
    """
    import time

    conv = store.create_conversation("u_demo", title="性能")
    now = 0.0
    with db.tx() as conn:
        for i in range(500):
            conn.execute(
                "INSERT INTO messages (id, conversation_id, seq, role, content, status,"
                " meta_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (f"m_perf{i}", conv["id"], i, "user",
                 f"第 {i} 条：想去深圳湾公园看日落" if i % 7 else f"第 {i} 条：杭州西湖怎么走",
                 "done", "{}", now + i),
            )

    timings = []
    for _ in range(5):
        started = time.perf_counter()
        rows = store.search_messages("u_demo", "深圳湾公园", limit=20)
        timings.append((time.perf_counter() - started) * 1000)
    timings.sort()
    assert rows, "500 条里应该能搜到"
    assert timings[len(timings) // 2] < 50, timings


def test_search_finds_two_char_chinese_query(appdb):
    """trigram 索引按 3 字符切，「西湖」这种两字词必须靠 LIKE 兜底。"""
    conv = store.create_conversation("u_demo", title="短词")
    store.append_message(conv["id"], "user", "杭州西湖怎么走最省力")
    hits = store.search_messages("u_demo", "西湖")
    assert hits and "西湖" in hits[0]["snippet"]


# --------------------------------------------------------------------------- #
# 「这张图给用户看过」的记录（跨会话去重靠它）
# --------------------------------------------------------------------------- #


def _photo_row(file="a.jpg", **kw):
    row = {
        "file": file,
        "origin": "https://img.example.com/a.jpg",
        "sha1": "0123456789abcdef",
        "ahash": "003eff3c3c181800",
        "dhash": "0f0f0f0f0f0e0f0f",
        "caption": "深圳湾公园",
        "page": "https://sz.example.com/tour.htm",
        "page_title": "深圳湾公园怎么玩",
        "page_index": 2,
    }
    row.update(kw)
    return row


def test_shown_photos_roundtrip_with_traceability(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id, conv["id"], "m_1", [_photo_row()]
    )
    assert wrote == 1

    got = store.list_shown_photos(appdb.demo_user_id)
    assert len(got) == 1
    # 溯源三件套必须原样带回来：出问题时才能答"哪篇文章第几幅"
    assert got[0]["page_title"] == "深圳湾公园怎么玩"
    assert got[0]["page_index"] == 2
    assert got[0]["sha1"] == "0123456789abcdef"


def test_shown_photos_are_scoped_per_user(appdb, other_user):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_1", [_photo_row()])

    assert store.list_shown_photos(other_user) == []


def test_shown_photos_dedupe_inside_one_batch(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id,
        conv["id"],
        "m_1",
        [_photo_row(), _photo_row(), _photo_row("b.jpg")],
    )
    assert wrote == 2


def test_shown_photos_skip_rows_without_fingerprint(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id,
        conv["id"],
        "m_1",
        [{"file": "", "sha1": ""}, {"caption": "没有文件"}],
    )
    assert wrote == 0


def test_expired_shown_photos_are_pruned_on_write(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_1", [_photo_row()])
    # 往回拨 8 天：超过 SHOWN_TTL_DAYS
    with db.tx() as conn:
        conn.execute(
            "UPDATE shown_photos SET shown_at = shown_at - ?",
            (8 * 86400,),
        )
    assert store.list_shown_photos(appdb.demo_user_id) == []

    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_2", [_photo_row("c.jpg")])
    rows = db.get_conn().execute("SELECT file FROM shown_photos").fetchall()
    assert [r["file"] for r in rows] == ["c.jpg"], "过期行要顺手清掉，别让表无限长"


def test_remember_shown_photos_only_counts_what_the_answer_shows(appdb, monkeypatch):
    """口径：**正文里真的出现**才算看过。工具返回过、模型漏抄，就不算。"""
    from app import runs

    conv = store.create_conversation(appdb.demo_user_id, title="t")
    run = runs.Run(
        run_id="r_1",
        conversation_id=conv["id"],
        user_id=appdb.demo_user_id,
        assistant_message_id="m_1",
    )
    run.artifacts.append(
        {
            "kind": "photos",
            "payload": {
                "photos": [
                    {
                        "url": "/assets/spots/a.jpg",
                        "origin": "https://img/a.jpg",
                        "caption": "深圳湾公园",
                        "page": "https://p/1.htm",
                        "page_title": "第一篇",
                        "page_index": 1,
                    },
                    {"url": "/assets/spots/b.jpg", "origin": "https://img/b.jpg"},
                ]
            },
        }
    )
    runs._remember_shown_photos(run, "深圳湾公园在这儿：![图](/assets/spots/a.jpg)")

    got = store.list_shown_photos(appdb.demo_user_id)
    assert [row["file"] for row in got] == ["a.jpg"]
    assert got[0]["origin"] == "https://img/a.jpg"
    assert got[0]["page_title"] == "第一篇"


# --------------------------------------------------------------------------- #
# 「这张图给用户看过」的记录（跨会话去重靠它）
# --------------------------------------------------------------------------- #


def _photo_row(file="a.jpg", **kw):
    row = {
        "file": file,
        "origin": "https://img.example.com/a.jpg",
        "sha1": "0123456789abcdef",
        "ahash": "003eff3c3c181800",
        "dhash": "0f0f0f0f0f0e0f0f",
        "caption": "深圳湾公园",
        "page": "https://sz.example.com/tour.htm",
        "page_title": "深圳湾公园怎么玩",
        "page_index": 2,
    }
    row.update(kw)
    return row


def test_shown_photos_roundtrip_with_traceability(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id, conv["id"], "m_1", [_photo_row()]
    )
    assert wrote == 1

    got = store.list_shown_photos(appdb.demo_user_id)
    assert len(got) == 1
    # 溯源三件套必须原样带回来：出问题时才能答"哪篇文章第几幅"
    assert got[0]["page_title"] == "深圳湾公园怎么玩"
    assert got[0]["page_index"] == 2
    assert got[0]["sha1"] == "0123456789abcdef"


def test_shown_photos_are_scoped_per_user(appdb, other_user):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_1", [_photo_row()])

    assert store.list_shown_photos(other_user) == []


def test_shown_photos_dedupe_inside_one_batch(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id,
        conv["id"],
        "m_1",
        [_photo_row(), _photo_row(), _photo_row("b.jpg")],
    )
    assert wrote == 2


def test_shown_photos_skip_rows_without_fingerprint(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    wrote = store.add_shown_photos(
        appdb.demo_user_id,
        conv["id"],
        "m_1",
        [{"file": "", "sha1": ""}, {"caption": "没有文件"}],
    )
    assert wrote == 0


def test_expired_shown_photos_are_pruned_on_write(appdb):
    conv = store.create_conversation(appdb.demo_user_id, title="t")
    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_1", [_photo_row()])
    # 往回拨 8 天：超过 SHOWN_TTL_DAYS
    with db.tx() as conn:
        conn.execute(
            "UPDATE shown_photos SET shown_at = shown_at - ?",
            (8 * 86400,),
        )
    assert store.list_shown_photos(appdb.demo_user_id) == []

    store.add_shown_photos(appdb.demo_user_id, conv["id"], "m_2", [_photo_row("c.jpg")])
    rows = db.get_conn().execute("SELECT file FROM shown_photos").fetchall()
    assert [r["file"] for r in rows] == ["c.jpg"], "过期行要顺手清掉，别让表无限长"


def test_remember_shown_photos_only_counts_what_the_answer_shows(appdb, monkeypatch):
    """口径：**正文里真的出现**才算看过。工具返回过、模型漏抄，就不算。"""
    from app import runs

    conv = store.create_conversation(appdb.demo_user_id, title="t")
    run = runs.Run(
        run_id="r_1",
        conversation_id=conv["id"],
        user_id=appdb.demo_user_id,
        assistant_message_id="m_1",
    )
    run.artifacts.append(
        {
            "kind": "photos",
            "payload": {
                "photos": [
                    {
                        "url": "/assets/spots/a.jpg",
                        "origin": "https://img/a.jpg",
                        "caption": "深圳湾公园",
                        "page": "https://p/1.htm",
                        "page_title": "第一篇",
                        "page_index": 1,
                    },
                    {"url": "/assets/spots/b.jpg", "origin": "https://img/b.jpg"},
                ]
            },
        }
    )
    runs._remember_shown_photos(run, "深圳湾公园在这儿：![图](/assets/spots/a.jpg)")

    got = store.list_shown_photos(appdb.demo_user_id)
    assert [row["file"] for row in got] == ["a.jpg"]
    assert got[0]["origin"] == "https://img/a.jpg"
    assert got[0]["page_title"] == "第一篇"


def test_ensure_init_is_a_noop_once_initialised(tmp_path):
    """``ensure_init`` 只能"补建"，不能"顶掉"已有的库。

    它存在的理由：``uvicorn --reload`` 是**另起子进程**，那里没人调过
    ``init_db``，模块级 ``_db_path`` 还是 ``None`` → 所有 ``/api/*`` 全 500
    而首页仍 200（很容易误判成"后端某处写坏了"）。

    但它必须幂等：测试与嵌入式启动常常先 ``init_db(临时库)`` 再
    ``create_app()``，这时要是无条件重建，临时库就被真实库顶掉了 ——
    用例会莫名其妙地读写到 ``data/app.db``。
    """
    first = replace(AppConfig(), db_path=tmp_path / "a.db")
    db.init_db(first)

    second = replace(AppConfig(), db_path=tmp_path / "b.db")
    got = db.ensure_init(second)

    assert got == tmp_path / "a.db"
    assert not (tmp_path / "b.db").exists()

    db.reset_connections()


def test_ensure_init_is_a_noop_once_initialised(tmp_path):
    """``ensure_init`` 只能"补建"，不能"顶掉"已有的库。

    它存在的理由：``uvicorn --reload`` 是**另起子进程**，那里没人调过
    ``init_db``，模块级 ``_db_path`` 还是 ``None`` → 所有 ``/api/*`` 全 500
    而首页仍 200（很容易误判成"后端某处写坏了"）。

    但它必须幂等：测试与嵌入式启动常常先 ``init_db(临时库)`` 再
    ``create_app()``，这时要是无条件重建，临时库就被真实库顶掉了 ——
    用例会莫名其妙地读写到 ``data/app.db``。
    """
    first = replace(AppConfig(), db_path=tmp_path / "a.db")
    db.init_db(first)

    second = replace(AppConfig(), db_path=tmp_path / "b.db")
    got = db.ensure_init(second)

    assert got == tmp_path / "a.db"
    assert not (tmp_path / "b.db").exists()

    db.reset_connections()


# --------------------------------------------------------------------------- #
# 路线几何的归属与清理（P2）
# --------------------------------------------------------------------------- #

GEOM = {"ok": True, "mode": "driving",
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}]}
GKEY = "path|driving|30.600000,104.000000|30.700000,104.100000"


def _put_geom(conv=""):
    return store.geometry_put(
        GKEY, kind="path", mode="driving",
        origin="30.600000,104.000000", destination="30.700000,104.100000",
        payload=GEOM, conversation_id=conv,
    )


def _owner():
    row = db.get_conn().execute(
        "SELECT conversation_id FROM route_geometry WHERE key = ?", (GKEY,)
    ).fetchone()
    return None if row is None else row["conversation_id"]


def test_geometry_remembers_which_conversation_used_it(appdb):
    conv = store.create_conversation("u_demo")
    assert _put_geom(conv["id"]) is True
    assert _owner() == conv["id"]


def test_geometry_owner_moves_to_the_last_reader(appdb):
    """归属 = **最后使用者**。A 看过、B 又看，之后删 B 才该把它清掉。

    几何本身仍然只有一行 —— 归属是"谁最近在用"，不是"谁的副本"。
    """
    a = store.create_conversation("u_demo", title="A")
    b = store.create_conversation("u_demo", title="B")
    _put_geom(a["id"])

    assert store.geometry_get(GKEY, conv=b["id"]) is not None

    assert _owner() == b["id"]
    rows = db.get_conn().execute("SELECT COUNT(*) AS n FROM route_geometry").fetchone()
    assert rows["n"] == 1, "两个会话看同一段路，库里仍然只有一行"


def test_geometry_get_without_conv_keeps_the_owner(appdb):
    """后台 / 老调用不带 conv，不能把归属抹空 —— 抹空那行就永远清不掉了。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])
    store.geometry_get(GKEY)
    assert _owner() == conv["id"]


def test_geometry_put_without_conv_keeps_the_owner(appdb):
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])
    _put_geom("")  # 覆盖一次 payload，归属得留着
    assert _owner() == conv["id"]


def test_hard_delete_clears_the_geometry_it_used(appdb):
    """彻底删聊天 → 库里不留残渣（折线是几 KB 到几十 KB 的 TEXT）。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])

    assert store.delete_conversation("u_demo", conv["id"], hard=True) is True

    assert _owner() is None


def test_soft_delete_keeps_the_geometry(appdb):
    """软删（归档）是可恢复的：折线留着，恢复会话回看历史路线仍然零请求。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])

    store.delete_conversation("u_demo", conv["id"])

    assert _owner() == conv["id"]


def test_init_db_adds_conversation_id_to_an_old_table(tmp_path):
    """老库升级：``CREATE TABLE IF NOT EXISTS`` 不会给已有表加列。

    不补这一步，schema.sql 里那条 ``CREATE INDEX ...(conversation_id)``
    会在**启动时**直接报 "no such column"，服务起不来。
    """
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE route_geometry ("
        " key TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '',"
        " mode TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',"
        " destination TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL,"
        " bytes INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0,"
        " created_at REAL NOT NULL, used_at REAL NOT NULL DEFAULT 0)"
    )
    conn.commit()
    conn.close()

    db.init_db(replace(AppConfig(), db_path=path))
    cols = {
        row["name"]
        for row in db.get_conn().execute("PRAGMA table_info(route_geometry)")
    }
    db.reset_connections()

    assert "conversation_id" in cols


# --------------------------------------------------------------------------- #
# 路线几何的归属与清理（P2）
# --------------------------------------------------------------------------- #

GEOM = {"ok": True, "mode": "driving",
        "points": [{"lat": 30.6, "lng": 104.0}, {"lat": 30.7, "lng": 104.1}]}
GKEY = "path|driving|30.600000,104.000000|30.700000,104.100000"


def _put_geom(conv=""):
    return store.geometry_put(
        GKEY, kind="path", mode="driving",
        origin="30.600000,104.000000", destination="30.700000,104.100000",
        payload=GEOM, conversation_id=conv,
    )


def _owner():
    row = db.get_conn().execute(
        "SELECT conversation_id FROM route_geometry WHERE key = ?", (GKEY,)
    ).fetchone()
    return None if row is None else row["conversation_id"]


def test_geometry_remembers_which_conversation_used_it(appdb):
    conv = store.create_conversation("u_demo")
    assert _put_geom(conv["id"]) is True
    assert _owner() == conv["id"]


def test_geometry_owner_moves_to_the_last_reader(appdb):
    """归属 = **最后使用者**。A 看过、B 又看，之后删 B 才该把它清掉。

    几何本身仍然只有一行 —— 归属是"谁最近在用"，不是"谁的副本"。
    """
    a = store.create_conversation("u_demo", title="A")
    b = store.create_conversation("u_demo", title="B")
    _put_geom(a["id"])

    assert store.geometry_get(GKEY, conv=b["id"]) is not None

    assert _owner() == b["id"]
    rows = db.get_conn().execute("SELECT COUNT(*) AS n FROM route_geometry").fetchone()
    assert rows["n"] == 1, "两个会话看同一段路，库里仍然只有一行"


def test_geometry_get_without_conv_keeps_the_owner(appdb):
    """后台 / 老调用不带 conv，不能把归属抹空 —— 抹空那行就永远清不掉了。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])
    store.geometry_get(GKEY)
    assert _owner() == conv["id"]


def test_geometry_put_without_conv_keeps_the_owner(appdb):
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])
    _put_geom("")  # 覆盖一次 payload，归属得留着
    assert _owner() == conv["id"]


def test_hard_delete_clears_the_geometry_it_used(appdb):
    """彻底删聊天 → 库里不留残渣（折线是几 KB 到几十 KB 的 TEXT）。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])

    assert store.delete_conversation("u_demo", conv["id"], hard=True) is True

    assert _owner() is None


def test_soft_delete_keeps_the_geometry(appdb):
    """软删（归档）是可恢复的：折线留着，恢复会话回看历史路线仍然零请求。"""
    conv = store.create_conversation("u_demo")
    _put_geom(conv["id"])

    store.delete_conversation("u_demo", conv["id"])

    assert _owner() == conv["id"]


def test_init_db_adds_conversation_id_to_an_old_table(tmp_path):
    """老库升级：``CREATE TABLE IF NOT EXISTS`` 不会给已有表加列。

    不补这一步，schema.sql 里那条 ``CREATE INDEX ...(conversation_id)``
    会在**启动时**直接报 "no such column"，服务起不来。
    """
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE route_geometry ("
        " key TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '',"
        " mode TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '',"
        " destination TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL,"
        " bytes INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0,"
        " created_at REAL NOT NULL, used_at REAL NOT NULL DEFAULT 0)"
    )
    conn.commit()
    conn.close()

    db.init_db(replace(AppConfig(), db_path=path))
    cols = {
        row["name"]
        for row in db.get_conn().execute("PRAGMA table_info(route_geometry)")
    }
    db.reset_connections()

    assert "conversation_id" in cols


# --------------------------------------------------------------------------- #
# 路线版本列表（P3）：一次规划 = 一版
# --------------------------------------------------------------------------- #


def _route_artifact(conv_id, message_id, mode="driving"):
    return store.add_artifact(
        conv_id, message_id, "route",
        {"segments": [{"mode": mode,
                       "from": {"lat": 30.6, "lng": 104.0},
                       "to": {"lat": 30.7, "lng": 104.1}}]},
    )


def test_point_shares_route_history_without_creating_a_segment(appdb):
    from app.project import artifact_from_tool

    conv = store.create_conversation("u_demo")["id"]
    first = store.append_message(conv, "assistant", "路线已生成")
    _route_artifact(conv, first["id"])
    second = store.append_message(conv, "assistant", "已标记")
    assert artifact_from_tool("mark_location", '{"error":"not found"}') is None
    art = artifact_from_tool("mark_location", '{"mode":"point","name":"市民中心","location":{"lat":22.54,"lng":114.05}}')
    store.add_artifact(conv, second["id"], art["kind"], art["payload"])
    versions = store.list_route_versions("u_demo", conv)
    assert [(v["no"], v["seg_count"], v["is_point"]) for v in versions] == [
        (1, 1, False), (2, 0, True)
    ]
    assert versions[1]["message_id"] == second["id"]
    assert versions[1]["point_count"] == 1


def test_multiple_points_artifact_counts_markers_and_keeps_version_slot(appdb):
    import json

    from app.project import artifact_from_tool

    payload = {
        "mode": "points",
        "count": 3,
        "points": [
            {"name": "市民中心", "location": {"lat": 22.54, "lng": 114.05}},
            {"name": "深圳湾公园", "location": {"lat": 22.48, "lng": 113.94}},
            {"name": "福田区", "location": {"lat": 22.52, "lng": 114.05}, "region": True},
        ],
    }
    art = artifact_from_tool("mark_location", json.dumps(payload, ensure_ascii=False))
    assert art is not None and art["kind"] == "route"
    assert art["title"].startswith("市民中心") and "3处" in art["title"]

    # 缺坐标的坏产物直接丢掉，不能画出一个空点列表
    bad = {"mode": "points", "points": [{"name": "坏点", "location": {}}, {"name": "x"}]}
    assert artifact_from_tool("mark_location", json.dumps(bad)) is None

    conv = store.create_conversation("u_demo")
    first = store.append_message(conv["id"], "assistant", "路线已生成")
    _route_artifact(conv["id"], first["id"])
    second = store.append_message(conv["id"], "assistant", "标好了")
    store.add_artifact(conv["id"], second["id"], art["kind"], art["payload"])
    versions = store.list_route_versions("u_demo", conv["id"])
    assert [(v["no"], v["seg_count"], v["is_point"], v["point_count"]) for v in versions] == [
        (1, 1, False, 0), (2, 0, True, 3)
    ]


def test_route_versions_number_plans_in_order(appdb):
    """版本粒度是**消息**：同一句话拆成两段（驾车 + 公交）仍然只是第 1 版。"""
    conv = store.create_conversation("u_demo")
    first = store.append_message(conv["id"], "user", "从酒店到机场")
    second = store.append_message(conv["id"], "user", "改成坐地铁")
    _route_artifact(conv["id"], first["id"])
    _route_artifact(conv["id"], first["id"])
    _route_artifact(conv["id"], second["id"])

    versions = store.list_route_versions("u_demo", conv["id"])

    assert [v["no"] for v in versions] == [1, 2]
    assert [v["seg_count"] for v in versions] == [2, 1]
    assert versions[0]["message_id"] == first["id"]
    assert versions[1]["message_id"] == second["id"]


def test_route_versions_are_scoped_to_the_owner(appdb, other_user):
    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "user", "规划")
    _route_artifact(conv["id"], msg["id"])

    assert store.list_route_versions(other_user, conv["id"]) == []


def test_route_versions_skip_artifacts_without_a_message(appdb):
    """挂不到气泡上的产物没法"点按钮看那一版"，不参与编号。"""
    conv = store.create_conversation("u_demo")
    _route_artifact(conv["id"], None)

    assert store.list_route_versions("u_demo", conv["id"]) == []


def _itinerary_artifact(conv_id, message_id, days=1):
    return store.add_artifact(
        conv_id, message_id, "itinerary",
        {"days": days, "itinerary": [{"day": i + 1} for i in range(days)]},
    )


def test_itinerary_versions_number_plans_in_order(appdb):
    """版本粒度是**消息**：一条回复里多排一次只留最后那份，不另起一版。"""
    conv = store.create_conversation("u_demo")
    first = store.append_message(conv["id"], "assistant", "第一版")
    second = store.append_message(conv["id"], "assistant", "改主意后的第二版")
    a1 = _itinerary_artifact(conv["id"], first["id"], days=2)
    _itinerary_artifact(conv["id"], first["id"], days=2)  # 同一条消息里的旧稿
    a2 = _itinerary_artifact(conv["id"], second["id"], days=3)

    versions = store.list_itinerary_versions("u_demo", conv["id"])

    assert [v["no"] for v in versions] == [1, 2]
    assert [v["message_id"] for v in versions] == [first["id"], second["id"]]
    assert [v["days"] for v in versions] == [2, 3]
    assert versions[1]["artifact_id"] == a2["id"]
    # 同一消息下后写入的覆盖前一条，版本编号仍连续
    first_latest = store.list_artifacts("u_demo", conv["id"], kind="itinerary")
    same_msg = [a for a in first_latest if a["message_id"] == first["id"]]
    assert versions[0]["artifact_id"] == same_msg[0]["id"]
    assert versions[0]["artifact_id"] != a1["id"]


def test_itinerary_versions_are_scoped_and_skip_orphans(appdb, other_user):
    conv = store.create_conversation("u_demo")
    msg = store.append_message(conv["id"], "assistant", "规划")
    _itinerary_artifact(conv["id"], msg["id"])
    _itinerary_artifact(conv["id"], None)

    assert len(store.list_itinerary_versions("u_demo", conv["id"])) == 1
    assert store.list_itinerary_versions(other_user, conv["id"]) == []


def test_budget_versions_number_and_keep_last_per_message(appdb, other_user):
    """预算版本粒度同样是消息：同一条回复里多算一次只留最后结果，编号不跳。"""
    conv = store.create_conversation("u_demo")
    first = store.append_message(conv["id"], "assistant", "第一版预算")
    second = store.append_message(conv["id"], "assistant", "更新后的预算")
    a1 = store.add_artifact(conv["id"], first["id"], "budget", {"total": 1000})
    store.add_artifact(conv["id"], first["id"], "budget", {"total": 1500})
    a2 = store.add_artifact(conv["id"], second["id"], "budget", {"total": 2000})
    # 别的 kind 不能混进预算版本
    store.add_artifact(conv["id"], second["id"], "itinerary", {"days": 2})
    # 无消息的孤儿产物不编号
    store.add_artifact(conv["id"], None, "budget", {"total": 9})

    versions = store.list_budget_versions("u_demo", conv["id"])

    assert [v["no"] for v in versions] == [1, 2]
    assert [v["message_id"] for v in versions] == [first["id"], second["id"]]
    assert [v["total"] for v in versions] == [1500, 2000]
    assert versions[0]["artifact_id"] != a1["id"]
    assert versions[1]["artifact_id"] == a2["id"]
    assert store.list_budget_versions(other_user, conv["id"]) == []


# --------------------------------------------------------------------------- #
# 几何的过期清理（P9）
#
# 规则只有一条真的重要：**被产物引用的一律不删**。那是"那次规划的地图"
# 的唯一副本，删了用户回看历史就只能现取，卡片与折线重新错配。
# 无指纹旧键另算一档（它只服务老卡片的现取显示），7 天没用就清。
# --------------------------------------------------------------------------- #

LEGACY_KEY = "transit|transit|22.504090,113.953110|22.478520,113.913370"
FRESH_KEY = LEGACY_KEY + "|a463a6cb4bd8"


def _put_transit(key, *, age_days=0.0, conv=""):
    """落一条公交几何，并把"最后使用时间"推到 ``age_days`` 天前。"""
    import time as _t

    assert store.geometry_put(
        key, kind="transit", mode="transit",
        origin="22.504090,113.953110", destination="22.478520,113.913370",
        payload={"ok": True, "mode": "transit", "legs": [], "options": []},
        conversation_id=conv,
    )
    stamp = _t.time() - age_days * 86400
    db.get_conn().execute(
        "UPDATE route_geometry SET created_at = ?, used_at = ? WHERE key = ?",
        (stamp, stamp, key),
    )


def _geom_keys():
    return {row["key"] for row in db.get_conn().execute("SELECT key FROM route_geometry")}


def test_only_transit_keys_count_as_legacy():
    """``path|mode|起|终`` 也是四段，但那是驾/步/骑的正常通路，不是旧键。"""
    assert store.is_legacy_geometry_key(LEGACY_KEY) is True
    assert store.is_legacy_geometry_key(FRESH_KEY) is False
    assert store.is_legacy_geometry_key(GKEY) is False


def test_sweep_never_deletes_geometry_a_product_still_points_at(appdb):
    conv = store.create_conversation("u_demo")
    _put_transit(FRESH_KEY, age_days=365, conv=conv["id"])
    store.add_artifact(conv["id"], None, "route", {"geometry_key": FRESH_KEY})

    stats = store.geometry_sweep()

    assert FRESH_KEY in _geom_keys()
    assert stats["deleted_stale"] == 0
    assert stats["referenced"] == 1


def test_sweep_deletes_expired_and_unreferenced(appdb):
    conv = store.create_conversation("u_demo")
    _put_transit(FRESH_KEY, age_days=store.GEOMETRY_TTL_DAYS + 5, conv=conv["id"])

    stats = store.geometry_sweep()

    assert FRESH_KEY not in _geom_keys()
    assert stats["deleted_stale"] == 1


def test_sweep_keeps_fresh_geometry(appdb):
    """90 天内用过的留着 —— 清理是"没人再要了"，不是"存久了"。"""
    _put_transit(FRESH_KEY, age_days=3)

    assert store.geometry_sweep()["deleted_stale"] == 0
    assert FRESH_KEY in _geom_keys()


def test_legacy_keys_expire_much_earlier(appdb):
    """无指纹旧键只服务老卡片的现取显示：7 天没用就清，重看时再取一次。"""
    _put_transit(LEGACY_KEY, age_days=store.GEOMETRY_LEGACY_TTL_DAYS + 1)

    stats = store.geometry_sweep()

    assert LEGACY_KEY not in _geom_keys()
    assert stats["deleted_legacy"] == 1


def test_path_geometry_is_not_swept_as_legacy(appdb):
    """驾/步/骑的几何是正常通路，别被"旧键 7 天"这条规则误伤。"""
    _put_geom()

    store.geometry_sweep()

    assert GKEY in _geom_keys()


def test_shown_photos_seed_is_scoped_to_one_conversation(appdb):
    """每个聊天的图片独立：A 会话看过的图不该种进 B 会话（2026-12-18）。"""
    conv_a = store.create_conversation(appdb.demo_user_id, title="a")
    conv_b = store.create_conversation(appdb.demo_user_id, title="b")
    store.add_shown_photos(
        appdb.demo_user_id, conv_a["id"], "m_1", [_photo_row("a.jpg")]
    )

    in_a = store.list_shown_photos(
        appdb.demo_user_id, conversation_id=conv_a["id"]
    )
    in_b = store.list_shown_photos(
        appdb.demo_user_id, conversation_id=conv_b["id"]
    )

    assert [row["file"] for row in in_a] == ["a.jpg"]
    assert in_b == []
    # 不传 conversation_id 时保留"按用户"的旧口径（统计/兼容用）
    assert len(store.list_shown_photos(appdb.demo_user_id)) == 1


def test_stay_versions_number_tables_and_only_accept_lodging_search(appdb):
    import json

    from app.project import artifact_from_tool

    base = {"keyword": "酒店", "table_stage": "nearby",
            "center": {"name": "茂名站", "location": {"lat": 21.65, "lng": 110.94}},
            "radius_meters": 1000,
            "results": [{"name": "维也纳", "address": "某路1号",
                         "location": {"lat": 21.648, "lng": 110.929},
                         "distance_meters": 24.1}]}
    art = artifact_from_tool("search_nearby", json.dumps(base, ensure_ascii=False))
    assert art is not None and art["kind"] == "lodging" and "附近酒店" in art["title"]
    # 公园等非住宿附近搜索不能进住宿表格
    park = dict(base, keyword="公园")
    assert artifact_from_tool("search_nearby", json.dumps(park, ensure_ascii=False)) is None

    conv = store.create_conversation("u_demo")
    first = store.append_message(conv["id"], "assistant", "附近酒店")
    store.add_artifact(conv["id"], first["id"], art["kind"], art["payload"])
    second = store.append_message(conv["id"], "assistant", "报价")
    quoted = dict(base, table_stage="quoted", checkin="2026-12-29",
                  checkout="2026-12-31", nights=2, matched_count=0,
                  results=[dict(base["results"][0], status="暂未查到对应报价")])
    art2 = artifact_from_tool("search_nearby_prices", json.dumps(quoted, ensure_ascii=False))
    assert art2 is not None and art2["kind"] == "lodging" and "住宿报价" in art2["title"]
    store.add_artifact(conv["id"], second["id"], art2["kind"], art2["payload"])
    # 餐食筛选后结果为空但仍是一版有效报价表格
    empty = dict(quoted, results=[], filtered_out=1, meal_filtered=True)
    assert artifact_from_tool("search_nearby_prices", json.dumps(empty, ensure_ascii=False)) is not None

    versions = store.list_stay_versions("u_demo", conv["id"])
    assert [(v["no"], v["count"]) for v in versions] == [(1, 1), (2, 1)]
    assert versions[1]["message_id"] == second["id"]
