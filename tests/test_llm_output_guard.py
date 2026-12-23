"""LLM 呼叫延遲上限與輸出清理。"""
import pytest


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


def test_llm_client_opens_and_closes_one_client_per_call(monkeypatch):
    """每則訊息都用 asyncio.run 開新 event loop：每次呼叫各開一個 client（不跨 loop 共用），用完一定關閉（不漏連線）。"""
    import asyncio
    from line_bot.bot import _make_llm_client
    c = _make_llm_client("sk-test", "https://example.invalid/v1")
    opened = []
    real = c._new_client

    def track():
        client = real()
        assert client.max_retries == 0

        async def boom(**kw):
            raise RuntimeError("down")
        client.chat.completions.create = boom
        opened.append(client)
        return client
    monkeypatch.setattr(c, "_new_client", track)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            asyncio.run(c.chat.completions.create(model="m", messages=[]))
    assert len({id(x) for x in opened}) == 3
    assert all(x.is_closed() for x in opened)


def _fake_client(content, finish):
    from types import SimpleNamespace as NS

    async def create(**kw):
        return NS(choices=[NS(finish_reason=finish, message=NS(content=content))])
    return NS(chat=NS(completions=NS(create=create)))


def test_call_provider_rejects_truncated_output():
    """finish_reason=length 代表被截斷：deepseek 會只剩「改天」或吐出推理過程（簡體「用户要一句…」），不能送出。"""
    import asyncio
    errors = []
    out = asyncio.run(_brain()._call_provider(_fake_client("用户要一句 PTT 风格吐槽", "length"), "m",
                                              [{"role": "user", "content": "x"}], "FALLBACK", errors=errors))
    assert out is None
    assert errors and "truncated" in str(errors[-1])


def test_call_provider_accepts_complete_output():
    import asyncio
    out = asyncio.run(_brain()._call_provider(_fake_client("陳諾威你先講清楚", "stop"), "m",
                                              [{"role": "user", "content": "x"}], "FALLBACK"))
    assert out == "陳諾威你先講清楚"


def test_generate_default_token_budget_leaves_room_for_reasoning():
    """推理模型的思考也算在輸出上限裡；128 讓 deepseek 常常想到一半就被截斷（實測一句要 139–289 token）。"""
    import inspect
    from line_bot.bot import SassyBrain
    for fn in (SassyBrain._generate_with_fallback, SassyBrain._call_provider):
        assert inspect.signature(fn).parameters["max_tokens"].default >= 1024


def test_sanitize_strips_wrapping_quotes():
    b = _brain()
    assert b._sanitize_response("「安全帽音響王你先講清楚」") == "安全帽音響王你先講清楚"
    assert b._sanitize_response('"陳諾威你先講清楚"') == "陳諾威你先講清楚"
    assert b._sanitize_response("他說「好」就走了") == "他說「好」就走了"


def test_system_prompt_requires_traditional_chinese():
    from line_bot.bot import SYSTEM_PROMPT
    assert "繁體中文" in SYSTEM_PROMPT


def test_call_provider_converts_simplified_to_traditional():
    """備援 deepseek 偶爾無視「繁體中文」指示回簡體；所有 LLM 輸出在源頭轉成台灣繁體。"""
    import asyncio
    out = asyncio.run(_brain()._call_provider(_fake_client("剩49天还在滑选举新闻，看起来有在准备", "stop"), "m",
                                              [{"role": "user", "content": "x"}], "FALLBACK"))
    assert out == "剩49天還在滑選舉新聞，看起來有在準備"


def test_traditional_text_unchanged():
    from line_bot.bot import _to_traditional
    t = "陳諾威你先講清楚，這群已經從開箱文進化成事故鑑識報告了啦，iPhone 12 撐到 2026 😂"
    assert _to_traditional(t) == t
