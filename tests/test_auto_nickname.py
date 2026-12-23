"""自動取綽號：何時檢查、證據把關、評審門檻、保留與汰換。"""
import json
from datetime import date

import line_bot.auto_nickname as an

TODAY = date(2026, 12, 23)
LINES = [{"text": f"好想吃拉麵{i}", "day": f"2026-12-{1 + i:02d}"} for i in range(5)]


def _alias(name, weight=None, seen="2026-12-20", **kw):
    a = {"name": name, "reason": "r", "created": seen, **kw}
    if weight:
        a["weight"] = weight
    return a


def test_due_only_with_enough_new_material():
    assert an.due_for_check(100, 100, None)              # 沒檢查過
    assert not an.due_for_check(500, 59, None)           # 三個月內話太少
    assert not an.due_for_check(500, 500, 13)            # 太近
    assert an.due_for_check(120, 500, 14)
    assert not an.due_for_check(119, 500, 14)
    assert an.due_for_check(40, 60, 30)                  # 話少的人隔久一點也輪得到


def test_score_decays_and_top_weight_lasts():
    assert an.alias_score(_alias("a", 4, "2026-12-23"), TODAY) == 4
    assert an.alias_score(_alias("a", 4, "2026-10-24"), TODAY) == 2      # 60 天剩一半
    assert an.alias_score(_alias("a", 5, "2026-10-24"), TODAY) > 4
    assert an.alias_score(_alias("a", 1, "2020-01-01", pinned=True), TODAY) == float("inf")
    assert an.alias_score(_alias("a", 4, "2026-10-01", last_seen="2026-12-23"), TODAY) == 4


def test_push_replaces_weakest_only_when_better():
    entry = {"aliases": ["偉城"], "auto_aliases": [
        _alias("經典", 5), _alias("釘選", 1, "2020-01-01", pinned=True), _alias("普通", 4, "2026-10-24")]}
    assert not an.push_auto_alias(entry, _alias("更弱", 1), TODAY)
    assert an.push_auto_alias(entry, _alias("新的", 4), TODAY)
    assert [a["name"] for a in entry["auto_aliases"]] == ["經典", "釘選", "新的"]
    assert not an.push_auto_alias(entry, _alias("偉城", 5), TODAY)      # 與手寫外號重複
    assert not an.push_auto_alias(entry, _alias("經典", 5), TODAY)


def test_expired_are_dropped():
    entry = {"auto_aliases": [_alias("過期", None, "2026-10-01"), _alias("還在", 4)]}
    assert an.drop_expired(entry, TODAY)
    assert [a["name"] for a in entry["auto_aliases"]] == ["還在"]
    assert not an.drop_expired(entry, TODAY)


def _raw(*cands):
    return "好的\n" + json.dumps({"candidates": [
        {"name": n, "reason": "常說", "evidence": e} for n, e in cands]}, ensure_ascii=False)


def test_candidates_need_real_recurring_evidence():
    same_day = [{"text": "x", "day": "2026-12-01"}] * 5
    assert [c["name"] for c in an.parse_candidates(_raw(("拉麵通", [0, 1, 2])), LINES, set())] == ["拉麵通"]
    assert an.parse_candidates(_raw(("拉麵通", [0, 1])), LINES, set()) == []          # 則數不夠
    assert an.parse_candidates(_raw(("拉麵通", [0, 88, 99])), LINES, set()) == []     # 編號是編的
    assert an.parse_candidates(_raw(("拉麵通", [0, 1, 2])), same_day, set()) == []    # 同一天的一次性事件
    assert an.parse_candidates(_raw(("好市多試喝清場王", [0, 1, 2])), LINES, set()) == []   # 太長
    assert an.parse_candidates(_raw(("拉麵通", [0, 1, 2])), LINES, {"拉麵通"}) == []   # 撞名
    assert an.parse_candidates(None, LINES, set()) == []


def test_verdict_keeps_only_high_scores():
    cands = [{"name": n, "reason": "r", "evidence": [0, 1, 2]} for n in "甲乙丙"]
    raw = '{"scores": [{"name": "甲", "weight": 3}, {"name": "乙", "weight": 4}, {"name": "丙", "weight": 5}, {"name": "丁", "weight": 5}]}'
    assert [(c["name"], c["weight"]) for c in an.parse_verdict(raw, cands)] == [("丙", 5), ("乙", 4)]


def _setup(monkeypatch, tmp_path, entry, replies):
    import time
    import corpus_config
    from travel.db import get_conn, init_db
    monkeypatch.setenv("DB_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("MAIN_LINE_GROUP_ID", "G")
    path = tmp_path / "aliases.json"
    path.write_text(json.dumps({"甲": entry}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(corpus_config, "ALIASES_FILE_PATH", path)
    init_db()
    now = int(time.time() * 1000)
    with get_conn() as conn:
        for i in range(80):
            conn.execute("""INSERT INTO messages (line_message_id,group_id,user_id,user_name,type,content,timestamp)
                            VALUES (?,?,?,?,?,?,?)""",
                         (f"m{i}", "G", "U1", "甲", "text", "奶龍好笑" if i == 3 else f"好想吃拉麵{i}", now - i * 43200_000))
    calls = []

    async def fake(prompt, temperature=1.0):
        calls.append(prompt)
        r = replies[min(len(calls), len(replies)) - 1]
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(an, "_generate", fake)
    return path, calls


GOOD = [_raw(("拉麵通", [0, 5, 10]), ("湯頭鑑定師", [1, 6, 11])),
        '{"scores": [{"name": "拉麵通", "weight": 5}, {"name": "湯頭鑑定師", "weight": 4}]}']


def test_refresh_writes_and_then_waits(monkeypatch, tmp_path):
    path, calls = _setup(monkeypatch, tmp_path, {"aliases": []}, GOOD)
    assert an.refresh_nicknames(dry_run=True) and "auto_aliases" not in path.read_text(encoding="utf-8")
    calls.clear()
    assert [r["name"] for r in an.refresh_nicknames()] == ["拉麵通", "湯頭鑑定師"]
    entry = json.loads(path.read_text(encoding="utf-8"))["甲"]
    assert entry["auto_aliases"][0]["weight"] == 5 and entry["auto_checked_ms"]
    calls.clear()
    assert an.refresh_nicknames() == [] and calls == []      # 沒有新素材就不再呼叫 LLM


def test_only_one_added_when_quality_exists(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, {"aliases": [], "auto_aliases": [_alias("老梗", 4, date.today().isoformat())]}, GOOD)
    assert [r["name"] for r in an.refresh_nicknames()] == ["拉麵通"]


def test_nothing_worthy_adds_nothing(monkeypatch, tmp_path):
    path, calls = _setup(monkeypatch, tmp_path, {"aliases": []}, ['{"candidates": [], "still_fits": []}'])
    assert an.refresh_nicknames() == [] and len(calls) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["甲"]["auto_checked_ms"]


def test_blocked_keyword_lines_are_left_out(monkeypatch, tmp_path):
    _, calls = _setup(monkeypatch, tmp_path, {"aliases": []}, [an.BlockedKeyword("奶龍"), *GOOD])
    assert an.refresh_nicknames()
    assert "奶龍" in calls[0] and "奶龍" not in calls[1]


def test_blocked_word_is_parsed_from_gateway_error():
    assert an._blocked_word(Exception("{'code': 'content_blocked', 'message': '禁止的關鍵字（自訂：「奶龍」）'}")) == "奶龍"
    assert an._blocked_word(Exception("429 「x」")) is None
