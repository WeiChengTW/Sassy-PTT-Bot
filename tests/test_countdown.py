"""每日倒數推播：文案、設定與推送流程（日程邏輯見 test_exam_schedule.py）。"""
from datetime import date

import line_bot.bot as B
from line_bot.exam_schedule import Plan


def test_countdown_prompt_uses_event_name():
    p = B._countdown_user_prompt(Plan("exam", "考研", 49), "", "")
    assert "距離考研還有 49 天" in p and "考研倒數" in p and "畢業" not in p


def test_exam_day_and_eve_prompts():
    assert "今天是清大" in B._countdown_user_prompt(Plan("exam_day", "考研", 0, "", "清大"), "", "")
    assert "准考證" in B._countdown_user_prompt(Plan("exam", "考研", 1, "", "清大"), "", "")


def test_fallback_messages():
    assert "49" in B._countdown_fallback_message(Plan("exam", "考研", 49))
    assert "准考證" in B._countdown_fallback_message(Plan("exam_day", "考研", 0))
    assert "畢業" in B._countdown_fallback_message(Plan("arrived", "畢業", 0))


def test_plan_switches_to_graduation_when_event_passed(monkeypatch):
    monkeypatch.setenv("EXAM_SCHEDULE_URL", "")
    monkeypatch.setenv("COUNTDOWN_EVENT", "考研")
    monkeypatch.setenv("COUNTDOWN_DATE", "2027-01-26")
    monkeypatch.setenv("GRADUATION_DATE", "2027-05-22")
    assert B._countdown_plan(date(2027, 1, 20)).event == "考研"
    assert B._countdown_plan(date(2027, 1, 27)).event == "畢業"
    monkeypatch.delenv("COUNTDOWN_EVENT")
    assert B._countdown_plan(date(2027, 1, 20)).event == "畢業"


def _bot(monkeypatch, tmp_path, plan):
    bot = object.__new__(B.SassyBrain)
    bot.line_api, bot.primary_client, bot.fallback_client = object(), None, None
    bot._graduation_state_path = tmp_path / "state.json"
    sent = []
    bot._push_line_with_retry = lambda t: sent.append(t) or True
    monkeypatch.setattr(B, "LINE_GROUP_ID", "Cx")
    monkeypatch.setattr(B, "_countdown_plan", lambda today: plan)
    return bot, sent


def test_push_puts_exam_facts_above_the_joke(monkeypatch, tmp_path):
    bot, sent = _bot(monkeypatch, tmp_path, Plan("exam_day", "考研", 0, "📝 今天考試：清大、師大", "清大、師大"))
    bot.send_daily_graduation_message()
    assert sent[0].startswith("📝 今天考試：清大、師大\n准考證")


def test_nothing_left_means_no_push_and_watchdog_stays_quiet(monkeypatch, tmp_path):
    bot, sent = _bot(monkeypatch, tmp_path, None)
    bot.send_daily_graduation_message()
    bot._watchdog_graduation_push()
    assert sent == [] and bot._load_graduation_state()["status"] == "skipped"
