"""考研各校筆試日 → 每日推播的內容；全部考完切回畢業倒數。"""
import json
from datetime import date

import line_bot.exam_schedule as X

RAW = {"schools": [
    {"name": "清大", "csie": "exam", "exam": ["2027-01-26"]},
    {"name": "師大", "csie": "exam", "exam": ["2027-01-26"]},
    {"name": "成大", "csie": "exam", "exam": ["2027-01-28"]},
    {"name": "北科大", "csie": "exam", "exam": ["2027-02-21"]},
    {"name": "台科大", "csie": "review", "exam": ["2027-01-25"]},                       # 不考筆試
    {"name": "海大", "csie": "review", "exam": ["2027-03-06"], "examLabel": "面試"},
    {"name": "壞資料", "csie": "exam", "exam": ["not-a-date"]},
    {"name": "沒日期", "csie": "exam", "exam": None},
]}
EXAMS = X.parse_exams(RAW)
GRAD = date(2027, 5, 22)


def plan(d, exams=EXAMS):
    return X.plan_for(d, exams, fallback=None, graduation=GRAD)


def test_parse_groups_by_date_and_drops_review_and_bad_rows():
    assert EXAMS == {date(2027, 1, 26): ["清大", "師大"], date(2027, 1, 28): ["成大"], date(2027, 2, 21): ["北科大"]}


def test_before_first_exam_counts_down_to_it():
    p = plan(date(2026, 12, 24))
    assert (p.kind, p.days, p.event) == ("exam", 33, "考研")
    assert p.header == "📝 考研第一場：清大、師大 1/26（二），還有 33 天"


def test_day_before_reminds_tomorrow():
    assert plan(date(2027, 1, 25)).header == "📝 明天考試：清大、師大 1/26（二）"


def test_exam_day_names_schools_and_next_one():
    p = plan(date(2027, 1, 26))
    assert p.kind == "exam_day" and p.days == 0
    assert p.header == "📝 今天考試：清大、師大\n下一場：成大 1/28（四），還有 2 天"


def test_between_exams_counts_down_to_next():
    assert plan(date(2027, 2, 1)).header == "📝 下一場：北科大 2/21（日），還有 20 天"


def test_last_exam_day_then_back_to_graduation():
    assert plan(date(2027, 2, 21)).header == "📝 今天考試：北科大\n這是最後一場"
    p = plan(date(2027, 2, 22))
    assert (p.kind, p.event, p.days, p.header) == ("countdown", "畢業", 89, "")


def test_graduation_day_and_after():
    assert plan(GRAD).kind == "arrived"
    assert plan(date(2027, 5, 23)) is None          # 過了就不推，不耗額度


def test_fallback_event_used_only_until_it_passes():
    fb = ("考研", date(2027, 1, 26))
    p = X.plan_for(date(2027, 1, 20), {}, fb, GRAD)
    assert (p.event, p.days) == ("考研", 6)
    assert X.plan_for(date(2027, 1, 26), {}, fb, GRAD).kind == "arrived"
    assert X.plan_for(date(2027, 1, 27), {}, fb, GRAD).event == "畢業"


def test_load_uses_cache_when_fetch_fails_or_returns_nothing(tmp_path):
    cache = tmp_path / "c.json"
    assert X.load_exams("u", cache, fetch=lambda u: RAW) == EXAMS
    def boom(u): raise OSError("down")
    assert X.load_exams("u", cache, fetch=boom) == EXAMS
    assert X.load_exams("u", cache, fetch=lambda u: {"schools": []}) == EXAMS
    assert json.loads(cache.read_text(encoding="utf-8"))["schools"]
    assert X.load_exams("u", tmp_path / "none.json", fetch=boom) == {}
    assert X.load_exams("", cache, fetch=boom) == {}
