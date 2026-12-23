"""測試 llm_keys：key 平均分配與冷卻、哪些錯誤要換 key、聊天路徑的換 key。"""
import asyncio

import pytest

import llm_keys
from llm_keys import is_key_problem, key_pool


@pytest.fixture
def keys(monkeypatch):
    for name in ("CHAT_API_KEY", "ANALYSIS_API_KEY", "JOBS_API_KEY",
                 "CGU_LLM_API_KEY", "CGU_LLM_API_KEY_2", "CGU_LLM_API_KEY_3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHAT_API_KEY", "k-chat")
    monkeypatch.setenv("ANALYSIS_API_KEY", "k-analysis")
    monkeypatch.setenv("JOBS_API_KEY", "k-jobs")
    monkeypatch.setenv("CGU_LLM_API_KEY_2", "k-chat")   # 跟 CHAT 同一把 → 去重


def test_key_pool_dedupes(keys):
    assert sorted(key_pool()) == ["k-analysis", "k-chat", "k-jobs"]


class _Client:
    """假的 SDK client：回固定 token 數，或丟出 error。"""
    def __init__(self, tokens=0, error=None):
        self.tokens, self.error = tokens, error
        self.chat = self.completions = self

    async def create(self, **_):
        if self.error:
            raise self.error
        return type("R", (), {"usage": type("U", (), {"total_tokens": self.tokens})()})()


@pytest.fixture
def clean_state(monkeypatch):
    for name in ("_in_flight", "_cool_until", "_spent"):
        monkeypatch.setattr(llm_keys, name, {})
    monkeypatch.setattr(llm_keys, "_quota_at", None)
    monkeypatch.setattr(llm_keys, "fetch_quota", lambda key: None)


def test_picks_key_with_most_quota_left(clean_state, monkeypatch):
    left = {"a": 2.0, "b": 9.0, "c": 5.0}
    monkeypatch.setattr(llm_keys, "fetch_quota", lambda k: {"usd": 10, "remaining": left[k]})
    assert llm_keys.balanced(["a", "b", "c"]) == ["b", "c", "a"]


def test_quota_is_cached(clean_state, monkeypatch):
    calls = []
    monkeypatch.setattr(llm_keys, "fetch_quota", lambda k: calls.append(k))
    for _ in range(5):
        llm_keys.balanced(["a", "b"])
    assert calls == ["a", "b"]


def test_spread_evenly_between_quota_updates(clean_state):
    """查不到額度時，大小不一的請求跑下來三把 key 仍要接近。"""
    pool = ["a", "b", "c"]
    for i in range(60):
        key = llm_keys.balanced(pool)[0]
        asyncio.run(llm_keys.tracked_create(_Client(tokens=5000 if i % 7 == 0 else 300), key))
    spent = [llm_keys._spent[k] for k in pool]
    assert max(spent) - min(spent) <= 5000 * llm_keys.USD_PER_TOKEN + 1e-9


def test_busy_key_is_skipped(clean_state):
    llm_keys._in_flight["a"] = 1
    assert llm_keys.balanced(["a", "b"]) == ["b", "a"]


def test_exhausted_key_cools_down(clean_state, monkeypatch):
    """額度用完的 key 花費不再增加，不冷卻的話會一直被排第一。"""
    with pytest.raises(_StatusErr):
        asyncio.run(llm_keys.tracked_create(_Client(error=_StatusErr(429, "本週額度已用完")), "a"))
    asyncio.run(llm_keys.tracked_create(_Client(tokens=9999), "b"))
    assert llm_keys.balanced(["a", "b"]) == ["b", "a"]
    later = llm_keys.time.monotonic() + llm_keys.QUOTA_COOLDOWN + 1
    monkeypatch.setattr(llm_keys.time, "monotonic", lambda: later)
    assert llm_keys.balanced(["a", "b"]) == ["a", "b"]


def test_timeout_does_not_cool_down(clean_state):
    with pytest.raises(Exception):
        asyncio.run(llm_keys.tracked_create(_Client(error=Exception("Request timed out")), "a"))
    assert llm_keys._cool_until == {} and llm_keys._in_flight["a"] == 0


def test_key_pool_falls_back_to_cgu_keys(monkeypatch):
    for name in ("CHAT_API_KEY", "ANALYSIS_API_KEY", "JOBS_API_KEY", "CGU_LLM_API_KEY_2", "CGU_LLM_API_KEY_3"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CGU_LLM_API_KEY", "only")
    assert key_pool() == ["only"]


class _StatusErr(Exception):
    def __init__(self, code, msg=""):
        super().__init__(msg)
        self.status_code = code


def test_is_key_problem():
    assert is_key_problem(_StatusErr(429))
    assert is_key_problem(_StatusErr(401))
    assert is_key_problem(Exception("本週額度已用完"))
    assert not is_key_problem(Exception("Request timed out"))
    assert not is_key_problem(_StatusErr(500, "upstream error"))


class _FakeClient:
    """chat.completions.create 依序丟出 error 或回 text。"""

    def __init__(self, outcome):
        self.outcome, self.calls = outcome, 0
        self.chat = self
        self.completions = self

    async def create(self, **_):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome

        class R:
            choices = [type("C", (), {"message": type("M", (), {"content": self.outcome})()})()]
        return R()


def _brain(clients, fallback=None):
    from line_bot.bot import SassyBrain
    b = SassyBrain.__new__(SassyBrain)
    b.primary_clients, b.primary_client, b.primary_model = clients, clients[0], "m"
    b.fallback_client, b.fallback_model = fallback, "fb"
    return b


def test_chat_switches_key_on_quota_without_waiting():
    first, second = _FakeClient(_StatusErr(429, "429 rate limit")), _FakeClient("好")
    out = asyncio.run(_brain([first, second])._generate_with_fallback([{"role": "user", "content": "hi"}]))
    assert out == "好"
    assert first.calls == 1          # 還有下一把 key 時不原地重試 429


def test_chat_timeout_goes_straight_to_fallback():
    first, second, fb = _FakeClient(Exception("Request timed out")), _FakeClient("不該用到"), _FakeClient("備援")
    out = asyncio.run(_brain([first, second], fb)._generate_with_fallback([{"role": "user", "content": "hi"}]))
    assert out == "備援"
    assert second.calls == 0
