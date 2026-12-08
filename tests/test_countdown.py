"""每日倒數推播：事件名稱與日期可由 .env 設定（COUNTDOWN_EVENT / COUNTDOWN_DATE）。"""


def test_countdown_prompt_uses_event_name():
    from line_bot.bot import _countdown_user_prompt
    p = _countdown_user_prompt("考研", 49, "", "")
    assert "距離考研還有 49 天" in p
    assert "考研倒數" in p
    assert "畢業" not in p


def test_countdown_fallback_and_done_messages_use_event_name():
    from line_bot.bot import _countdown_fallback_message, _countdown_done_message
    assert "49" in _countdown_fallback_message("考研", 49) and "考研" in _countdown_fallback_message("考研", 49)
    assert "考研" in _countdown_done_message("考研")


def test_countdown_config_reads_env(monkeypatch):
    import importlib
    import line_bot.bot as B
    monkeypatch.setenv("COUNTDOWN_EVENT", "考研")
    monkeypatch.setenv("COUNTDOWN_DATE", "2027-01-26")
    event, d = B._countdown_config()
    assert event == "考研" and d.isoformat() == "2027-01-26"


def test_countdown_config_defaults_to_graduation(monkeypatch):
    import line_bot.bot as B
    monkeypatch.delenv("COUNTDOWN_EVENT", raising=False)
    monkeypatch.delenv("COUNTDOWN_DATE", raising=False)
    monkeypatch.setenv("GRADUATION_DATE", "2027-05-22")
    event, d = B._countdown_config()
    assert event == "畢業" and d.isoformat() == "2027-05-22"
