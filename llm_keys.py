"""CGU 金鑰輪用：所有任務共用同一組 key，每次挑本週剩餘額度最多、目前沒在忙的那把。

剩餘額度來自閘道的 GET /quota（美元，每週一重置），每 QUOTA_TTL 秒在背景更新一次；
兩次更新之間用 token 數粗估花費，讓連續的請求也會分散到各把 key。
遇到額度用完／限流／金鑰無效就換下一把，並讓那把先冷卻。
timeout 或模型本身的錯誤不換 key（換了也一樣），交給呼叫端改用備援供應商。

.env 設定（沒設的會略過，重複的只算一把）：CGU_LLM_API_KEY / _2 / _3；
舊的 CHAT_API_KEY / ANALYSIS_API_KEY / JOBS_API_KEY 仍會併入同一組。
環境變數在呼叫時才讀：以 script 執行時 .env 可能在 import 之後才載入。

看各 key 本週額度：python -m llm_keys
"""
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

CGU_BASE_URL = "https://air.cgu.edu.tw/cgullmapi/v1"
QUOTA_TTL = 600               # 剩餘額度多久更新一次（秒）
QUOTA_TIMEOUT = 3
USD_PER_TOKEN = 5e-6          # 粗估，只用在兩次更新之間
RATE_LIMIT_COOLDOWN = 60      # 每分鐘上限：等下一分鐘
QUOTA_COOLDOWN = 3600         # 額度用完或金鑰無效：一小時後再試

_POOL_ENV = ("CGU_LLM_API_KEY", "CGU_LLM_API_KEY_2", "CGU_LLM_API_KEY_3",
             "CHAT_API_KEY", "ANALYSIS_API_KEY", "JOBS_API_KEY")

_QUOTA_WORDS = ("quota", "insufficient", "額度", "invalid_api_key", "invalid api key")
_KEY_PROBLEM_WORDS = (
    "429", "rate limit", *_QUOTA_WORDS,
    # Gateway 偶發 HTTP 200 但 content 空／截斷；視同該 key/provider 本輪不可用，
    # 讓 chat 任務繼續輪下一把 key，而不是直接落到 fallback。
    "provider returned empty content", "provider returned unusable content",
)

_lock = threading.Lock()
_in_flight: dict[str, int] = {}
_cool_until: dict[str, float] = {}
_spent: dict[str, float] = {}          # 本週已花的美元（最近一次 /quota ＋ 之後的粗估）
_quota_at: float | None = None         # 上次開始更新的時間


def base_url() -> str:
    return os.getenv("CGU_LLM_BASE_URL") or CGU_BASE_URL


def key_pool() -> list[str]:
    """所有可用的 key（去空、去重）。"""
    keys: list[str] = []
    for name in _POOL_ENV:
        k = (os.getenv(name) or "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def fetch_quota(key: str) -> dict | None:
    """閘道回報的本週額度 {"usd": 總額, "remaining": 剩餘, ...}；拿不到回 None。"""
    import httpx
    try:
        r = httpx.get(f"{base_url()}/quota", headers={"Authorization": f"Bearer {key}"}, timeout=QUOTA_TIMEOUT)
        r.raise_for_status()
        q = r.json()["quota"]
        float(q["remaining"]), float(q["usd"])
        return q
    except Exception as e:   # 額度查不到不能影響回覆
        logger.warning(f"[KEYS] 額度查詢失敗: {type(e).__name__}")
        return None


def _refresh(keys: list[str]) -> None:
    for key in keys:
        q = fetch_quota(key)
        if q:
            with _lock:
                _spent[key] = float(q["usd"]) - float(q["remaining"])


def _ensure_fresh(keys: list[str]) -> None:
    """過期就在背景更新；只有第一次（還沒有任何資料）才等一下。"""
    global _quota_at
    now = time.monotonic()
    with _lock:
        if _quota_at is not None and now - _quota_at < QUOTA_TTL:
            return
        first, _quota_at = _quota_at is None, now
    t = threading.Thread(target=_refresh, args=(list(keys),), daemon=True, name="llm-quota")
    t.start()
    if first:
        t.join(QUOTA_TIMEOUT)


def balanced(keys: list[str]) -> list[str]:
    """排出這次的嘗試順序：冷卻中的排最後，其餘先挑沒在忙的，再挑本週花最少的。"""
    if len(keys) > 1:
        _ensure_fresh(keys)
    now = time.monotonic()
    with _lock:
        return sorted(keys, key=lambda k: (
            _cool_until.get(k, 0) > now, _in_flight.get(k, 0), _spent.get(k, 0.0)))


def is_key_problem(err: Exception) -> bool:
    """額度、限流、金鑰無效 → 換別把 key 有意義。"""
    if getattr(err, "status_code", None) in (401, 402, 403, 429):
        return True
    s = str(err).lower()
    return any(w in s for w in _KEY_PROBLEM_WORDS)


async def tracked_create(client, key: str, **create_kwargs):
    """呼叫 chat.completions.create，並記錄這把 key 的花費、忙碌與冷卻狀態。"""
    with _lock:
        _in_flight[key] = _in_flight.get(key, 0) + 1
    tokens = 0
    try:
        resp = await client.chat.completions.create(**create_kwargs)
        tokens = getattr(getattr(resp, "usage", None), "total_tokens", 0) or 0
        return resp
    except Exception as e:
        if is_key_problem(e):
            hard = (getattr(e, "status_code", None) in (401, 402, 403)
                    or any(w in str(e).lower() for w in _QUOTA_WORDS))
            with _lock:
                _cool_until[key] = time.monotonic() + (QUOTA_COOLDOWN if hard else RATE_LIMIT_COOLDOWN)
        raise
    finally:
        with _lock:
            _in_flight[key] -= 1
            _spent[key] = _spent.get(key, 0.0) + tokens * USD_PER_TOKEN


async def cgu_chat(**create_kwargs) -> str:
    """依 balanced() 的順序呼叫 chat.completions；key 的問題換下一把，其他錯誤直接拋出。"""
    from openai import AsyncOpenAI

    last: Exception | None = None
    for key in balanced(key_pool()):
        async with AsyncOpenAI(base_url=base_url(), api_key=key, max_retries=1) as client:
            try:
                resp = await tracked_create(client, key, **create_kwargs)
                return resp.choices[0].message.content or ""
            except Exception as e:
                last = e
                if not is_key_problem(e):
                    raise
    raise last or RuntimeError("沒有可用的 CGU key")


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
    for _i, _k in enumerate(key_pool(), 1):
        _q = fetch_quota(_k)
        print(f"第 {_i} 把：" + (f"本週剩 ${_q['remaining']:.2f} / ${_q['usd']}，{_q.get('resets_at', '')} 重置" if _q else "查不到額度"))
