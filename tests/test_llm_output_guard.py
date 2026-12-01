"""LLM 呼叫延遲上限與輸出清理。"""


def test_llm_client_has_no_sdk_retries():
    """SDK 內建重試會讓單把 key 在 timeout 時卡到 timeout×3；改由換 key／fallback 處理重試。"""
    from line_bot.bot import _make_llm_client
    c = _make_llm_client("sk-test", "https://example.invalid/v1")
    assert c.max_retries == 0


def _brain():
    from line_bot.bot import SassyBrain
    return object.__new__(SassyBrain)


def test_sanitize_strips_stray_foreign_script():
    """模型偶爾在句尾吐出古吉拉特文等無關文字，要在送出前濾掉。"""
    out = _brain()._sanitize_response("這團不是乞丐團是財務互助會吧ેણ")
    assert out == "這團不是乞丐團是財務互助會吧"


def test_sanitize_strips_mixed_scripts_inside():
    out = _brain()._sanitize_response("你這ภาษาไทย操作真的很 مرحبا 離譜")
    assert "ภ" not in out and "م" not in out
    assert out.startswith("你這") and out.endswith("離譜")


def test_sanitize_keeps_chinese_english_emoji_and_symbols():
    text = "Boy 你這 iPhone 12 撐到 2026 年😂，CP 值 100%（真的）"
    assert _brain()._sanitize_response(text) == text
