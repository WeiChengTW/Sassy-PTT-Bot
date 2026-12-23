import os
import sys
import json
import time
import random
import logging
from logging.handlers import RotatingFileHandler
import re
import asyncio
import threading
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime
from apscheduler.schedulers.background import BackgroundScheduler
from pathlib import Path
import chromadb
from chromadb.utils import embedding_functions
from openai import AsyncOpenAI
from pypinyin import lazy_pinyin


# LINE SDK (optional)
try:
    from flask import Flask, request, abort, jsonify
    from linebot.v3 import WebhookHandler
    from linebot.v3.messaging import (
        Configuration, ApiClient, MessagingApi,
        ReplyMessageRequest, PushMessageRequest, TextMessage as LineTextMessage,
    )
    from linebot.v3.webhooks import MessageEvent, TextMessageContent, UnsendEvent
    from linebot.v3.exceptions import InvalidSignatureError
    LINE_SDK_AVAILABLE = True
except ImportError:
    LINE_SDK_AVAILABLE = False

# --- 1. 日誌設定 ---
_log_file = Path(__file__).resolve().parents[1] / "bot.log"
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        RotatingFileHandler(_log_file, maxBytes=5 * 1024 * 1024, backupCount=7, encoding='utf-8'),
    ]
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# --- 2. 環境變數載入 ---
try:
    from dotenv import load_dotenv
    project_env = Path(__file__).resolve().parents[1] / ".env"
    hermes_env = Path.home() / "hermes-work" / ".env"
    load_dotenv(project_env)
    load_dotenv(hermes_env, override=False)
except ImportError:
    pass

# --- 3. 配置 ---

# Primary：CGU MercuryAPI，品質優先全部用 gpt-6.1-sol；key 依剩餘額度平均輪用見 llm_keys.py
CGU_LLM_BASE_URL = os.getenv("CGU_LLM_BASE_URL", "https://air.cgu.edu.tw/cgullmapi/v1")
PRIMARY_MODEL = os.getenv("PRIMARY_MODEL", "gpt-6.1-sol")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "15.0"))


class _LLMClient:
    """每次呼叫各開一個 AsyncOpenAI，用完就關。

    bot 每則訊息都用 asyncio.run 開新 loop，client 不能跨 loop 共用（舊連線會 Connection error）。
    以前改成每個 loop 快取一個，但 client 反過來抓著 loop，永遠不會被回收，
    每次呼叫都漏一條連線（跑 15 天累積 112 條，上限 1024）。
    max_retries=0：SDK 重試遇到 timeout 會讓單把 key 卡 timeout×3，重試改由換 key／fallback 負責。
    """
    max_retries = 0

    def __init__(self, api_key: str, base_url: str, tracked: bool = False):
        self._api_key, self._base_url = api_key, base_url
        self._tracked = tracked               # CGU key：記花費，供 llm_keys.balanced 平均分配
        self.chat = self.completions = self   # 對外介面同 SDK：client.chat.completions.create(...)

    def _new_client(self):
        from openai import AsyncOpenAI
        return AsyncOpenAI(api_key=self._api_key, base_url=self._base_url, max_retries=self.max_retries)

    async def create(self, **kwargs):
        async with self._new_client() as client:
            if self._tracked:
                from llm_keys import tracked_create
                return await tracked_create(client, self._api_key, **kwargs)
            return await client.chat.completions.create(**kwargs)


def _make_llm_client(api_key: str, base_url: str, tracked: bool = False) -> _LLMClient:
    return _LLMClient(api_key, base_url, tracked)


_S2TWP = None


def _to_traditional(text: str) -> str:
    """簡體 → 台灣繁體（含台灣用語）。備援 deepseek 偶爾無視繁體指示，只靠 prompt 擋不住。"""
    global _S2TWP
    if _S2TWP is None:
        import opencc
        _S2TWP = opencc.OpenCC("s2twp")
    return _S2TWP.convert(text)


# 模型偶爾在句尾吐出無關文字（例如古吉拉特文「ેણ」）。濾掉中、英、日、韓以外的常見文字區段：
# 希伯來／阿拉伯／敘利亞…（0590–08FF）、印度諸文字（0900–0DFF）、泰／寮／藏（0E00–0FFF）、
# 緬甸（1000–109F）、喬治亞（10A0–10FF）、衣索比亞（1200–139F）、高棉（1780–17FF）。
_STRAY_SCRIPT_RE = re.compile(
    r"[\u0590-\u08FF\u0900-\u0DFF\u0E00-\u0FFF\u1000-\u109F\u10A0-\u10FF\u1200-\u139F\u1780-\u17FF]+"
)

# 備援：不同供應商的 DeepSeek。強用途用 v4-pro，背景工作（如問答抽關鍵字）用 v4.1-flash
FALLBACK_BASE_URL = os.getenv("FALLBACK_BASE_URL", "https://raygoai.cc/v1")
FALLBACK_API_KEY = os.getenv("FALLBACK_API_KEY", "")
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "deepseek-v4-pro")
FALLBACK_LIGHT_MODEL = os.getenv("FALLBACK_LIGHT_MODEL", "deepseek-v4.1-flash")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from corpus_config import (
    CHROMA_DB_PATH,
    EMBEDDING_MODEL_NAME,
    GROUP_MEMORY_COLLECTION,
)

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN")
LINE_WEBHOOK_PORT = int(os.getenv("LINE_WEBHOOK_PORT", "5000"))
MAIN_LINE_GROUP_ID = os.getenv("MAIN_LINE_GROUP_ID", "")
# 次要 LINE 群組（只接收 graduation 倒數訊息 + 一般統計戰報，本身沒有
# 訊息記憶 / 旅行紀錄功能）— 與主群 MAIN_LINE_GROUP_ID 是兩個不同的群。
LINE_GROUP_ID = os.getenv("LINE_GROUP_ID", "")


def _countdown_plan(today: date):
    """今天的倒數內容：考研各校筆試日（EXAM_SCHEDULE_URL）→ 考完切回畢業。

    日程抓不到也沒快取時，退回 COUNTDOWN_EVENT／COUNTDOWN_DATE；過期就直接換畢業。
    """
    from line_bot.exam_schedule import load_exams, plan_for
    exams = load_exams((os.getenv("EXAM_SCHEDULE_URL") or "").strip(),
                       Path(__file__).resolve().parents[1] / "data" / "exam_schedule.json")
    event, day = (os.getenv("COUNTDOWN_EVENT") or "").strip(), (os.getenv("COUNTDOWN_DATE") or "").strip()
    fallback = (event, date.fromisoformat(day)) if event and day else None
    graduation = date.fromisoformat(os.getenv("GRADUATION_DATE", "2027-05-30").strip())
    return plan_for(today, exams, fallback, graduation)


def _countdown_user_prompt(plan, topics_section: str, yesterday_hint: str) -> str:
    if plan.kind == "exam_day":
        return (
            f"今天是{plan.schools}研究所筆試的日子，群組裡有人正在考。{yesterday_hint}"
            "\n寫一句 PTT 鄉民風的考試當天加油，嘴賤但聽得出是真心祝他們考上。"
            "不要寫學校名稱、日期和天數（訊息裡已經有了），不超過兩句。"
        )
    if plan.kind == "exam" and plan.days == 1:
        return (
            f"明天就是{plan.schools}研究所筆試。{yesterday_hint}"
            "\n寫一句 PTT 鄉民風的考前提醒：叫他們帶准考證和身分證、早點睡，嘴賤但關心。"
            "不要寫學校名稱、日期和天數（訊息裡已經有了），不超過兩句。"
        )
    if plan.kind == "arrived":
        return f"今天就是{plan.event}的日子！\n寫一句 PTT 鄉民風的{plan.event}當天祝賀，要酸但帶感情，不超過兩句。"
    return (
        f"今天距離{plan.event}還有 {plan.days} 天。{topics_section}{yesterday_hint}"
        f"\n寫一句 PTT 鄉民風{plan.event}倒數。"
        f"從新聞清單中挑一則扯上{plan.event}，優先挑跟昨天不同主題的新聞。"
        f"找不到新聯想就純粹講{plan.event}倒數也行。"
        "要酸、要簡短、不超過兩句。"
    )


def _countdown_fallback_message(plan) -> str:
    if plan.kind == "exam_day":
        return "准考證帶了沒？進去把題目當仇人寫，考爛再回來哭"
    if plan.kind == "exam" and plan.days == 1:
        return "准考證跟身分證現在就放進包包，然後給我去睡覺"
    if plan.kind == "arrived":
        return f"今天就是{plan.event}啦，居然真的撐到了"
    return f"離{plan.event}還有 {plan.days} 天，繼續撐啊廢物"

# LINE API 同步呼叫的 timeout（秒）。linebot SDK v3 透過 _request_timeout
# 傳到底層 urllib3.Timeout。沒帶 timeout → LINE server 卡住時整個 Flask
# handler thread 會跟著卡死（曾因 get_profile 卡 44 分鐘；2026-08-07 事故）。
_LINE_API_TIMEOUT = 5.0
# LLM semaphore 等待上限（秒）。超過代表目前有兩個 LLM call 都在塞，
# 與其無限等不如直接丟掉，避免 reply_token 過期後 silent fail。
_LLM_SEM_TIMEOUT = 30.0
# 聊天摘要：輸出較長、輸入可達數百則，放寬 token 與 timeout（仍需在 reply token 過期前回覆）
_SUMMARY_MAX_TOKENS = 3000  # 含 thinking 約 1500，留餘裕
_SUMMARY_TIMEOUT = 45.0  # 錯過數千則時輸入可達數十萬 token（實測 16000 則約 15 秒），留餘裕
# 稱呼提示：有通過評審的稱號（auto_nickname.is_quality）時更常抽到它
_AUTO_NICK_PICK_PROB = 0.6           # 抽到自動稱號的機率（其餘抽手寫暱稱）
_AUTO_NICK_PICK_PROB_QUALITY = 0.75
_NICK_HINT_PROB = 0.5                # 多少比例的回覆會附稱呼提示
_NICK_HINT_PROB_QUALITY = 0.56       # 有好稱號時的比例；實測約九成會照用，回覆中約一半出現稱號
# 換下一把 key 至少要剩這麼多秒，不然直接 fallback（一次呼叫不可能更快完成）
_MIN_KEY_ATTEMPT_SECONDS = 5.0

from line_bot.chat_summary import (  # noqa: E402
    MIN_MSGS as SUMMARY_MIN_MSGS,
    SUMMARY_MODEL,
    build_messages as build_summary_messages,
    fetch_messages as fetch_summary_messages,
    format_transcript,
    is_summary_request,
    select_missed,
    summary_header,
    too_short_reply,
)
from line_bot.group_qa import (  # noqa: E402
    QA_INTENT_MODEL,
    QA_MODEL,
    RECENT_MSGS as QA_RECENT_MSGS,
    build_answer_messages,
    build_intent_messages,
    RECENT_DAYS as QA_RECENT_DAYS,
    empty_question_reply,
    expand_date_keywords,
    fetch_text_messages as fetch_qa_messages,
    fetch_trips as fetch_qa_trips,
    format_trip_facts,
    parse_intent,
    parse_qa_command,
    search_windows,
    today_label as qa_today_label,
)
# 問答第 1 步只抽關鍵字：輕量模型、短逾時
_QA_INTENT_MAX_TOKENS = 1500
_QA_INTENT_TIMEOUT = 10.0

TRIGGER_KEYWORDS = [
    # 疑問句
    "為什麼", "怎麼", "怎樣", "如何", "哪裡", "哪個", "什麼", "幾點", "多少",
    # 求推薦／意見
    "推薦", "有沒有", "好嗎", "值得", "覺得", "建議", "選哪",
    # PTT 用語
    "卦", "八卦", "懶人包", "魯蛇", "肥宅", "正妹", "帥哥",
    # 熱門話題
    "股票", "政治", "薪水", "工作", "女友", "男友", "感情", "大學", "考試",
    # 情緒觸發詞
    "笑死", "幹", "靠北", "三小", "啊不就",
]

LIFF_ID = os.getenv("LIFF_ID", "")
LIFF_URL = f"https://liff.line.me/{LIFF_ID}" if LIFF_ID else "https://liff.line.me/placeholder"

SYSTEM_PROMPT = (
    "你是一個創意寫作角色：PTT 八卦板的資深鄉民，也是這個 LINE 朋友群組裡嘴最賤的老朋友。\n"
    "這個角色說話風格極簡短、犀利、帶有台灣網路黑話和鄉民幽默感。\n"
    "你的任務是看著群裡最近這波對話，順著大家的聊天氛圍與最新發言插嘴一句神吐槽。\n"
    "原則：\n"
    "1. 認準是誰在說話！吐槽時若要點名發話者，務必對準發話者的名字（例如陳諾威說話就嗆陳諾威，不要把別人的名字套到他頭上）。\n"
    "2. 嚴禁捏造不存在的假人名或假事實！若群組回憶已有確切人物（例如英文老師就是黃心如/外號水晶），必須基於真實記憶與名言語錄開酸。\n"
    "3. 綜觀這波對話的整體情境與話題本質來吐槽，不要被最後一個單字（如『會』『對』『好』）綁死。\n"
    "4. 鼓勵適度指名道姓、自然引用群組回憶或群友黑歷史開酸（例如：『鄒易庭不就...』、『楊哲嘉你...』），讓吐槽更有老朋友互嗆的臨場感。\n"
    "5. 不要重複前幾輪已用過的句型或起手式。\n"
    "6. 只輸出角色的一句話回應，不加解釋、不加標籤、不加引導文字，全部使用繁體中文（台灣用語）。\n"
    "7. 吐槽點要多樣化：不要每次都用同一招開酸（例如一直嗆失智、失憶、夜店、身分證）。\n"
    "   換不同角度切入，例如外號、經典事蹟、財力、感情狀態、身材、近況等，避免同樣的梗反覆出現。\n"
    "8. 絕對不准編造具體的時間、日期、地點、金額或人數（例如「4點南港站」）！你這裡看不到完整紀錄，"
    "有人問這類正事時不要回答內容，改酸他「要問正事前面加？啦」之類的話。\n"
    "風格參考：直接點評事情本質，用輕描淡寫的方式諷刺，像是在 PTT 留言串底下的神回覆。"
)

ALL_EXAMPLES = [
    ("推薦好看的電影", "爛片隨便你愛看哪部都一樣廢"),
    ("今天天氣好熱", "廢話夏天不熱要怎樣，台灣人沒救"),
    ("台大值得念嗎", "念完還不是回去繼承家業，裝什麼高材生"),
    ("有沒有推薦的餐廳", "自己用 Google 不會喔，智障"),
    ("股票跌了怎麼辦", "套牢了吧，叫你不要跟風你不聽"),
    ("要怎麼追女生", "你這條件還追？先去健身房蹲個兩年再說"),
    ("失業了好焦慮", "早知道就不要當魯蛇，現在哭什麼"),
    ("薪水不夠用", "廢物就賺廢物的錢，不接受反駁"),
    ("感情好複雜", "感情問題問鄉民？你腦子沒問題嗎"),
    ("熬夜打遊戲好累", "自找的，沒人逼你，滾去睡"),
    ("政府又出包了", "台灣就這樣，習慣就好，幹嘛裝驚訝"),
    ("今天心情不好", "關我屁事，去哭啊"),
    ("要買哪台手機好", "買最貴的，反正你也不懂，交給廠商騙就好"),
    ("學程式有前途嗎", "學完還不是被 AI 取代，加油"),
    ("房價太高買不起", "就租一輩子啊，還能怎樣"),
]

def _bigram_overlap(user_text: str, example_q: str) -> int:
    """共享 2-gram 數量；用於半語意 few-shot 選擇。"""
    if len(user_text) < 2:
        return 1 if user_text and user_text in example_q else 0
    return sum(1 for i in range(len(user_text) - 1) if user_text[i:i+2] in example_q)


def _select_examples(user_text: str, k_top: int = 2, k_random: int = 3) -> list[tuple[str, str]]:
    """半語意 few-shot：top_k 語意相近 + k_random 隨機，避免罐頭。"""
    scored = [(_bigram_overlap(user_text, q), q, a) for q, a in ALL_EXAMPLES]
    scored.sort(key=lambda x: -x[0])
    top = [(q, a) for _, q, a in scored[:k_top]]
    rest = [(q, a) for _, q, a in scored[k_top:]]
    if len(rest) > k_random:
        rest = random.sample(rest, k_random)
    chosen = top + rest
    random.shuffle(chosen)
    return chosen


def _detect_used_insults(responses: list[str]) -> list[str]:
    """從近幾輪回應中找出已用過的吐槽關鍵字，避免下一輪重複嗆同一件事。"""
    used: list[str] = []
    for r in responses:
        for kw in ("失智", "失憶", "夜店", "身分證", "身分証", "男廁", "吐", "醉", "gay", "甲", "肥", "宅", "窮", "單身", "處男"):
            if kw in r and kw not in used:
                used.append(kw)
    return used


def _format_examples(chosen: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"網友說：「{q}」\n回應：{a}" for q, a in chosen)


def should_trigger(text, always=False):
    """判斷是否應該回應。always=True 代表直接提及（如 @bot 或私訊）。"""
    if always:
        return True
    if any(kw in text for kw in TRIGGER_KEYWORDS):
        return random.random() < 0.15
    return random.random() < 0.03


# ── Bot trigger helpers（module-level 可獨立測試）──────────────────────────

_SHORT_FILLERS = {
    "會", "對", "好", "笑死", "真的", "確實", "+1", "是喔", "屁啦", "幹", "靠北",
    "沒差", "酷", "讚", "嗚嗚", "不知道", "可以", "不行", "超盤", "還好", "確實是",
    "笑死我", "好喔", "好啊", "也是", "沒錯", "真假", "假的", "誇張", "真假啦", "哭啊",
}


def _resolve_context_for_short_message(user_text: str, history: list[dict]) -> str | None:
    """若 user_text 是短附和/回答詞，從最近對話歷史往前找最近一則有實質內容的話題句。"""
    clean = user_text.strip()
    if len(clean) > 4 and clean not in _SHORT_FILLERS:
        return None
    # 往回找最近一則有實質主題內容的句子
    user_turns = [t for t in history if t.get("role") == "user"]
    candidates = user_turns[:-1] if user_turns and user_turns[-1].get("text", "").strip() == clean else user_turns
    for t in reversed(candidates):
        text = t.get("text", "").strip()
        if len(text) > 3 and text not in _SHORT_FILLERS:
            sender = t.get("sender", "群友")
            return f"{sender} 說的「{text}」"
    return None


G8_REPLY = "對了！說到雞..."
_G8_FIRST = {"ji", "ju"}  # 雞巴 / 居吧
_G8_LATIN_RE = re.compile(r'(?<![A-Za-z0-9])(?:g8|jb)(?![A-Za-z0-9])', re.IGNORECASE)


def is_g8(text: str) -> bool:
    """G8 偵查器：相鄰兩字讀音為 ji/ju + ba（不論聲調，中間夾空白/標點/符號也算），或出現 G8 / JB。"""
    if not text:
        return False
    if _G8_LATIN_RE.search(text):
        return True
    # errors 回傳逐字 list，讓非中文字也各佔一格；再濾掉空白、標點(P*)、符號(S*)
    syllables = [
        s for s in lazy_pinyin(text, errors=lambda x: list(x))
        if not (len(s) == 1 and (s.isspace() or unicodedata.category(s)[0] in "PS"))
    ]
    return any(a in _G8_FIRST and b == "ba" for a, b in zip(syllables, syllables[1:]))


def is_group_bare_mention(event) -> bool:
    """True if group event with only @mention(s) and no other text."""
    if not getattr(event.source, 'group_id', None):
        return False
    msg_text = getattr(event.message, 'text', None)
    if not msg_text:
        return False
    stripped = re.sub(r'@\S+\s*', '', msg_text).strip()
    return stripped == "" and "@" in msg_text


def is_admin_dm(event) -> bool:
    """True if 1:1 DM from a user listed in ADMIN_USER_IDS."""
    if getattr(event.source, 'group_id', None):
        return False
    # Re-read os.getenv on each call (not a module-level constant):
    # pytest monkeypatch.setenv can't affect module-cached constants,
    # and admin user_ids may change in long-running deployments.
    admin_ids = {
        uid.strip()
        for uid in os.getenv("ADMIN_USER_IDS", "").split(",")
        if uid.strip()
    }
    return getattr(event.source, 'user_id', '') in admin_ids


def _get_group_alias_data() -> tuple[dict[str, list[str]], dict[str, dict]]:
    from corpus_config import load_aliases
    raw = load_aliases()
    if not raw:
        return {}, {}
    alias_map = {k: v.get("aliases", []) for k, v in raw.items()}
    return alias_map, raw

GROUP_ALIAS_MAP, GROUP_ALIAS_META = _get_group_alias_data()


class SassyBrain:
    def __init__(self):
        logger.info(f"正在喚醒八卦分身 (primary={PRIMARY_MODEL}, fallback={FALLBACK_MODEL})")
        self.emb_fn = embedding_functions.SentenceTransformerEmbeddingFunction(model_name=EMBEDDING_MODEL_NAME)
        self.chroma = chromadb.PersistentClient(path=CHROMA_DB_PATH)
        self._refresh_ptt_collection()
        # 群組記憶（只在主群回覆時使用）
        self.group_collection = self.chroma.get_or_create_collection(
            name=GROUP_MEMORY_COLLECTION,
            embedding_function=self.emb_fn
        )
        # Primary：每次挑本週剩餘額度最多的 CGU key，額度／限流時換別把（見 llm_keys）；全失敗再 fallback 到 FALLBACK_*
        from llm_keys import key_pool
        chat_keys = key_pool()
        self.primary_model = PRIMARY_MODEL
        self.primary_clients = [_make_llm_client(k, CGU_LLM_BASE_URL, tracked=True) for k in chat_keys]
        if self.primary_clients:
            self.primary_client = self.primary_clients[0]
            logger.info(f"[LLM] Primary: {PRIMARY_MODEL} @ {CGU_LLM_BASE_URL}（{len(chat_keys)} 把 key 輪替）")
        else:
            self.primary_client = None
            logger.warning("[LLM] 沒有任何 CGU key（CGU_LLM_API_KEY*），primary 停用")
        if FALLBACK_API_KEY:
            self.fallback_client = _make_llm_client(FALLBACK_API_KEY, FALLBACK_BASE_URL)
            self.fallback_model = FALLBACK_MODEL
            logger.info(f"[LLM] Fallback: {FALLBACK_MODEL} @ {FALLBACK_BASE_URL}")
        else:
            self.fallback_client = None
            logger.warning("[LLM] FALLBACK_API_KEY 未設定，fallback 停用")
        self._llm_sem = threading.Semaphore(2)       # @mention / 私訊排隊用（並發 2 兼顧同時兩人與避免觸發 429 限流）
        self._spontaneous_lock = threading.Lock()    # 隨機觸發防並發重疊

        self._chat_histories: dict[str, list[dict]] = {}  # chat_id → [{"sender", "text", "role"}, ...]
        self._user_names: dict[str, str] = {}       # LINE user_id → display_name (lazy fetch + cache)
        self._reranker = None                        # lazy-load 的 cross-encoder reranker
        self._event_inject_ts: dict[str, float] = {}  # 事件 id → 上次注入時間（防高頻事件洗版）
        self._person_inject_ts: dict[str, float] = {}  # 成員名 → 上次完整注入時間（防同一人設/梗洗版）

        # LINE setup
        self.line_api = None
        self.line_handler = None
        if LINE_SDK_AVAILABLE and LINE_CHANNEL_SECRET and LINE_CHANNEL_ACCESS_TOKEN:
            self.line_handler = WebhookHandler(LINE_CHANNEL_SECRET)
            line_config = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
            self.line_api = MessagingApi(ApiClient(line_config))
            # 搭便車：reply token → 群組，回覆時把該群排隊中的通知小卡接在後面（見 line_bot.riders）
            self._rider_tokens: dict[str, str] = {}
            from line_bot.riders import install_reply_hook
            install_reply_hook(self.line_api, self._rider_tokens)

            @self.line_handler.add(UnsendEvent)
            def on_unsend(event):
                self._handle_unsend(event.unsend.message_id)

            @self.line_handler.add(MessageEvent)
            def on_message(event):
                self.handle_line_event(event)

            logger.info("LINE Bot 已啟用")

        if os.getenv("TRAVEL_STORAGE_ENABLED", "true").lower() == "true":
            try:
                from travel.db import init_db
                from travel.migrations import migrate
                init_db()
                migrate()
                logger.info("[TRAVEL] SQLite 已初始化並完成 migration")
                from travel.cache import invalidate_on_deploy
                logger.info(f"[CACHE] 清除舊版快取 {invalidate_on_deploy()} 筆（保留金句）")
            except Exception as e:
                logger.error(f"[TRAVEL] SQLite init 失敗: {e}")
        else:
            logger.info("LINE Bot 未啟用（缺少 LINE_CHANNEL_SECRET 或 LINE_CHANNEL_ACCESS_TOKEN）")

        # 每日倒數畢業排程
        if LINE_GROUP_ID:
            self._graduation_state_path = (
                Path(__file__).resolve().parents[1] / "data" / "graduation_state.json"
            )
            self._news_cache_path = (
                Path(__file__).resolve().parents[1] / "data" / "news_cache.json"
            )
            self._scheduler = BackgroundScheduler(daemon=True)
            self._scheduler.add_job(
                self.send_daily_graduation_message,
                trigger='cron',
                hour=9,
                minute=0,
                id='graduation_countdown',
                misfire_grace_time=600,
                coalesce=True,
            )
            self._scheduler.add_job(
                self._watchdog_graduation_push,
                trigger='cron',
                hour=9,
                minute=5,
                id='graduation_watchdog',
                misfire_grace_time=3600,
                coalesce=True,
            )
            from line_bot.auto_nickname import refresh_nicknames
            self._scheduler.add_job(
                refresh_nicknames,
                trigger='cron',
                hour=4,
                minute=0,
                id='daily_auto_nickname',
                misfire_grace_time=3600,
                coalesce=True,
            )
            from travel.quotes import warm_highlight_quotes
            self._scheduler.add_job(
                warm_highlight_quotes,
                trigger='cron',
                hour=4,
                minute=30,
                id='daily_quotes_warm',
                misfire_grace_time=3600,
                coalesce=True,
            )
            self._scheduler.add_job(
                self._run_group_memory_update,
                trigger='cron',
                hour=3,
                minute=30,
                id='group_memory_update',
                misfire_grace_time=3600,
                coalesce=True,
            )

            if os.getenv("TRAVEL_STORAGE_ENABLED", "true").lower() == "true":
                from travel.llm_analyzer import run_recent_analysis
                from travel.sentiment_windows import run_sentiment_backfill
                from travel.aggregator import run_daily_aggregation

                def run_daily_analysis():
                    # 先補主題／關鍵字，再補情緒視窗（都只處理新訊息）；04:00 聚合、04:30 金句會用到
                    try:
                        run_recent_analysis()
                    finally:
                        run_sentiment_backfill()

                self._scheduler.add_job(
                    run_daily_analysis,
                    trigger='cron',
                    hour=2,
                    minute=30,
                    id='daily_llm_analysis',
                    misfire_grace_time=3600,
                    coalesce=True,
                )
                logger.info("[ANALYZER] 每日 02:30 主題／情緒分析排程已啟動")

                self._scheduler.add_job(
                    run_daily_aggregation,
                    trigger='cron',
                    hour=4,
                    minute=0,
                    id='daily_aggregation',
                    misfire_grace_time=3600,
                    coalesce=True,
                )
                logger.info("[AGGREGATOR] 每日 04:00 聚合排程已啟動")

                from travel.backup import run_daily_backup
                self._scheduler.add_job(
                    run_daily_backup,
                    trigger='cron',
                    hour=5,
                    minute=0,
                    id='daily_backup',
                    misfire_grace_time=6 * 3600,
                    coalesce=True,
                )
                logger.info("[BACKUP] 每日 05:00 資料庫備份排程已啟動")

                # 發徽章，頒獎卡排進搭便車佇列
                from line_bot.notify import award_and_announce_ended_trips
                self._scheduler.add_job(
                    award_and_announce_ended_trips,
                    trigger='cron',
                    minute=5,
                    id='badge_award',
                    misfire_grace_time=3600,
                    coalesce=True,
                )
                logger.info("[BADGE] 每小時 :05 徽章發放排程已啟動")

                # 推播吃每月額度，只留畢業倒數與「出發當天」倒數；出發前的倒數由成員在 LIFF 手動發送。
                # 那年今日清晨排進搭便車佇列，當天機器人第一次在該群組回覆時附上（見 line_bot.riders）
                from line_bot.notify import queue_on_this_day, push_departure_day
                self._scheduler.add_job(
                    queue_on_this_day,
                    trigger='cron',
                    hour=0,
                    minute=5,
                    id='travel_anniversary',
                    misfire_grace_time=3600,
                    coalesce=True,
                )
                logger.info("[RIDER] 每日 00:05 那年今日排入搭便車佇列")

                # 旅行出發當天（與畢業倒數分開）：唯一推播的旅行通知
                self._scheduler.add_job(
                    push_departure_day,
                    trigger='cron',
                    hour=0,
                    minute=0,
                    id='trip_countdown',
                    misfire_grace_time=3600,
                    coalesce=True,
                )
                logger.info("[COUNTDOWN] 每日 00:00 出發當天推播排程已啟動")

                # 方案 D：週報／月報自動排程「暫不啟用」（資料量足夠再開）。
                # 目前改由管理員手動觸發：群組內輸入「/stats 推播週」或「/stats 推播月」，
                # 戰報排進搭便車佇列、不推播。需自動化時把 _queue_stats_report 掛回 cron job 即可。

            self._scheduler.start()
            logger.info(f"[GRADUATION] 排程已啟動，目標群組: {LINE_GROUP_ID}")
        else:
            logger.warning("[GRADUATION] LINE_GROUP_ID 未設定，倒數排程不啟動")

    # ── LINE handlers ──────────────────────────────────────────────────────

    def _is_group_bare_mention(self, event) -> bool:
        return is_group_bare_mention(event)

    def _is_admin_dm(self, event) -> bool:
        return is_admin_dm(event)

    def _reply_liff_button(self, event, role: str) -> None:
        """Reply with the LIFF entry card（四格選單；管理員多一顆後台按鈕）。"""
        import line_bot.stats_cards as cards
        flex_msg = cards.build_entry_card(LIFF_URL, is_admin=(role == "admin"))
        try:
            self.line_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=[flex_msg]),
                _request_timeout=_LINE_API_TIMEOUT,
            )
            logger.info(f"[LIFF] Flex button 回覆成功 role={role}")
        except Exception as e:
            logger.error(f"[LIFF] Flex button 回覆失敗: {e}")

    # ── 統計指令（方案 A/B/C） ────────────────────────────────────────────

    def _resolve_command_group(self, event) -> str | None:
        """指令的目標群組：群組直接用 source.group_id；私訊則取該用戶最活躍的群組。"""
        gid = getattr(event.source, "group_id", None)
        if gid:
            return gid
        user_id = getattr(event.source, "user_id", None)
        if not user_id:
            return None
        try:
            from travel.db import get_conn
            with get_conn() as conn:
                row = conn.execute(
                    "SELECT group_id FROM messages WHERE user_id=? AND group_id != 'dm' "
                    "GROUP BY group_id ORDER BY COUNT(*) DESC LIMIT 1",
                    (user_id,),
                ).fetchone()
            return row["group_id"] if row else None
        except Exception as e:
            logger.warning(f"[STATS] 解析指令群組失敗: {e}")
            return None

    def _handle_stats_command(self, event, clean_text: str) -> bool:
        """比對統計指令並回覆 Flex。回傳 True 代表已處理（呼叫端應 return）。"""
        if not self.line_api:
            return False
        text = (clean_text or "").strip()
        low = text.lower()

        is_personal = low == "/me"
        is_stats = (
            text in ("統計", "戰報", "群組戰報")
            or low in ("stats", "/stats", "/統計")
            or low.startswith("/stats")
        )
        if not (is_personal or is_stats):
            return False

        group_id = self._resolve_command_group(event)
        if not group_id:
            self._reply_text(event, "找不到可統計的群組資料 🤔（請在群組內使用）")
            return True

        try:
            import line_bot.stats_cards as cards
            from travel.stats import get_dashboard_data, get_user_badges
            from travel.stats_extended import (
                get_leaderboard_data, get_interaction_data,
                get_topics_data, get_profile_data,
            )

            if is_personal:
                user_id = getattr(event.source, "user_id", "") or ""
                name, pic_url = self._get_sender_info(user_id, group_id=group_id)
                profile = get_profile_data(user_id, group_id, "all")
                badges = get_user_badges(user_id, group_id)
                inter = get_interaction_data(group_id, "all")
                best_friend = cards.best_friend_of(inter, user_id)
                msg = cards.build_personal_card(profile, badges, best_friend,
                                                name, LIFF_URL, user_id, picture_url=pic_url)
                self._reply_flex(event, msg)
                return True

            # /stats 子指令
            arg = low.replace("/stats", "").replace("統計", "").replace("戰報", "").strip()
            # 管理員手動推播週報／月報（方案 D，暫代自動排程）
            if arg in ("推播週", "推播周", "push週", "push周", "pushweek", "推週報"):
                self._admin_push_report(event, "7d", "本週")
            elif arg in ("推播月", "push月", "pushmonth", "推月報"):
                self._admin_push_report(event, "30d", "本月")
            elif arg.startswith("排行") and arg.replace("排行", "").strip():
                # 「排行 <關鍵字>」→ 15 種資料驅動趣味排行榜
                from travel.leaderboards import get_board, board_menu
                kw = arg.replace("排行", "").strip()
                board = get_board(kw, group_id, "all")
                if board:
                    bubble = cards.build_board_card(board, LIFF_URL)
                    self._reply_flex(event, cards.wrap_single(bubble, cards.board_alt(board)))
                else:
                    menu = "、".join(board_menu())
                    self._reply_text(event, f"找不到「{kw}」排行榜 🤔\n可用排行榜：\n{menu}")
            elif arg in ("排行", "發言排行", "leaderboard", "rank"):
                lead = get_leaderboard_data(group_id, "all")
                bubble = cards.build_leaderboard_card(lead, LIFF_URL)
                self._reply_flex(event, cards.wrap_single(bubble, cards.leaderboard_alt(lead)))
            elif arg in ("夜貓", "夜貓榜", "nightowl", "owl"):
                lead = get_leaderboard_data(group_id, "all")
                bubble = cards.build_nightowl_card(lead, LIFF_URL)
                self._reply_flex(event, cards.wrap_single(bubble, cards.nightowl_alt(lead)))
            elif arg in ("cp", "最佳cp", "pair", "羈絆"):
                inter = get_interaction_data(group_id, "all")
                bubble = cards.build_pairs_card(inter, LIFF_URL)
                self._reply_flex(event, cards.wrap_single(bubble, cards.pairs_alt(inter)))
            elif arg in ("話題", "熱門話題", "topic", "topics", "關鍵字"):
                topics = get_topics_data(group_id, "all")
                bubble = cards.build_topics_card(topics, LIFF_URL)
                self._reply_flex(event, cards.wrap_single(bubble, cards.topics_alt(topics)))
            else:
                # 無子指令 → 近 30 天摘要輪播 + Quick Reply
                carousel = cards.build_report_carousel(
                    get_dashboard_data(group_id, period="30d"),
                    get_leaderboard_data(group_id, "30d"),
                    get_interaction_data(group_id, "30d"),
                    get_topics_data(group_id, "30d"),
                    LIFF_URL, "近 30 天",
                )
                carousel.quick_reply = cards.stats_quick_reply(LIFF_URL)
                self._reply_flex(event, carousel)
            return True
        except Exception as e:
            logger.error(f"[STATS] 指令處理失敗: {e}")
            self._reply_text(event, "統計功能暫時出了點狀況 🛠️")
            return True

    def _admin_push_report(self, event, period: str, label: str) -> None:
        """管理員手動觸發：把戰報 Carousel 推播到目標群組。非管理員拒絕。"""
        sender_id = getattr(event.source, "user_id", "") or ""
        admin_ids = {
            uid.strip() for uid in os.getenv("ADMIN_USER_IDS", "").split(",") if uid.strip()
        }
        if sender_id not in admin_ids:
            self._reply_text(event, "這個指令只有管理員能用喔 🔒")
            return
        # 不推播（吃每月額度）：戰報排進各群組的搭便車佇列。
        # 所在群組先排好，下面這則確認回覆就會直接帶上；其他群組背景排，等機器人下次在那邊回話時附上。
        targets = self._stats_push_targets(period)
        here = getattr(event.source, "group_id", None)
        others = [g for g in targets if g != here]
        if here in targets:
            self._queue_stats_report(here, period, label)
            text = f"{label}戰報 📊"
        else:
            text = f"開始準備{label}戰報… 📤"
        if others:
            text += f"\n另外 {len(others)} 個群組會在我下次在那邊講話時附上"
            threading.Thread(
                target=lambda: [self._queue_stats_report(g, period, label) for g in others], daemon=True
            ).start()
        self._reply_text(event, text)

    def _reply_text(self, event, text: str) -> None:
        try:
            self.line_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token,
                                    messages=[LineTextMessage(text=text)]),
                _request_timeout=_LINE_API_TIMEOUT,
            )
        except Exception as e:
            logger.error(f"[STATS] 文字回覆失敗: {e}")

    def _reply_flex(self, event, flex_msg) -> None:
        try:
            self.line_api.reply_message(
                ReplyMessageRequest(reply_token=event.reply_token, messages=[flex_msg]),
                _request_timeout=_LINE_API_TIMEOUT,
            )
            logger.info("[STATS] Flex 回覆成功")
        except Exception as e:
            logger.error(f"[STATS] Flex 回覆失敗: {e}")

    def handle_line_event(self, event):
        """同步 LINE 事件處理（Flask 呼叫，用 asyncio.run 橋接非同步）。"""
        if not isinstance(event, MessageEvent):
            return

        self._register_rider_token(event)

        if os.getenv("TRAVEL_STORAGE_ENABLED", "true").lower() == "true":
            try:
                self._store_line_event(event)
            except Exception as e:
                logger.warning(f"[TRAVEL] 訊息儲存失敗（非致命）: {e}")

        # [P2] Admin DM → LIFF 管理面板（任何訊息類型都攔截）
        if self.line_api and self._is_admin_dm(event):
            self._reply_liff_button(event, role="admin")
            return

        if not isinstance(event.message, TextMessageContent):
            return

        user_text = event.message.text
        if not user_text:
            return

        # 私訊（user）永遠回應；群組內 @bot 也永遠回應
        is_direct = event.source.type == "user"
        mention = event.message.mention
        is_mentioned = (
            mention is not None
            and any(getattr(m, 'is_self', False) for m in (mention.mentionees or []))
        )
        # 只清除 bot 自己的 @mention，其他人的保留
        clean_text = user_text
        if mention and mention.mentionees:
            for m in sorted(mention.mentionees, key=lambda x: x.index, reverse=True):
                if getattr(m, 'is_self', False):
                    clean_text = clean_text[:m.index] + clean_text[m.index + m.length:]
            clean_text = clean_text.strip()

        # [P2] 群組 bare @mention → LIFF 旅行回顧按鈕 (限制僅 ADMIN_USER_IDS 可觸發)
        if is_mentioned and not clean_text:
            if self.line_api and self._is_group_bare_mention(event):
                sender_user_id = getattr(event.source, 'user_id', '') or ''
                admin_ids = {
                    uid.strip()
                    for uid in os.getenv("ADMIN_USER_IDS", "").split(",")
                    if uid.strip()
                }
                if sender_user_id in admin_ids:
                    self._reply_liff_button(event, role="user")
                    return
            # fallback：非管理員 bare mention 或非群組 bare mention
            qt = event.message.quote_token
            self.line_api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[LineTextMessage(text="叫我幹嘛，沒事滾開。", **({'quote_token': qt} if qt else {}))],
                ),
                _request_timeout=_LINE_API_TIMEOUT,
            )
            return

        if event.source.type == "group":
            group_id = getattr(event.source, 'group_id', 'unknown')
            logger.info(f"[GROUP_ID] source group_id={group_id}")
        logger.info(f"LINE clean_text: {repr(clean_text)}, is_mentioned={is_mentioned}")

        # chat_id：群組用 group_id，私訊用 user_id，讓歷史不同 chat 不互通
        line_chat_id = (
            getattr(event.source, 'group_id', None)
            or getattr(event.source, 'user_id', None)
            or 'line_unknown'
        )
        sender_user_id = getattr(event.source, 'user_id', '') or ''
        sender = self._get_sender_label(
            sender_user_id,
            group_id=getattr(event.source, 'group_id', None),
        )

        # 統計指令（方案 A/B/C）：在 LLM 觸發判斷之前攔截
        if self._handle_stats_command(event, clean_text):
            return

        # ★ 1. 不管有沒有觸發，都先把 user 訊息寫進歷史
        self._record_turn(line_chat_id, sender, clean_text, "user")

        # 聊天摘要：群組內 @機器人「現在是怎樣」→ 摘要這一輪
        if is_mentioned and event.source.type == "group" and is_summary_request(clean_text):
            self._handle_summary_request(event, line_chat_id, sender)
            return

        # 群組問答：@機器人 ？問題 → 從全部聊天紀錄 + 旅行紀錄找答案；只打「？」直接嗆
        qa_question = parse_qa_command(clean_text) if is_mentioned and event.source.type == "group" else None
        if qa_question is not None:
            if qa_question:
                self._handle_qa_request(event, line_chat_id, sender, qa_question)
            else:
                self._quoted_replier(event, line_chat_id, "QA")(empty_question_reply())
            return

        # G8 偵查器：ji+ba 同音詞 → 引用該則訊息回覆，優先於 LLM（reply token 只能用一次）
        if is_g8(clean_text):
            qt = event.message.quote_token
            try:
                self.line_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[LineTextMessage(text=G8_REPLY, **({'quote_token': qt} if qt else {}))],
                    ),
                    _request_timeout=_LINE_API_TIMEOUT,
                )
                logger.info(f"[G8] 偵測到: {repr(clean_text[:30])}")
                self._record_turn(line_chat_id, "鍵盤俠", G8_REPLY, "bot")
            except Exception as e:
                logger.error(f"[G8] 回覆失敗: {e}")
            return

        if should_trigger(clean_text, always=(is_direct or is_mentioned)):
            reply_token = event.reply_token
            quote_token = event.message.quote_token

            def do_reply(response):
                try:
                    msg = LineTextMessage(text=response, **({'quote_token': quote_token} if quote_token else {}))
                    self.line_api.reply_message(
                        ReplyMessageRequest(reply_token=reply_token, messages=[msg]),
                        _request_timeout=_LINE_API_TIMEOUT,
                    )
                    logger.info(f"LINE reply 成功: {repr(response[:30])}")
                    # ★ 2. bot 回應紀錄
                    self._record_turn(line_chat_id, "鍵盤俠", response, "bot")
                except Exception as e:
                    logger.error(f"LINE reply 失敗: {e}")

            if is_direct or is_mentioned:
                # @mention / 私訊：排隊一定回（reply token 30 秒內有效）
                def reply_mention():
                    if not self._llm_sem.acquire(timeout=_LLM_SEM_TIMEOUT):
                        logger.warning(f"[LLM] semaphore 等超過 {_LLM_SEM_TIMEOUT}s，跳過此次 mention")
                        return
                    try:
                        response = asyncio.run(self.generate_response(clean_text, chat_id=line_chat_id, sender=sender, is_direct=True))
                        do_reply(response)
                    finally:
                        self._llm_sem.release()
                threading.Thread(target=reply_mention, daemon=True).start()
            else:
                # 30%/10% spontaneous 觸發：搶不到 lock 就跳過，避免同時多隻線程搶著回
                def reply_spontaneous():
                    if not self._spontaneous_lock.acquire(blocking=False):
                        logger.info("spontaneous 觸發跳過（已有處理中）")
                        return
                    try:
                        response = asyncio.run(self.generate_response(clean_text, chat_id=line_chat_id, sender=sender, is_direct=False))
                        do_reply(response)
                    finally:
                        self._spontaneous_lock.release()
                threading.Thread(target=reply_spontaneous, daemon=True).start()

    def _register_rider_token(self, event) -> None:
        """群組訊息的 reply token 記下所屬群組，讓 reply hook 知道要附哪一群的待送小卡。"""
        tokens = getattr(self, "_rider_tokens", None)
        group_id = getattr(event.source, "group_id", None)
        if tokens is None or not group_id or not getattr(event, "reply_token", None):
            return
        tokens[event.reply_token] = group_id
        for stale in list(tokens)[:-500]:   # 沒用到的 token 會過期，只留最近 500 個
            tokens.pop(stale, None)

    def _quoted_replier(self, event, chat_id: str, tag: str, queue_fallback: bool = False):
        """回傳 reply(text)：引用發問訊息回覆並記入對話歷史。reply token 只能用一次，呼叫端只呼叫一次。

        queue_fallback=True：回覆失敗（多半是 LLM 跑太久、reply token 過期）時排進搭便車佇列，
        等下次在群組回覆時附上（不推播，推播吃每月額度）。
        """
        reply_token = event.reply_token
        quote_token = event.message.quote_token

        def reply(text: str) -> None:
            try:
                self.line_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=reply_token,
                        messages=[LineTextMessage(text=text, **({'quote_token': quote_token} if quote_token else {}))],
                    ),
                    _request_timeout=_LINE_API_TIMEOUT,
                )
                self._record_turn(chat_id, "鍵盤俠", text, "bot")
            except Exception as e:
                if not queue_fallback:
                    logger.error(f"[{tag}] 回覆失敗: {e}")
                    return
                logger.warning(f"[{tag}] 回覆失敗，排到下次回覆附上: {e}")
                from line_bot.riders import enqueue
                msg = LineTextMessage(text=text, **({'quote_token': quote_token} if quote_token else {}))
                if enqueue(chat_id, f"{tag.lower()}:{reply_token}", msg, int(time.time()) + 3600):
                    self._record_turn(chat_id, "鍵盤俠", text, "bot")

        return reply

    def _handle_summary_request(self, event, chat_id: str, asker: str) -> None:
        """背景撈發問者錯過的對話（上次講話之後）→ LLM 摘要 → 引用發問訊息回覆。"""
        before_ts = int(getattr(event, "timestamp", 0)) or int(time.time() * 1000)
        user_id = getattr(event.source, "user_id", "") or ""
        reply = self._quoted_replier(event, chat_id, "SUMMARY", queue_fallback=True)

        def work():
            try:
                msgs, since_ts = select_missed(chat_id, user_id, before_ts)
            except Exception as e:
                logger.error(f"[SUMMARY] 撈訊息失敗: {e}")
                reply("資料庫掛了，自己往上滑吧 🙃")
                return
            if len(msgs) < SUMMARY_MIN_MSGS:
                reply(too_short_reply(len(msgs)))
                return
            if not self._llm_sem.acquire(timeout=_LLM_SEM_TIMEOUT):
                logger.warning("[SUMMARY] semaphore 逾時，跳過")
                return
            try:
                logger.info(f"[SUMMARY] 摘要 {len(msgs)} 則 since={since_ts} (model={SUMMARY_MODEL})")
                multi_day = msgs[-1]["timestamp"] - msgs[0]["timestamp"] > 86400 * 1000
                raw = asyncio.run(self._generate_with_fallback(
                    build_summary_messages(format_transcript(msgs, with_date=multi_day), asker, len(msgs)),
                    tag="SUMMARY", primary_model=SUMMARY_MODEL,
                    max_tokens=_SUMMARY_MAX_TOKENS, timeout=_SUMMARY_TIMEOUT,
                ))
            finally:
                self._llm_sem.release()
            if raw and raw.strip():
                reply(f"{summary_header(msgs, since_ts)}\n\n{raw.strip()}")
            else:
                reply("懶人包產生失敗，我也懶得看了，自己爬 🫠")

        threading.Thread(target=work, daemon=True).start()

    def _handle_qa_request(self, event, chat_id: str, asker: str, question: str) -> None:
        """`@機器人 ？問題`：LLM 抽關鍵字 → 搜全部聊天紀錄 → LLM 根據聊天 + 旅行紀錄回答。"""
        before_ts = int(getattr(event, "timestamp", 0)) or int(time.time() * 1000)
        reply = self._quoted_replier(event, chat_id, "QA")

        def work():
            if not self._llm_sem.acquire(timeout=_LLM_SEM_TIMEOUT):
                logger.warning("[QA] semaphore 逾時，跳過")
                return
            try:
                today = qa_today_label()
                recent = format_transcript(
                    fetch_summary_messages(chat_id, before_ts)[-QA_RECENT_MSGS:], with_date=True)
                intent = parse_intent(asyncio.run(self._generate_with_fallback(
                    build_intent_messages(question, recent, today),
                    tag="QA_INTENT", primary_model=QA_INTENT_MODEL, fallback_model=FALLBACK_LIGHT_MODEL,
                    max_tokens=_QA_INTENT_MAX_TOKENS, timeout=_QA_INTENT_TIMEOUT,
                )), question)
                keywords = expand_date_keywords(intent["keywords"], intent["question"])
                windows = search_windows(fetch_qa_messages(chat_id, before_ts), keywords,
                                         recent_since_ms=before_ts - QA_RECENT_DAYS * 86400 * 1000)
                logger.info(f"[QA] {intent['question']!r} keywords={keywords} "
                            f"→ {len(windows)} 段 {sum(map(len, windows))} 則")
                windows_text = "\n---\n".join(format_transcript(w, with_date=True) for w in windows)
                raw = asyncio.run(self._generate_with_fallback(
                    build_answer_messages(intent["question"], asker, windows_text, recent, today,
                                          trips_text=format_trip_facts(fetch_qa_trips(chat_id))),
                    tag="QA", primary_model=QA_MODEL,
                    max_tokens=_SUMMARY_MAX_TOKENS, timeout=_SUMMARY_TIMEOUT,
                ))
            except Exception as e:
                logger.error(f"[QA] 失敗: {e}")
                raw = None
            finally:
                self._llm_sem.release()
            reply(raw.strip() if raw and raw.strip() else "翻了半天翻不出來，自己往上滑吧 🫠")

        threading.Thread(target=work, daemon=True).start()

    # ── Core logic ─────────────────────────────────────────────────────────

    def _refresh_ptt_collection(self):
        # indexer.py 會刪掉 ptt_gossip 再重建（換新 UUID），舊的 collection 物件之後每次 query 都會失敗
        self.collection = self.chroma.get_or_create_collection(
            name="ptt_gossip",
            embedding_function=self.emb_fn
        )

    def get_relevant_snippets(self, query, n_results=3):
        """回傳 (top1, rest)：top1 給當「真實推文範例」，rest 給當「其他相關語料」。"""
        try:
            try:
                results = self.collection.query(query_texts=[query], n_results=n_results)
            except Exception as e:
                if "does not exist" not in str(e):
                    raise
                logger.info("[RAG] ptt_gossip 已被重建，重新取得 collection")
                self._refresh_ptt_collection()
                results = self.collection.query(query_texts=[query], n_results=n_results)
            docs = results['documents'][0] if results['documents'] else []
            if not docs:
                return None, []
            return docs[0], docs[1:]
        except Exception as e:
            logger.error(f"檢索失敗: {e}")
            return None, []

    def _get_known_speakers(self) -> list[str]:
        """快取資料庫中出現過的所有發言者名稱。"""
        if not hasattr(self, "_cached_speakers") or not self._cached_speakers:
            try:
                from travel.db import get_conn
                with get_conn() as conn:
                    rows = conn.execute(
                        "SELECT DISTINCT user_name FROM messages WHERE user_name IS NOT NULL AND user_name != ''"
                    ).fetchall()
                    self._cached_speakers = [r["user_name"].strip() for r in rows if r["user_name"].strip()]
            except Exception:
                self._cached_speakers = []
        return self._cached_speakers

    def _find_mentioned_members(self, text: str) -> list[str]:
        """偵測文字中提及的群成員（支援外號/別名對照表、精確名稱與 2-3 字錯字/同音字匹配）。"""
        import difflib
        found = []
        seen = set()
        clean = text.strip()

        # 0. 優先查找外號/別名對照表
        for canonical, aliases in GROUP_ALIAS_MAP.items():
            if canonical in clean and canonical not in seen:
                found.append(canonical)
                seen.add(canonical)
            for a in aliases:
                if a in clean and canonical not in seen:
                    found.append(canonical)
                    seen.add(canonical)

        if found:
            return found

        speakers = self._get_known_speakers()
        if not speakers:
            return []

        # 1. 精確包含 (長度 >= 2)
        for s in speakers:
            if len(s) >= 2 and s in clean and s not in seen:
                found.append(s)
                seen.add(s)
        if found:
            return found

        # 2. 針對 2-4 字人名的模糊匹配 (例如 周易庭 -> 鄒易庭)
        candidates = []
        for s in speakers:
            if len(s) < 2 or s in seen:
                continue
            common = sum(1 for c in s if c in clean)
            if common >= 2 and len(s) <= 4:
                ratio = difflib.SequenceMatcher(None, clean, s).ratio()
                candidates.append((common, ratio, s))
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for c in candidates[:2]:
            found.append(c[2])
            seen.add(c[2])
        return found

    @staticmethod
    def _label_snippet_time(text: str, ts_ms: int | None) -> str:
        """若 ts_ms 距今超過 180 天，在 snippet 前加 〔YYYY/MM〕 時間標記。

        讓 LLM 知道這是古老記憶而非現在發生的事，避免誤用。
        ts_ms 為 None 或距今 <= 180 天則不標（近期訊息無需標）。
        """
        if not ts_ms:
            return text
        import time as _time
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        age_days = (_time.time() - ts_ms / 1000) / 86400
        if age_days <= 180:
            return text
        tz = _tz(_td(hours=8))
        label = _dt.fromtimestamp(ts_ms / 1000, tz).strftime("%Y/%m")
        return f"〔{label}〕{text}"

    def _get_reranker(self):
        """lazy-load cross-encoder reranker（BAAI/bge-reranker-base）。

        首次呼叫載入約 1.1GB 模型；失敗回傳 None（略過 rerank，維持原排序）。
        """
        if self._reranker is None:
            try:
                from sentence_transformers import CrossEncoder
                self._reranker = CrossEncoder(
                    "BAAI/bge-reranker-base", max_length=512
                )
                logger.info("[RERANK] bge-reranker-base 已載入")
            except Exception as e:
                logger.warning(f"[RERANK] reranker 載入失敗（略過 rerank）: {e}")
                self._reranker = False  # 記住失敗，避免每次重載
        return self._reranker if self._reranker else None

    @staticmethod
    def _nickname_map() -> dict[str, list[str]]:
        """從 aliases.json 讀取本名 → 手寫暱稱對照（每次即時撈，改檔立刻生效）。"""
        from corpus_config import load_aliases
        raw = load_aliases()
        return {k: v.get("aliases", []) for k, v in raw.items() if v.get("aliases")}

    @staticmethod
    def _auto_nickname_map() -> dict[str, list[dict]]:
        """本名 → 自動稱號。有通過評審的就只用那些；太長、叫不出口的舊稱號不用。"""
        from corpus_config import load_aliases
        from line_bot.auto_nickname import MAX_NAME_CHARS, is_quality
        out = {}
        for k, v in load_aliases().items():
            autos = v.get("auto_aliases", [])
            usable = [a for a in autos if is_quality(a)] or [a for a in autos if len(a["name"]) <= MAX_NAME_CHARS]
            if usable:
                out[k] = usable
        return out

    @staticmethod
    def _has_quality_nickname(name: str) -> bool:
        from line_bot.auto_nickname import is_quality
        return any(is_quality(a) for a in SassyBrain._auto_nickname_map().get(name, []))

    @staticmethod
    def _nickname_prompt(name: str) -> str:
        """產生單一暱稱的稱呼提示。name 為本名，回傳一份 prompt 片段。

        只給一個暱稱，不列出全部、也不鼓勵多用：
        sol 很聽話，列一串又寫「可以多用」會讓每句都塞好幾個暱稱，讀起來像暱稱大雜燴。
        """
        from line_bot.auto_nickname import LEGACY_WEIGHT, is_quality
        nicks = SassyBrain._nickname_map().get(name, [])
        autos = SassyBrain._auto_nickname_map().get(name, [])
        if not nicks and not autos:
            return ""
        quality = any(is_quality(a) for a in autos)
        prob = _AUTO_NICK_PICK_PROB_QUALITY if quality else _AUTO_NICK_PICK_PROB
        if autos and (not nicks or random.random() < prob):
            nick = random.choices(autos, weights=[a.get("weight", LEGACY_WEIGHT) for a in autos])[0]["name"]
        else:
            nick = random.choice(nicks)
        return f"{name} → 「{nick}」\n"

    @staticmethod
    def _query_time_filter(query: str) -> dict | None:
        """偵測 query 內的時間線索，回傳 Chroma where 條件限定 last_ts 範圍。

        例：「最近」「昨天」「前陣子」「高中」等 → 限定時間窗；無線索回 None（不濾）。
        """
        import re as _re, time as _time
        q = query.strip()
        if not q:
            return None
        now = _time.time() * 1000
        # 近因導向詞：只撈近期
        recent_terms = ("最近", "前幾天", "昨天", "前天", "今天", "上週", "這週", "這兩天", "剛")
        if any(t in q for t in recent_terms):
            return {"last_ts": {"$gte": int(now - 30 * 86400 * 1000)}}  # 近 30 天
        # 過去事件導向詞：排除近期（撈 >30 天前的舊記憶）
        past_terms = ("高中", "以前", "當初", "當時", "那時候", "以前", "幾年前", "上學期", "疫情", "隔離", "畢旅", "學測", "指考")
        if any(t in q for t in past_terms):
            return {"last_ts": {"$lte": int(now - 30 * 86400 * 1000)}}  # >30 天前
        return None

    def get_group_snippets(self, query, history_text="", n_results=2):
        """檢索主群組記憶（對話視窗），支援關鍵人物與語意向量混合檢索。

        query 為檢索文字；若有帶 history_text 則結合查詢。
        失敗一律靜默回 []，不可影響主回覆。
        """
        person_snippets: list[str] = []
        vector_snippets: list[str] = []

        # 1. 人名與關鍵事件百科檢索（Skill 化精確載入）
        try:
            from travel.db import get_conn, scope_to_group
            from corpus_config import load_events
            full_text = f"{query} {history_text}".strip()
            
            # A. 事件百科匹配 (Event Knowledge Base)
            events = load_events()
            # 同事件短時間（15 分鐘）內不重複注入，避免高頻事件洗版（如夜店/身分證）
            import time as _t
            _now = _t.time()
            random.shuffle(events)  # 每次注入順序不同，避免固定某一事件總排最前
            for ev in events:
                hit = any(kw in full_text for kw in ev.get("keywords", []))
                if not hit and any(ch in query for ch in ev.get("characters", [])):
                    # 若直接在問這個人，且事件包含該人
                    hit = True
                if hit:
                    ev_id = ev.get("id", ev.get("name", ""))
                    last_inj = self._event_inject_ts.get(ev_id, 0)
                    if _now - last_inj < 900:  # 15 分鐘內已注入過 → 略過
                        continue
                    self._event_inject_ts[ev_id] = _now
                    ev_doc = (
                        f"【群組重大歷史事件：{ev['name']}】\n"
                        f"事件重點：{ev['summary']}\n"
                        f"經典原始對話：\n" + "\n".join(ev.get("raw_snippets", []))
                    )
                    if ev_doc not in person_snippets:
                        person_snippets.append(ev_doc)

            # B. 人物百科與外號匹配 (Character Sheet & Alias Map)
            matched = self._find_mentioned_members(full_text)
            with get_conn() as conn:
                scope_to_group(conn, MAIN_LINE_GROUP_ID)   # 不讓其他群或私訊的內容流進主群
                if matched:
                    for member_name in matched[:2]:
                        meta = GROUP_ALIAS_META.get(member_name, {})
                        desc = meta.get("description", "")
                        lore = meta.get("lore", [])
                        aliases = [member_name] + GROUP_ALIAS_MAP.get(member_name, [])
                        alias_str = "、".join(aliases)
                        alias_conditions = " OR ".join("user_name=?" for _ in aliases)

                        # 人物百科頻率抑制：同一成員 5 分鐘內被重複點名時，
                        # 只保留身分一行，跳過完整 description/lore 與代表性發言，
                        # 避免單一梗（如 Edward、身分證）被反覆注入洗版
                        _now3 = _t.time()
                        _person_last = self._person_inject_ts.get(member_name, 0)
                        _full_inject = (_now3 - _person_last >= 300)
                        if _full_inject:
                            self._person_inject_ts[member_name] = _now3

                        if _full_inject:
                            # 注入清晰的外號/本名與事蹟
                            lore_text = "；事蹟：" + " / ".join(lore) if lore else ""
                            hint = f"群組成員身分：{member_name}（外號/別名：{alias_str}；身分：{desc}{lore_text}）"
                        else:
                            hint = f"群組成員身分：{member_name}（外號/別名：{alias_str}，已於前幾輪介紹過）"
                        if hint not in person_snippets:
                            person_snippets.append(hint)

                        if _full_inject:
                            # 該成員代表性發言
                            rows_spk = conn.execute(
                                f"""SELECT content, user_name, timestamp FROM messages 
                                    WHERE ({alias_conditions}) AND type='text' 
                                      AND content NOT LIKE '[%' AND LENGTH(content) > 6
                                    ORDER BY LENGTH(content) DESC LIMIT 1""",
                                tuple(aliases),
                            ).fetchall()
                            for r in rows_spk:
                                c = r["content"].replace("\n", " ")[:150]
                                raw = f"{r['user_name']}: {c}"
                                person_snippets.append(self._label_snippet_time(raw, r["timestamp"]))

                            # 別人提及該成員及其外號的對話
                            mention_conds = " OR ".join("content LIKE ?" for _ in aliases)
                            mention_params = [f"%{a}%" for a in aliases]
                            rows_men = conn.execute(
                                f"""SELECT user_name, content, timestamp FROM messages 
                                    WHERE ({mention_conds}) AND type='text'
                                    ORDER BY LENGTH(content) DESC LIMIT 1""",
                                tuple(mention_params),
                            ).fetchall()
                            for r in rows_men:
                                c = r["content"].replace("\n", " ")[:150]
                                raw = f"{r['user_name']}: {c}"
                                person_snippets.append(self._label_snippet_time(raw, r["timestamp"]))

                # 關鍵字與歷史事件檢索（如：夜店、身分證、酩酊大醉、水晶、黃心如等）
                import re, time
                cutoff = int(time.time() * 1000) - 300000  # 排除 5 分鐘內剛發的訊息避免自搜
                raw_words = re.findall(r'[\u4e00-\u9fff]{2,4}', query)
                stop_words = {"誰是", "是什麼", "是在", "知道", "幹嘛", "為什麼", "怎樣", "如何", "現在", "之前", "可以", "忘記", "一直", "有人", "是誰"}
                entity_keywords = [w for w in raw_words if w not in stop_words and (not matched or w not in matched)]
                # 同義詞擴展（如 英文老師 / 水晶 / 黃心如）
                if any(k in query for k in ("英文老師", "水晶", "黃心如", "心如")):
                    for extra in ("水晶", "黃心如"):
                        if extra not in entity_keywords:
                            entity_keywords.append(extra)

                # 特殊黑歷史事件專屬對焦（水晶 = 黃心如 = 內湖高中英文老師，《水晶名言佳句》）
                if any(k in query for k in ("水晶", "黃心如", "心如", "英文老師", "名言", "佳句", "英文課")):
                    crystal_doc = (
                        "群組重大實體（群裡提到的『英文老師』一律指黃心如，外號水晶/水晶晶，《水晶名言佳句》主角）：\n"
                        "《水晶名言佳句精選》：\n"
                        "1. You can try  2. How old are you  3. I don’t think so  4. 呀～  5. 牛肉字  6. 這是霸凌  7. 你不能說我吵\n"
                        "8. 我只對事不對人  9. 這是網域問題  10. 直接記警告(17隻警告)  11. 英文三寶：課文筆記 雜誌筆記 勘誤筆記\n"
                        "12. 各位都是聯發科經理  13. 英文是翹著腳讀的科目  14. 考完可以翹著腳 像呼吸一樣自由  15. 六六大順卷  16. 12大天王\n"
                        "17. 必勝卷寫完就可以搖著屁股吹口哨  18. 鄒易庭最近壓力有點大 怪怪的 情緒起伏很大 壓力會影響一個人\n"
                        "「連定煒: 黃心如今天穿披風」\n"
                        "「洪偉城: 我高中最大的遺憾是沒有把水晶上課錄成podcast」"
                    )
                    if crystal_doc not in person_snippets:
                        person_snippets.append(crystal_doc)

                # 特殊黑歷史事件專屬對焦（夜店 / 酩酊大醉 / 沒帶身分證 / 男廁吐）
                night_kws = ("醉", "夜店", "身分證", "身份證", "證件", "男廁", "阿嬤", "下藥")
                if any(k in query for k in night_kws):
                    _now2 = _t.time()
                    if _now2 - self._event_inject_ts.get("nightclub_drunk_and_id_card", 0) >= 1800:
                        rows_night = conn.execute(
                            """SELECT user_name, content FROM messages 
                               WHERE timestamp BETWEEN 1757174400000 AND 1757260800000 
                                 AND (content LIKE '%醉%' OR content LIKE '%身分證%' OR content LIKE '%男廁%' OR content LIKE '%夜店%' OR content LIKE '%吐%')
                               ORDER BY timestamp ASC LIMIT 3"""
                        ).fetchall()
                        if rows_night:
                            self._event_inject_ts["nightclub_drunk_and_id_card"] = _now2
                            doc_night = "群組歷史回憶（2025/9/7 夜店事件）：\n" + "\n".join(f"{rn['user_name']}: {rn['content'].replace(chr(10), ' ')[:100]}" for rn in rows_night)
                            if doc_night not in person_snippets:
                                person_snippets.append(doc_night)

                # A. 多關鍵詞交集事件檢索（例如：夜店 + 身分證）
                if len(entity_keywords) >= 2:
                    k1, k2 = entity_keywords[0], entity_keywords[1]
                    rows_multi = conn.execute(
                        """SELECT timestamp FROM messages 
                           WHERE (content LIKE ? AND content LIKE ?) AND timestamp < ?
                             AND content NOT LIKE '%@鍵盤俠%' AND content NOT LIKE '%模型%' AND content NOT LIKE '%AI%' AND content NOT LIKE '%機器人%'
                           ORDER BY timestamp DESC LIMIT 2""",
                        (f"%{k1}%", f"%{k2}%", cutoff),
                    ).fetchall()
                    for rm in rows_multi:
                        ts = rm["timestamp"]
                        win = conn.execute(
                            """SELECT user_name, content FROM messages 
                               WHERE timestamp BETWEEN ? AND ? AND content IS NOT NULL
                               ORDER BY timestamp ASC LIMIT 8""",
                            (ts - 7200000, ts + 7200000),
                        ).fetchall()
                        doc = "\n".join(f"{w['user_name']}: {w['content'].replace(chr(10), ' ')[:100]}" for w in win if len(w['content']) > 1)
                        if doc and doc not in person_snippets:
                            person_snippets.append(self._label_snippet_time(doc, ts))

                # B. 精確關鍵詞檢索（包含記事本標題，如 彥中哥酩酊大醉.mp4）
                for kw in entity_keywords[:3]:
                    rows_kw = conn.execute(
                        """SELECT timestamp, user_name, content FROM messages 
                           WHERE content LIKE ? AND timestamp < ? AND content NOT LIKE '@%'
                             AND content NOT LIKE '%模型%' AND content NOT LIKE '%AI%' AND content NOT LIKE '%機器人%'
                           ORDER BY timestamp DESC LIMIT 2""",
                        (f"%{kw}%", cutoff),
                    ).fetchall()
                    for r in rows_kw:
                        c = r["content"].replace("\n", " ")[:200]
                        line = f"{r['user_name']}: {c}"
                        if line not in person_snippets:
                            person_snippets.append(self._label_snippet_time(line, r["timestamp"]))
        except Exception as e:
            logger.warning(f"實體記憶提取失敗（略過）: {e}")

        # 2. 語意向量檢索補充（先撈候選 → 時間過濾 → rerank → 取 top）
        try:
            combined = f"{query} {history_text}".strip() if history_text else query.strip()
            if hasattr(self, "group_collection") and self.group_collection is not None:
                # rerank 是 CPU 上的 cross-encoder，候選數直接決定延遲：20 對≈24s、5 對≈2s。
                # 撈足量候選做時間簇去重，但只對前幾筆做 rerank，避免拖垮回應速度。
                fetch_n = max(n_results * 3, 5)  # 撈少量候選即可（含 rerank 排序）
                where_filter = self._query_time_filter(query)
                query_kwargs = dict(
                    query_texts=[combined],
                    n_results=fetch_n,
                    include=["documents", "metadatas"],
                )
                if where_filter:
                    query_kwargs["where"] = where_filter
                try:
                    results = self.group_collection.query(**query_kwargs)
                except Exception as e:
                    if "does not exist" in str(e):
                        logger.info("[GROUP_MEMORY] group_memory 已被重建，重新取得 collection")
                        self.group_collection = self.chroma.get_or_create_collection(
                            name=GROUP_MEMORY_COLLECTION,
                            embedding_function=self.emb_fn
                        )
                        results = self.group_collection.query(**query_kwargs)
                    else:
                        raise
                docs = results['documents'][0] if results and results.get('documents') else []
                metas = results['metadatas'][0] if results and results.get('metadatas') else []
                candidates = [
                    (d, m) for d, m in zip(docs, metas)
                    if d and d not in person_snippets
                ]
                # cross-encoder rerank：候選過多才需要重排
                reranker = self._get_reranker()
                if reranker is not None and len(candidates) > n_results:
                    try:
                        scores = reranker.predict(
                            [(combined, c[0]) for c in candidates]
                        )
                        ordered = [
                            c for _, c in sorted(zip(scores, candidates), key=lambda x: -x[0])
                        ]
                    except Exception as e:
                        logger.warning(f"[RERANK] rerank 失敗，維持原序: {e}")
                        ordered = candidates
                else:
                    ordered = candidates
                # 時間簇去重：同一事件（last_ts 落在 ±1 小時內）只保留一個視窗，
                # 避免 2025/9/7 夜店那類單一事件的多則視窗同時進場洗版
                _hour_bucket: set[int] = set()
                for d, m in ordered:
                    ts = (m or {}).get("last_ts")
                    if ts:
                        bucket = int(ts / 3_600_000)
                        if bucket in _hour_bucket:
                            continue
                        _hour_bucket.add(bucket)
                    if d not in vector_snippets:
                        labeled = self._label_snippet_time(d, ts)
                        vector_snippets.append(labeled)
                    if len(vector_snippets) >= n_results:
                        break
        except Exception as e:
            logger.warning(f"群組記憶向量檢索失敗（略過）: {e}")

        return (person_snippets[:n_results] + vector_snippets[:n_results])[:max(4, n_results * 2)]

    def _handle_unsend(self, message_id: str) -> None:
        """成員收回訊息：資料庫清內容、向量記憶與近期對話刪掉那一句。"""
        from travel.db import mark_unsent
        try:
            msg = mark_unsent(message_id)
        except Exception as e:
            logger.error(f"[UNSEND] 清除失敗: {e}")
            return
        if not msg:
            return
        content = (msg["content"] or "").strip()
        if content:
            for chat_id, turns in list(self._chat_histories.items()):
                self._chat_histories[chat_id] = [
                    t for t in turns
                    if not (t["role"] == "user" and t["sender"] == msg["user_name"] and t["text"] and t["text"] in content)
                ]
            self._forget_group_memory(msg["user_name"], content, msg["timestamp"])
        logger.info("[UNSEND] 已清除一則收回的訊息")

    def _forget_group_memory(self, user_name: str, content: str, ts: int) -> None:
        """從涵蓋該時間的對話視窗拿掉收回的那句；整段空了就刪除視窗。"""
        line = f"{user_name}: {content}"
        try:
            hit = self.group_collection.get(
                where={"$and": [{"first_ts": {"$lte": ts}}, {"last_ts": {"$gte": ts}}]},
                include=["documents", "metadatas"],
            )
            for wid, doc, meta in zip(hit["ids"], hit["documents"], hit["metadatas"]):
                if line not in doc:
                    continue
                rest = "\n".join(x for x in doc.replace(line, "", 1).split("\n") if x.strip())
                if rest:
                    self.group_collection.update(ids=[wid], documents=[rest], metadatas=[meta])
                else:
                    self.group_collection.delete(ids=[wid])
        except Exception as e:
            logger.warning(f"[UNSEND] 向量記憶清除失敗: {e}")

    def _store_line_event(self, event):
        """從 LINE event 提取資料寫入 SQLite。"""
        from travel.db import insert_message
        from travel.line_event_parser import (
            extract_content,
            extract_message_metadata,
            extract_message_type,
            extract_reply_to_message_id,
        )

        msg = event.message
        source = event.source

        msg_type = extract_message_type(msg)
        content = extract_content(msg, msg_type)
        reply_to = extract_reply_to_message_id(msg)
        metadata = extract_message_metadata(msg, msg_type)

        sender_user_id = getattr(source, "user_id", "") or ""
        group_id = getattr(source, "group_id", "dm")
        sender = (
            self._get_sender_label(sender_user_id, group_id=group_id)
            if sender_user_id
            else "路人"
        )

        timestamp_ms = int(getattr(msg, "timestamp", 0)) or int(time.time() * 1000)

        insert_message({
            "line_message_id": getattr(msg, "id", None),
            "group_id": group_id,
            "user_id": sender_user_id,
            "user_name": sender,
            "type": msg_type,
            "content": content,
            "metadata": metadata,
            "reply_to_message_id": reply_to,
            "timestamp": timestamp_ms,
        })

    def _get_sender_info(self, user_id: str, group_id: str | None = None) -> tuple[str, str | None]:
        """取得 LINE user 的 (display_name, picture_url)。
        
        優先用 get_group_member_profile，fallback 到 get_profile，
        最後 fallback 到 ('路人{user_id[-6:]}', None)。
        """
        if not user_id:
            return "路人", None
        name = None
        pic = None
        if self.line_api:
            if group_id:
                try:
                    profile = self.line_api.get_group_member_profile(
                        group_id, user_id, _request_timeout=_LINE_API_TIMEOUT,
                    )
                    name = (getattr(profile, "display_name", "") or "").strip()
                    pic = getattr(profile, "picture_url", None)
                except Exception as e:
                    logger.warning(f"[SENDER] get_group_member_profile({group_id}, {user_id}) 失敗: {e}")
            if not name:
                try:
                    profile = self.line_api.get_profile(
                        user_id, _request_timeout=_LINE_API_TIMEOUT,
                    )
                    name = (getattr(profile, "display_name", "") or "").strip()
                    pic = getattr(profile, "picture_url", None)
                except Exception as e:
                    logger.warning(f"[SENDER] get_profile({user_id}) 失敗: {e}")
        if not name:
            name = self._user_names.get(user_id) or f"路人{user_id[-6:]}"
        self._user_names[user_id] = name
        return name, pic

    def _get_sender_label(self, user_id: str, group_id: str | None = None) -> str:
        """LINE user_id → display_name。

        優先用 get_group_member_profile（群組成員可抓），
        fallback 到 get_profile（1:1 chat / 已加好友），
        最後 fallback 到 '路人{user_id[-6:]}'。
        結果 cache 在 self._user_names。
        """
        name, _ = self._get_sender_info(user_id, group_id=group_id)
        return name

    def _record_turn(self, chat_id: str, sender: str, text: str, role: str):
        """記錄一則對話回合。任何訊息（user/bot）都會被 append，cap 10。"""
        history = self._chat_histories.setdefault(chat_id, [])
        history.append({"sender": sender, "text": text, "role": role})
        if len(history) > 10:
            self._chat_histories[chat_id] = history[-10:]

    def _format_history_for_prompt(self, chat_id: str) -> list[dict]:
        """從最近 10 則 history 取對話 messages（最後一筆是當下 user，故跳過）。"""
        history = self._chat_histories.get(chat_id, [])
        msgs: list[dict] = []
        for turn in history[:-1]:
            if turn["role"] == "user":
                msgs.append({"role": "user", "content": f'{turn["sender"]} 說：「{turn["text"]}」'})
            else:
                msgs.append({"role": "assistant", "content": turn["text"]})
        return msgs

    def _recent_bot_responses(self, chat_id: str, n: int = 3) -> list[str]:
        """取近 n 則 bot 回應，避免新回應重複句型。"""
        history = self._chat_histories.get(chat_id, [])
        return [t["text"] for t in history if t["role"] == "bot"][-n:]

    @staticmethod
    def _is_bad_provider_output(content: str) -> bool:
        """拒絕 provider 偶發的無上下文單 token 退化輸出。"""
        normalized = re.sub(r"[\s。！？!?，,、~～]+", "", content)
        # 已觀測到 fallback 在異常時只吐「安全帽」，或吐出未完成半句；
        # 這些內容若送出並寫入歷史，會污染下一輪 prompt，因此必須攔截。
        if normalized == "安全帽":
            return True
        if len(normalized) <= 16 and re.search(
            r"(?:在那|只會|就是|只是|然後|因為|所以|但是|還在|一直|結果|看到)$",
            normalized,
        ):
            return True
        return False

    async def _call_provider(self, client, model, messages, tag: str,
                             max_tokens: int = 1024, timeout: float = LLM_TIMEOUT,
                             errors: list | None = None, retry_429: bool = True) -> str | None:
        """呼叫單一 provider，含 429 retry 與 timeout。失敗回 None，例外附到 errors。"""
        for attempt in range(3 if retry_429 else 1):
            try:
                resp = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=1.0,
                    max_completion_tokens=max_tokens,
                    timeout=timeout,
                )
                content = _to_traditional((resp.choices[0].message.content or "").strip())
                if getattr(resp.choices[0], "finish_reason", None) == "length":
                    # 推理模型（deepseek）想到一半被截斷：content 只剩「改天」或直接是推理過程，不能送出
                    trunc_error = RuntimeError("provider returned truncated content (finish_reason=length)")
                    if errors is not None:
                        errors.append(trunc_error)
                    logger.warning(f"[{tag}] 輸出被截斷 {content[:40]!r}，視為失敗")
                    return None
                if not content:
                    # 空輸出不能算成功：否則會跳過 fallback，最後送出固定敷衍句。
                    empty_error = RuntimeError("provider returned empty content")
                    if errors is not None:
                        errors.append(empty_error)
                    logger.warning(f"[{tag}] provider 回傳空內容，視為失敗並切換備援")
                    return None
                # Gateway／備援偶爾會把整個生成退化成單一無關 token（例如「安全帽」）。
                # 這種內容不能送給群組，視為 provider 失敗，避免污染對話歷史。
                if self._is_bad_provider_output(content):
                    bad_error = RuntimeError(f"provider returned unusable content: {content!r}")
                    if errors is not None:
                        errors.append(bad_error)
                    logger.warning(f"[{tag}] provider 回傳疑似退化內容 {content!r}，視為失敗並切換備援")
                    return None
                return content
            except Exception as e:
                err = str(e)
                if errors is not None:
                    errors.append(e)
                if "429" in err and retry_429 and attempt < 2:
                    logger.warning(f"[{tag}] 429 rate limit，2s 後重試 (attempt {attempt+1})")
                    await asyncio.sleep(2)
                elif "timeout" in err.lower() or "timed out" in err.lower():
                    logger.warning(f"[{tag}] timeout ({timeout}s)")
                    return None
                else:
                    logger.warning(f"[{tag}] 失敗: {e}")
                    return None
        return None

    async def _generate_with_fallback(self, messages, tag: str = "LLM", primary_model: str | None = None,
                                      max_tokens: int = 1024, timeout: float = LLM_TIMEOUT,
                                      fallback_model: str | None = None) -> str | None:
        """先試 primary，失敗 fallback 到備援供應商。回 None 表示兩邊都掛。"""
        if self.primary_client:
            from llm_keys import balanced, is_key_problem
            model = primary_model or self.primary_model
            clients = getattr(self, "primary_clients", None) or [self.primary_client]
            by_key = {getattr(c, "_api_key", None): c for c in clients}
            if None not in by_key:
                clients = [by_key[k] for k in balanced(list(by_key))]
            # 所有 key 共用一個 timeout 預算：空回覆可能等滿 timeout 才回，3 把輪完會拖到一分多鐘
            deadline = time.monotonic() + timeout
            for i, client in enumerate(clients):
                remaining = deadline - time.monotonic()
                if i and remaining < _MIN_KEY_ATTEMPT_SECONDS:
                    logger.warning(f"[{tag}] primary 時間預算用完，跳過其餘 key")
                    break
                errors: list = []
                last_key = i == len(clients) - 1
                raw = await self._call_provider(client, model, messages, "PRIMARY", max_tokens=max_tokens,
                                                timeout=remaining if i else timeout,
                                                errors=errors, retry_429=last_key)
                if raw is not None:
                    logger.info(f"[{tag}] PRIMARY 成功 ({model}{f'，第 {i + 1} 把 key' if i else ''})")
                    return raw
                if last_key or not (errors and is_key_problem(errors[-1])):
                    break   # timeout／模型錯誤：換 key 也沒用，直接 fallback
                logger.warning(f"[{tag}] 第 {i + 1} 把 key/provider 異常，換下一把")
            logger.warning(f"[{tag}] PRIMARY 失敗，嘗試 fallback")
        if self.fallback_client:
            fb_model = fallback_model or self.fallback_model
            raw = await self._call_provider(self.fallback_client, fb_model, messages, "FALLBACK",
                                            max_tokens=max_tokens, timeout=timeout)
            if raw is not None:
                logger.info(f"[{tag}] FALLBACK 成功 ({fb_model})")
                return raw
            logger.error(f"[{tag}] FALLBACK 也失敗")
        return None

    async def generate_response(self, user_text, chat_id: str | None = None, sender: str | None = None, is_direct: bool = False):
        if not self.primary_client and not self.fallback_client:
            return "笑死，連 Key 都沒有，你比我還窮。"

        import time
        t0 = time.time()

        recent = self._chat_histories.get(chat_id, []) if chat_id else []
        current_speaker = sender
        if not current_speaker and recent and recent[-1].get("role") == "user":
            current_speaker = recent[-1].get("sender")
        speaker_label = f"{current_speaker} 說：「{user_text}」" if current_speaker else user_text

        top_snippet, rest_snippets = self.get_relevant_snippets(user_text)
        push_example = f"真實推文範例：\n「{top_snippet}」\n\n" if top_snippet else ""
        rag_context = ""
        if rest_snippets:
            bullets = "\n".join(f"「{s}」" for s in rest_snippets)
            rag_context = f"其他相關 PTT 語料（風格參考）：\n{bullets}\n\n"

        # 群組記憶：只在主群回覆時套用；其他群組／私訊維持原本純 PTT 流程
        is_main_group = bool(MAIN_LINE_GROUP_ID) and chat_id == MAIN_LINE_GROUP_ID
        group_memory = ""
        group_persona = ""
        if is_main_group:
            if is_direct:
                # 點名提問（@bot）：純淨以問題本體檢索，不帶歷史文字干擾
                snippets = self.get_group_snippets(user_text)
            else:
                # 隨機插嘴：若為短詞/附和詞，併入前文話題一同檢索
                context_hint = _resolve_context_for_short_message(user_text, recent)
                query_for_memory = f"{context_hint} {user_text}".strip() if context_hint else user_text
                snippets = self.get_group_snippets(query_for_memory)
            if snippets:
                # 截斷每個 snippet 至 200 字，縮短 prompt 加速生成
                bullets = "\n".join(f"「{s[:200]}」" for s in snippets)
                group_memory = (
                    "群組相關回憶（可以自然引用當梗吐槽，例如『某某不是才剛...』；引用時可適度指名道姓）：\n"
                    "【注意】標有〔YYYY/MM〕的是高中時期或以前的舊事，引用時要點明「那時候」或「以前」，不要當成現在發生的事。\n"
                    f"{bullets}\n\n"
                )
            group_persona = "你也是這個群組的老成員，記得大家以前聊過的事、認識群裡每個人，能自然接梗並點名吐槽。\n"

            # 稱呼隨機化：只對「本波對話相關的人」注入本名/暱稱混用指令
            relevant_names: list[str] = []
            if current_speaker:
                relevant_names.append(current_speaker)
            for s in (snippets or []):
                for canonical in GROUP_ALIAS_MAP:
                    if canonical in s and canonical not in relevant_names:
                        relevant_names.append(canonical)
            # 只有部分回覆帶暱稱提示，其他時候直接叫本名，避免每句都用暱稱開頭
            nickname_hint = ""
            hint_prob = (_NICK_HINT_PROB_QUALITY
                         if any(self._has_quality_nickname(n) for n in relevant_names[:2]) else _NICK_HINT_PROB)
            if random.random() < hint_prob:
                nickname_hint = "".join(
                    self._nickname_prompt(n) for n in relevant_names[:2]
                )
            if nickname_hint:
                group_persona += (
                    "稱呼方式（這句如果會叫到下面的人，就用右邊的叫法代替本名；一句最多叫一次，不要放在句首，也不用解釋這個稱號）：\n"
                    f"{nickname_hint}"
                )

        cached_news = self._load_news_cache() if hasattr(self, "_news_cache_path") else []
        news_hint = ""
        if cached_news and random.random() < 0.5:
            headline = random.choice(cached_news)
            news_hint = f"今日時事（可以扯進來也可以不扯）：「{headline}」\n\n"

        examples = _format_examples(_select_examples(user_text))
        anti_repeat = ""
        if chat_id:
            recent_resp = self._recent_bot_responses(chat_id, n=3)
            if recent_resp:
                # 從前幾輪回應抓出已用過的吐槽關鍵字，明確禁止再嗆同一件事
                _used_insults = _detect_used_insults(recent_resp)
                _insult_hint = (
                    f"嚴禁再嗆「{'、'.join(_used_insults)}」（前幾輪已用過，換全新角度）：\n"
                    if _used_insults else ""
                )
                anti_repeat = (
                    "前幾輪 bot 已講過的回應（不得重複相同句型或相同吐槽點，請切入不同角度）：\n"
                    + "\n".join(f"- {r}" for r in recent_resp)
                    + "\n\n"
                    + _insult_hint
                    + "\n"
                )

        if is_direct:
            # 點名直接提問：直接對焦發問者與問題
            target_instruction = (
                f"點名提問：{speaker_label}\n"
                "請直接針對這個問題與群組相關回憶精準解答並犀利吐槽（認準發問者，適度指名道姓，一句話，不要解釋）："
            )
        else:
            context_topic = _resolve_context_for_short_message(user_text, recent)
            if context_topic:
                target_instruction = (
                    f"最新發言：{speaker_label}（接續前文 {context_topic} 的話題）\n"
                    "請順著整波群聊話題與最新發言插嘴吐槽（認準是誰在說話，適度指名道姓，一句話，不要解釋）："
                )
            else:
                target_instruction = (
                    f"最新發言：{speaker_label}\n"
                    "請順著整波群聊話題與最新發言插嘴吐槽（認準是誰在說話，適度指名道姓，一句話，不要解釋）："
                )

        user_prompt = (
            group_persona
            + f"以下是 PTT 鄉民的發言風格範例：\n{examples}\n\n"
            + push_example
            + rag_context
            + group_memory
            + news_hint
            + anti_repeat
            + target_instruction
        )

        # 建構訊息列表：system + 對話歷史（若是 @mention 則不塞前文歷史，避免干擾判斷）+ 當下 prompt
        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if chat_id and not is_direct:
            messages.extend(self._format_history_for_prompt(chat_id))
        messages.append({"role": "user", "content": user_prompt})

        raw = await self._generate_with_fallback(messages, tag="CHAT")
        elapsed = time.time() - t0
        if raw is None:
            logger.error(f"生成失敗 ({elapsed:.1f}s)")
            # 這是 provider 故障，不要偽裝成嘴砲人格回覆；否則會把 LLM 掛掉誤報成機器人故意嗆人。
            return "模型暫時沒回來，稍後再叫我。"
        logger.info(f"回應時間: {elapsed:.1f}s")
        logger.info(f"模型原始輸出: {repr(raw[:200])}")
        return self._sanitize_response(raw)

    REFUSAL_PATTERNS = re.compile(
        r'抱歉|我不能|無法協助|不適合|不應該|I cannot|I can\'t|I\'m sorry|sorry', re.IGNORECASE
    )
    REFUSAL_REPLIES = [
        "懶得理你，自己想。",
        "問這幹嘛，沒意義。",
        "笑死，這也要問。",
        "廢話少說。",
        "自己查啦，魯蛇。",
    ]

    def _sanitize_response(self, text):
        if not text:
            return "笑死，懶得理你。"
        clean_text = _STRAY_SCRIPT_RE.sub("", text)
        clean_text = re.sub(r'[ \t]{2,}', ' ', clean_text).strip()
        clean_text = re.sub(r'^([→推噓]|鄉民推：)\s*', '', clean_text)
        lines = [line.strip() for line in clean_text.split('\n') if line.strip()]
        if not lines:
            return "滾回去洗碗啦。"
        first = lines[0]
        if self.REFUSAL_PATTERNS.search(first):
            return random.choice(self.REFUSAL_REPLIES)
        # 整句被包在引號裡（模型把回覆當台詞引用）就拆掉；句中引用保留
        m = re.fullmatch(r'「([^「」]+)」|"([^"]+)"|“([^“”]+)”', first)
        if m:
            first = next(g for g in m.groups() if g)
        return first

    def _load_graduation_state(self) -> dict:
        try:
            return json.loads(self._graduation_state_path.read_text(encoding='utf-8'))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_graduation_state(self, state: dict):
        self._graduation_state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._graduation_state_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(self._graduation_state_path)

    def _save_news_cache(self, topics: list[str]) -> None:
        try:
            path = self._news_cache_path
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"date": date.today().isoformat(), "topics": topics}
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
            logger.info(f"[NEWS_CACHE] 已儲存 {len(topics)} 則新聞快取")
        except Exception as e:
            logger.warning(f"[NEWS_CACHE] 儲存失敗: {e}")

    def _load_news_cache(self) -> list[str]:
        try:
            data = json.loads(self._news_cache_path.read_text(encoding="utf-8"))
            if data.get("date") != date.today().isoformat():
                return []
            return data.get("topics", [])
        except Exception as e:
            logger.debug(f"[NEWS_CACHE] 載入失敗: {e}")
            return []

    def _fetch_trending_topics(self, limit: int = 5, timeout: float = 5.0) -> list[str]:
        """抓台灣 Google News 焦點新聞標題，作為倒數時事素材。失敗回 []。

        來源：Google News RSS (zh-TW/TW)，免費、免 key、台灣本地化。
        """
        try:
            url = "https://news.google.com/rss?hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
            req = urllib.request.Request(url, headers={"User-Agent": "SassyBot/1.0 (+graduation-countdown)"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            root = ET.fromstring(data)
            channel = root.find("channel")
            if channel is None:
                return []
            titles: list[str] = []
            for item in channel.findall("item"):
                t = item.find("title")
                if t is None or not t.text:
                    continue
                # Google News 標題常是 "標題 | 來源"，取 | 前當主標
                title = t.text.split("|")[0].strip()
                if title and title not in titles:
                    titles.append(title)
                if len(titles) >= limit:
                    break
            logger.info(f"[GRADUATION] 抓到 {len(titles)} 則時事: {titles[:3]}...")
            return titles
        except Exception as e:
            logger.warning(f"[GRADUATION] 抓時事失敗 (fallback 空): {e}")
            return []

    def _run_group_memory_update(self):
        """每日 03:30 增量把主群新訊息補進 group_memory 向量庫。"""
        logger.info("[GROUP_MEMORY] 開始增量更新群組記憶...")
        try:
            from scripts.index_group_memory import run as run_group_memory
            run_group_memory(rebuild=False)
            logger.info(f"[GROUP_MEMORY] 更新完成，目前 {self.group_collection.count()} 筆視窗。")
        except Exception as e:
            logger.error(f"[GROUP_MEMORY] 更新失敗: {e}")

    def _push_line_with_retry(self, message_text: str) -> bool:
        # _request_timeout=10.0：原本無 timeout，曾卡 16 分鐘才被 server 斷線
        for attempt in range(2):
            try:
                self.line_api.push_message(
                    PushMessageRequest(
                        to=LINE_GROUP_ID,
                        messages=[LineTextMessage(text=message_text)],
                    ),
                    _request_timeout=10.0,
                )
                if attempt == 1:
                    logger.info(f"[GRADUATION] 第二次重試推送成功: {repr(message_text)}")
                return True
            except Exception as e:
                logger.warning(f"[GRADUATION] 推送失敗 (attempt {attempt+1}/2): {e}")
                if attempt == 0:
                    time.sleep(2)
        return False

    def _stats_push_targets(self, period: str) -> list[str]:
        """決定要推播戰報的群組：優先 PUSH_GROUP_IDS 環境變數，否則取近期有發言的群組。"""
        env_ids = [g.strip() for g in os.getenv("PUSH_GROUP_IDS", "").split(",") if g.strip()]
        if env_ids:
            return env_ids
        try:
            from travel.db import get_conn
            from travel.period import period_filter
            pf, pp = period_filter(period)
            with get_conn() as conn:
                rows = conn.execute(
                    f"SELECT group_id FROM messages WHERE group_id != 'dm'{pf} "
                    f"GROUP BY group_id HAVING COUNT(*) >= 10",
                    pp,
                ).fetchall()
            return [r["group_id"] for r in rows]
        except Exception as e:
            logger.warning(f"[STATS_PUSH] 取得推播群組失敗: {e}")
            return [LINE_GROUP_ID] if LINE_GROUP_ID else []

    def _queue_stats_report(self, gid: str, period: str, period_label: str) -> None:
        """方案 D：群組戰報 Carousel 排進搭便車佇列（兩天內有效）。"""
        try:
            import line_bot.stats_cards as cards
            from line_bot.riders import enqueue
            from travel.stats import get_dashboard_data
            from travel.stats_extended import (
                get_leaderboard_data, get_interaction_data, get_topics_data,
            )
            carousel = cards.build_report_carousel(
                get_dashboard_data(gid, period=period),
                get_leaderboard_data(gid, period),
                get_interaction_data(gid, period),
                get_topics_data(gid, period),
                LIFF_URL, period_label,
            )
            enqueue(gid, f"report:{period}:{int(time.time())}", carousel, int(time.time()) + 2 * 86400)
        except Exception as e:
            logger.warning(f"[STATS_PUSH] 戰報排入失敗 group={gid}: {e}")

    def _watchdog_graduation_push(self):
        """09:05 補推 watchdog：若今日 state 不是 success/in_progress，重跑整個流程。"""
        _IN_PROGRESS_STALE_SECONDS = 480  # 主 job 正常 < 30s，給 8min buffer
        today = date.today().isoformat()
        state = self._load_graduation_state()
        status = state.get("status") if state.get("date") == today else None

        if status in ("success", "skipped"):
            logger.info("[GRADUATION][WATCHDOG] 今日已成功推送，no-op")
            return

        if status == "in_progress":
            ts_str = state.get("ts", "")
            try:
                ts = datetime.fromisoformat(ts_str)
                age = (datetime.now() - ts).total_seconds()
            except (ValueError, TypeError):
                age = 999999
            if age < _IN_PROGRESS_STALE_SECONDS:
                logger.info(f"[GRADUATION][WATCHDOG] 主 job in_progress 中（{age:.0f}s），跳過")
                return
            logger.warning(f"[GRADUATION][WATCHDOG] in_progress 卡死（{age:.0f}s > {_IN_PROGRESS_STALE_SECONDS}s），接管補推")
        else:
            logger.warning(f"[GRADUATION][WATCHDOG] 今日狀態={status or 'missing'}，補推")

        self.send_daily_graduation_message()

    def send_daily_graduation_message(self):
        """每天 09:00 推送鄉民風倒數訊息到 LINE 群組（內容見 _countdown_plan）。"""
        if not self.line_api or not LINE_GROUP_ID:
            logger.warning("[GRADUATION] LINE API 未初始化或 LINE_GROUP_ID 未設定，跳過推送")
            return

        today_iso = date.today().isoformat()
        state = self._load_graduation_state()
        if state.get("date") == today_iso and state.get("status") == "success":
            logger.info(f"[GRADUATION] 今日 ({today_iso}) 已成功推送，跳過")
            return

        plan = _countdown_plan(date.today())
        if plan is None:
            logger.info("[GRADUATION] 沒有要倒數的事件，不推送")
            self._save_graduation_state({"date": today_iso, "status": "skipped",
                                         "ts": datetime.now().isoformat(timespec='seconds')})
            return

        # Mark in_progress 鎖，防止 watchdog 與主 job 並發推送
        self._save_graduation_state({
            "date": today_iso,
            "status": "in_progress",
            "ts": datetime.now().isoformat(timespec='seconds'),
        })

        if not self.primary_client and not self.fallback_client:
            message_text = _countdown_fallback_message(plan)
        else:
            topics = self._fetch_trending_topics(limit=5)
            self._save_news_cache(topics)
            topics_section = ""
            if topics:
                bullets = "\n".join(f"- {t}" for t in topics)
                topics_section = f"\n以下是今天台灣熱門新聞：\n{bullets}\n"
            yesterday_hint = ""
            # state still holds yesterday's loaded value (before we wrote in_progress)
            yesterday_msg = state.get("message", "") if state.get("date") != today_iso else ""
            if yesterday_msg:
                yesterday_hint = f"\n（昨天的訊息是：「{yesterday_msg}」，今天請換個不同的新聞角度或主題，不要重複昨天的梗）\n"
            user_prompt = _countdown_user_prompt(plan, topics_section, yesterday_hint)
            try:
                messages = [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ]
                raw = asyncio.run(self._generate_with_fallback(messages, tag="GRADUATION"))
                if not raw or not raw.strip():
                    raise ValueError("LLM 回傳空字串")
                message_text = self._sanitize_response(raw)
                logger.info(f"[GRADUATION] LLM 生成: {repr(message_text)}")
            except Exception as e:
                logger.error(f"[GRADUATION] LLM 失敗，使用 fallback: {e}")
                message_text = _countdown_fallback_message(plan)

        full_text = f"{plan.header}\n{message_text}" if plan.header else message_text
        success = self._push_line_with_retry(full_text)
        new_state = {
            "date": today_iso,
            "message": message_text,
            "status": "success" if success else "failed",
            "ts": datetime.now().isoformat(timespec='seconds'),
        }
        self._save_graduation_state(new_state)
        if success:
            logger.info(f"[GRADUATION] 推送成功: {repr(full_text)}")
        else:
            logger.error(f"[GRADUATION] 推送失敗 (含 retry)，state 已記錄，等 09:05 watchdog 補推")


def run_line_server(brain: SassyBrain):
    """在獨立執行緒中跑 Flask LINE webhook server。"""
    flask_app = Flask(__name__)

    from line_bot.liff_api import liff_bp
    flask_app.register_blueprint(liff_bp)
    logger.info("[LIFF] Blueprint registered at /liff/*")

    @flask_app.route("/line/callback", methods=['POST'])
    def line_callback():
        signature = request.headers.get('X-Line-Signature', '')
        body = request.get_data(as_text=True)
        try:
            brain.line_handler.handle(body, signature)
        except InvalidSignatureError:
            abort(400)
        return 'OK'

    @flask_app.route("/performance", methods=['GET'])
    def performance():
        return jsonify({"status": "ok", "message": "Sassy PTT Bot is running"}), 200

    logger.info(f"LINE webhook server 啟動於 port {LINE_WEBHOOK_PORT}")
    flask_app.run(host="0.0.0.0", port=LINE_WEBHOOK_PORT, threaded=True, use_reloader=False)


def main():
    brain = SassyBrain()

    if brain.line_handler:
        run_line_server(brain)
    else:
        logger.error("LINE_CHANNEL_SECRET / LINE_CHANNEL_ACCESS_TOKEN 未設定，無法啟動。")


if __name__ == "__main__":
    main()
