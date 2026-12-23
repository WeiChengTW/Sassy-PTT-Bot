"""2026-12 總檢查修正：跨群隔離、收回訊息、備份、旅行日期、私訊權限、週趨勢、徽章、排行榜。"""
import gzip
import sqlite3
import time
from datetime import date, datetime
from types import SimpleNamespace as NS

import pytest

from travel.db import get_conn, init_db, insert_message, mark_unsent, scope_to_group
from travel.migrations import migrate

MIN = 60_000


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "chat.db"))
    init_db()
    migrate()
    return tmp_path


def msg(mid, uid="U1", group="G", text="hi", ts=None, reply=None, name=None):
    insert_message({"line_message_id": mid, "group_id": group, "user_id": uid, "user_name": name or uid,
                    "type": "text", "content": text, "metadata": {}, "reply_to_message_id": reply,
                    "timestamp": ts or int(time.time() * 1000)})


# 1. 跨群隔離
def test_scope_hides_other_groups_dm_and_deleted():
    for g in ("G", "imported:old", "OTHER", "dm"):
        msg(f"m-{g}", group=g, text=f"祕密 {g}")
    msg("gone", text="祕密 收回")
    mark_unsent("gone")
    with get_conn() as conn:
        scope_to_group(conn, "G")
        got = {r[0] for r in conn.execute("SELECT group_id FROM messages")}
    assert got == {"G", "imported:old"}
    with get_conn() as conn:   # 只影響那一條連線
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 5


def test_group_snippets_never_contain_other_groups(monkeypatch):
    import line_bot.bot as B
    monkeypatch.setattr(B, "MAIN_LINE_GROUP_ID", "G")
    old = int(time.time() * 1000) - 3_600_000
    msg("a", group="G", text="上次拉麵超好吃", ts=old)
    msg("b", group="dm", text="拉麵私訊祕密內容", ts=old + 1)
    msg("c", group="OTHER", text="拉麵別群祕密內容", ts=old + 2)
    bot = object.__new__(B.SassyBrain)
    bot._event_inject_ts, bot._person_inject_ts, bot._cached_speakers = {}, {}, ["無此人"]
    bot.group_collection = NS(count=lambda: 0)
    text = "\n".join(bot.get_group_snippets("拉麵"))
    assert "上次拉麵超好吃" in text and "祕密" not in text


# 4. 收回訊息
def test_unsend_clears_db_history_and_vector_memory():
    import line_bot.bot as B
    msg("x1", text="我說錯話了", name="阿明", ts=1000)
    updated = {}
    coll = NS(get=lambda **k: {"ids": ["w1", "w2"], "documents": ["小美: 嗨\n阿明: 我說錯話了", "阿明: 我說錯話了"],
                               "metadatas": [{}, {}]},
              update=lambda ids, documents, metadatas: updated.update({ids[0]: documents[0]}),
              delete=lambda ids: updated.update({ids[0]: None}))
    bot = object.__new__(B.SassyBrain)
    bot.group_collection = coll
    bot._chat_histories = {"G": [{"sender": "阿明", "text": "我說錯話了", "role": "user"},
                                 {"sender": "小美", "text": "嗨", "role": "user"}]}
    bot._handle_unsend("x1")
    with get_conn() as conn:
        r = conn.execute("SELECT content, is_deleted FROM messages WHERE line_message_id='x1'").fetchone()
    assert (r["content"], r["is_deleted"]) == (None, 1)
    assert [t["text"] for t in bot._chat_histories["G"]] == ["嗨"]
    assert updated == {"w1": "小美: 嗨", "w2": None}
    bot._handle_unsend("沒這則")   # 不存在也不出錯


def test_unsend_event_is_registered():
    import line_bot.bot as B
    assert B.UnsendEvent


# 2. 備份
def test_backup_is_restorable_and_rotates(db):
    from travel.backup import backup_db
    msg("m1", text="留著")
    for d in range(1, 5):
        path = backup_db(db / "b", today=date(2026, 12, d), keep=3)
    assert [p.name for p in sorted((db / "b").iterdir())] == [f"chat-2026120{d}.db.gz" for d in (2, 3, 4)]
    restored = db / "r.db"
    restored.write_bytes(gzip.decompress(path.read_bytes()))
    assert sqlite3.connect(restored).execute("SELECT content FROM messages").fetchone()[0] == "留著"


# 5. 旅行日期
def test_trip_dates_are_stored_as_taiwan_midnight():
    from travel.trip_crud import create_trip, get_trip, update_trip
    midnight = 1787846400   # 2026-08-28 00:00 +08:00
    tid = create_trip("G", "t", "x", midnight + 8 * 3600, None, "U1", end_date=midnight + 86400 + 8 * 3600)
    t = get_trip(tid)
    assert (t["start_date"], t["end_date"]) == (midnight, midnight + 86400)
    update_trip(tid, start_date=midnight, end_date=None)
    t = get_trip(tid)
    assert (t["start_date"], t["end_date"]) == (midnight, None)


# 6. 私訊不算群組
def test_dm_is_not_a_group_for_liff():
    from flask import Flask
    from line_bot.liff_api import liff_bp
    msg("d1", uid="Uout", group="dm", text="祕密")
    app = Flask(__name__)
    app.register_blueprint(liff_bp)
    c = app.test_client()
    for headers in ({"X-LIFF-UserId": "Uout", "X-LIFF-GroupId": "dm"}, {"X-LIFF-UserId": "Uout"}):
        assert c.get("/liff/dashboard", headers=headers).status_code == 403


# 7. 週趨勢
def test_weekly_trend_compares_same_point_of_last_week():
    from travel.stats import _compute_weekly_trend
    now = datetime(2027, 1, 5, 12, 0)   # 週二中午；上週跨年
    ts = lambda *a: int(datetime(*a).timestamp() * 1000)
    msg("t1", ts=ts(2027, 1, 4, 9)); msg("t2", ts=ts(2027, 1, 5, 9))
    msg("l1", ts=ts(2026, 12, 28, 9))                       # 上週同期
    msg("l2", ts=ts(2026, 12, 31, 9)); msg("l3", ts=ts(2027, 1, 2, 9))   # 上週後半
    with get_conn() as conn:
        w = _compute_weekly_trend(conn, "G", now=now)
    assert (w["this_week"], w["last_week"], w["last_week_total"], w["growth_percent"]) == (2, 1, 3, 100.0)
    assert len(w["weeks"]) == 8 and w["weeks"][-2] == {"week": "2026-12-28", "count": 3, "active_users": 1}


# 8. 徽章與排行榜
def test_late_participant_still_gets_badge():
    from travel.badges import award_badges_for_trip, get_ended_trips_without_badges
    from travel.trip_crud import add_participants, create_trip, end_trip
    tid = create_trip("G", "t", "x", 1787846400, None, "U1")
    add_participants(tid, ["U1"])
    end_trip(tid)
    award_badges_for_trip(tid)
    assert get_ended_trips_without_badges() == []
    add_participants(tid, ["U2"])
    assert [t["id"] for t in get_ended_trips_without_badges()] == [tid]
    assert [b["user_id"] for b in award_badges_for_trip(tid)] == ["U2"]


def board(bid):
    from travel.leaderboards import get_all_boards
    return next(b for b in get_all_boards("G")["boards"] if b["id"] == bid)


def test_initiator_counts_first_message_after_silence():
    t0 = 1_787_846_400_000
    msg("a", "U1", ts=t0); msg("b", "U2", ts=t0 + MIN); msg("c", "U2", ts=t0 + 2 * MIN)
    msg("d", "U2", ts=t0 + 40 * MIN); msg("e", "U1", ts=t0 + 80 * MIN)
    assert {r["user_id"]: r["value"] for r in board("initiator")["rows"]} == {"U1": 2, "U2": 1}


def test_reply_speed_ignores_replies_after_a_day():
    t0 = 1_787_846_400_000
    for i in range(3):
        msg(f"q{i}", "U1", ts=t0 + i); msg(f"r{i}", "U2", ts=t0 + i + 2 * MIN, reply=f"q{i}")
    msg("late", "U2", ts=t0 + 50 * 3600_000, reply="q0")
    assert board("reply_speed")["rows"][0]["value"] == 2.0


def test_most_replied_ignores_imported_history():
    for i in range(10):
        msg(f"m{i}", "U1"); msg(f"import:{i}", "U1")
    for i in range(5):
        msg(f"r{i}", "U2", reply=f"m{i}")
    assert board("most_replied")["rows"][0]["value"] == 0.5


def test_reconcile_moves_old_messages_to_real_user():
    msg("old", uid="manual:abc", name="阿明")
    with get_conn() as conn:
        conn.execute("INSERT INTO members (group_id,user_id,display_name,resolved) VALUES ('G','manual:abc','阿明',0)")
    msg("new", uid="Ureal", name="阿明")
    with get_conn() as conn:
        assert {r[0] for r in conn.execute("SELECT DISTINCT user_id FROM messages")} == {"Ureal"}
