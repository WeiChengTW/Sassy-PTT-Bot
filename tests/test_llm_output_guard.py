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


def test_primary_key_rotation_shares_one_time_budget(monkeypatch):
    """換 key 共用同一個時間預算：預算用完就不再試下一把 key，直接 fallback（實測 3 把 key 各卡 ~25s 拖到 81 秒）。"""
    import asyncio
    import line_bot.bot as B
    monkeypatch.setattr(B, "_MIN_KEY_ATTEMPT_SECONDS", 0.05)
    brain = _brain()
    brain.primary_clients = ["k1", "k2", "k3"]
    brain.primary_client = "k1"
    brain.primary_model = "m"
    brain.fallback_client = "fb"
    brain.fallback_model = "fbm"
    calls = []

    async def fake_call(client, model, messages, tag, max_tokens=128, timeout=1.0, errors=None, retry_429=True):
        calls.append((client, timeout))
        if client == "fb":
            return "備援回覆"
        await asyncio.sleep(min(0.2, timeout))
        if errors is not None:
            errors.append(RuntimeError("provider returned empty content"))
        return None

    brain._call_provider = fake_call
    out = asyncio.run(brain._generate_with_fallback([{"role": "user", "content": "x"}], timeout=0.3))
    assert out == "備援回覆"
    primary = [c for c in calls if c[0] != "fb"]
    assert len(primary) == 2                 # 第三把 key 因預算用完被跳過
    assert primary[1][1] <= 0.15             # 第二把只拿到剩餘時間
    assert calls[-1][0] == "fb"


def test_llm_client_is_per_event_loop():
    """每則訊息都用 asyncio.run 開新 event loop；共用同一個 AsyncOpenAI 會拿到上一個 loop 的舊連線 → Connection error。
    同一個 loop 內重用同一個底層 client，不同 loop 各自建新的。"""
    import asyncio
    from line_bot.bot import _make_llm_client
    c = _make_llm_client("sk-test", "https://example.invalid/v1")
    seen = []

    async def grab():
        a, b = c._client(), c._client()
        assert a is b
        assert a.max_retries == 0
        seen.append(a)

    asyncio.run(grab())
    asyncio.run(grab())
    assert seen[0] is not seen[1]
    assert c.max_retries == 0
