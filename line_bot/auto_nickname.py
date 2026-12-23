"""自動取綽號：素材夠、而且真的有值得叫的特徵時，才替成員新增一個稱號到 aliases.json。

每天檢查一次，多數日子什麼都不做：
1. 累積到足夠的新發言才輪到這個人（due_for_check）
2. LLM 提候選，每個候選要附上是哪幾則發言撐起來的；程式核對這些發言真的存在、而且橫跨不同天，
   只發生過一次的事不能當稱號
3. 另一次 LLM 呼叫當評審，給 1～5 分，未達 MIN_WEIGHT 就不收，寧缺勿濫

保留規則（每人最多 MAX_AUTO_ALIASES 個，與手寫的 `aliases` 分開）：
- 目前分數 = 權重 × 隨時間衰減；之後的發言仍撐得起來就重新起算（last_seen）
- 滿了以後，新稱號要贏過最低分的那個才換；分數太低會自動退場
- 在 aliases.json 的該筆加 `"pinned": true` 可永久保留

不在群組公布，LIFF「稱號」頁可查看。

用法：
    python -m line_bot.auto_nickname --dry-run          # 只印結果不寫檔
    python -m line_bot.auto_nickname --dry-run --force  # 忽略「素材夠不夠新」的限制
    python -m line_bot.auto_nickname                    # 實際寫入 aliases.json
"""
import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import time
from datetime import date

from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


MAX_AUTO_ALIASES = 3
WINDOW_DAYS = 90         # 看多久以內的發言
SAMPLE_SIZE = 400        # 每人送進 LLM 的發言數（平均取樣整段期間）
MIN_WINDOW_MSGS = 60     # 期間內發言少於此數，看不出特徵，不取
MIN_GAP_DAYS = 14        # 同一個人兩次檢查至少隔幾天
NEW_MSGS = 120           # 上次檢查後累積這麼多新發言就再看一次
QUIET_NEW_MSGS = 40      # 話少的人：累積較少，但要隔 QUIET_GAP_DAYS 天
QUIET_GAP_DAYS = 30

MIN_NAME_CHARS = 2
MAX_NAME_CHARS = 6       # 超過就不順口，機器人用不出來
MAX_REASON_CHARS = 60
MIN_EVIDENCE = 3         # 至少幾則發言撐得起來
MIN_EVIDENCE_DAYS = 2    # 而且要分布在至少幾天
MIN_WEIGHT = 4           # 評審低於此分不收

LEGACY_WEIGHT = 2        # 舊制（每週硬取）的稱號沒有權重，當作 2 分
HALF_LIFE_DAYS = 60
TOP_HALF_LIFE_DAYS = 365  # 滿分稱號衰減得慢很多
EXPIRE_SCORE = 1.0
_DAY_MS = 86400 * 1000


def due_for_check(new_msgs: int, window_msgs: int, days_since: float | None) -> bool:
    """days_since：距離上次檢查幾天，None＝從沒檢查過。"""
    if window_msgs < MIN_WINDOW_MSGS:
        return False
    if days_since is None:
        return True
    return ((days_since >= MIN_GAP_DAYS and new_msgs >= NEW_MSGS)
            or (days_since >= QUIET_GAP_DAYS and new_msgs >= QUIET_NEW_MSGS))


def alias_score(alias: dict, today: date | None = None) -> float:
    """稱號目前的分數：權重隨「最後一次有發言佐證」的時間衰減；釘選的永遠最高。"""
    if alias.get("pinned"):
        return float("inf")
    weight = alias.get("weight", LEGACY_WEIGHT)
    try:
        seen = date.fromisoformat(alias.get("last_seen") or alias.get("created", ""))
    except ValueError:
        return 0.0
    age = max(0, ((today or date.today()) - seen).days)
    return weight * 0.5 ** (age / (TOP_HALF_LIFE_DAYS if weight >= 5 else HALF_LIFE_DAYS))


def is_quality(alias: dict) -> bool:
    """通過評審（或手動釘選）的稱號，機器人會更常拿來用。"""
    return bool(alias.get("pinned")) or alias.get("weight", 0) >= MIN_WEIGHT


def drop_expired(entry: dict, today: date | None = None) -> bool:
    autos = entry.get("auto_aliases", [])
    kept = [a for a in autos if alias_score(a, today) >= EXPIRE_SCORE]
    if len(kept) == len(autos):
        return False
    entry["auto_aliases"] = kept
    return True


def push_auto_alias(entry: dict, alias: dict, today: date | None = None,
                    max_n: int = MAX_AUTO_ALIASES) -> bool:
    """加入新稱號；滿了就換掉目前分數最低的，但新的要比它高分才換。回傳是否有加。"""
    autos = entry.setdefault("auto_aliases", [])
    if alias["name"] in set(entry.get("aliases", [])) | {a["name"] for a in autos}:
        return False
    if len(autos) >= max_n:
        weakest = min(autos, key=lambda a: alias_score(a, today))
        if alias_score(alias, today) <= alias_score(weakest, today):
            return False
        autos.remove(weakest)
    autos.append(alias)
    return True


def _parse_json(raw: str | None) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _valid_evidence(ids, lines: list[dict]) -> list[int]:
    """只留真的存在的發言編號；則數或天數不夠回空。"""
    if not isinstance(ids, list):
        return []
    good = sorted({i for i in ids if isinstance(i, int) and 0 <= i < len(lines)})
    if len(good) < MIN_EVIDENCE or len({lines[i]["day"] for i in good}) < MIN_EVIDENCE_DAYS:
        return []
    return good


def parse_candidates(raw: str | None, lines: list[dict], taken: set[str]) -> list[dict]:
    """候選稱號：名字長度、撞名、證據都要過關。"""
    items = _parse_json(raw).get("candidates")
    out = []
    for c in items if isinstance(items, list) else []:
        if not isinstance(c, dict):
            continue
        name, reason = str(c.get("name", "")).strip(), str(c.get("reason", "")).strip()
        evidence = _valid_evidence(c.get("evidence"), lines)
        if (MIN_NAME_CHARS <= len(name) <= MAX_NAME_CHARS and reason and evidence
                and name not in taken and name not in {o["name"] for o in out}):
            out.append({"name": name, "reason": reason, "evidence": evidence})
    return out


def parse_verdict(raw: str | None, candidates: list[dict]) -> list[dict]:
    """評審結果：回傳達標的候選（附 weight），高分在前。"""
    scores = _parse_json(raw).get("scores")
    out = []
    for s in scores if isinstance(scores, list) else []:
        if not isinstance(s, dict):
            continue
        c = next((c for c in candidates if c["name"] == s.get("name")), None)
        w = s.get("weight")
        if c and isinstance(w, int) and MIN_WEIGHT <= w <= 5 and c["name"] not in {o["name"] for o in out}:
            out.append({**c, "weight": w})
    return sorted(out, key=lambda c: -c["weight"])


def build_prompt(member: str, entry: dict, lines: list[dict], taken: set[str]) -> str:
    current = [a["name"] for a in entry.get("auto_aliases", [])]
    others = taken - set(entry.get("aliases", [])) - set(current)
    numbered = "\n".join(f"[{i}] {ln['day'][5:]} {ln['text']}" for i, ln in enumerate(lines))
    return (
        f"以下是 LINE 朋友群組成員「{member}」最近 {WINDOW_DAYS} 天的部分發言，格式是「[編號] 月-日 內容」：\n"
        f"{numbered}\n\n"
        f"他已經有的外號：{'、'.join(entry.get('aliases', []) + current) or '（無）'}\n"
        f"別人的稱號（不要撞名或只換一兩個字）：{'、'.join(sorted(others)[:60]) or '（無）'}\n\n"
        "幫他想稱號，要是朋友真的會一直拿來叫他的那種。\n"
        f"1. 只用「反覆出現」的特徵：口頭禪、固定的興趣、老毛病、常做的事。每個稱號要能指出至少 {MIN_EVIDENCE} 則、"
        f"分布在不同天的發言當證據。只發生過一次的事、一句剛好好笑的話，都不要。\n"
        f"2. {MIN_NAME_CHARS}～{MAX_NAME_CHARS} 個字，越短越好，唸起來順口，群組裡的人不用解釋就懂。"
        "要能直接代替名字放進句子：「＿＿又遲到了」「問＿＿啊」。\n"
        "3. 不要把整件事濃縮成一串字再加「王」或「仔」（像「好市多試喝清場王」這種就是失敗的）；"
        "句型要有變化，職稱、頭銜、角色、諧音、改他的名字都可以。\n"
        "4. 可以酸，但不碰外貌、家人、生病、感情狀況（包括暈船、曖昧、分手）、財務困難、性。\n"
        "5. 上面只有他本人的發言；他提到的別人的事，不要當成他的。\n"
        f"6. reason 一句話（{MAX_REASON_CHARS} 字內，用「他／她」以外的寫法，直接省略主詞）說明這個稱號的由來。\n"
        "7. 想不到夠好的就少給，沒有就給空陣列，不要湊數。最多 5 個。\n"
        f"另外，他目前的稱號（{'、'.join(current) or '無'}）之中，如果有哪個在上面的發言裡仍有至少 {MIN_EVIDENCE} 則"
        "不同天的證據，列在 still_fits。\n"
        '只輸出 JSON：{"candidates": [{"name": "", "reason": "", "evidence": [編號]}], '
        '"still_fits": [{"name": "", "evidence": [編號]}]}'
    )


def build_judge_prompt(member: str, entry: dict, candidates: list[dict], lines: list[dict],
                       others: list[str] | None = None) -> str:
    blocks = []
    for c in candidates:
        ev = "\n".join(f"  - {lines[i]['day'][5:]} {lines[i]['text']}" for i in c["evidence"][:8])
        blocks.append(f"「{c['name']}」：{c['reason']}\n{ev}")
    return (
        f"你是 LINE 朋友群組的老成員，要幫「{member}」（外號：{'、'.join(entry.get('aliases', [])) or '無'}）挑稱號。"
        "以下是候選，附上由來和他本人的發言：\n\n" + "\n\n".join(blocks) + "\n\n"
        "嚴格給每個候選 1～5 分：\n"
        "5＝一聽就知道在講他，順口又好笑，可以叫一整年\n"
        "4＝特徵真的反覆出現，放進句子很自然，叫幾個月不會膩\n"
        "3＝還行，但普通、繞口，或套在很多人身上都成立\n"
        "2＝要解釋才懂，或其實只是一次性的事\n"
        "1＝證據撐不起來，或碰到外貌、家人、生病、感情狀況（包括暈船、曖昧、分手）、財務困難、性\n"
        f"別人已經有的稱號：{'、'.join(others or []) or '無'}。跟這些講的是同一個特徵（例如都在講揪團）就給 2 分以下，"
        "每個人要有自己的梗。\n"
        "多數候選應該落在 3 分以下；同一個特徵的幾個候選只留最好的，其他給 2 分以下。\n"
        '只輸出 JSON：{"scores": [{"name": "", "weight": 整數}]}'
    )


def _fetch_counts(conn, group_id: str, now_ms: int) -> dict[str, int]:
    return dict(conn.execute(
        """SELECT user_name, COUNT(*) FROM messages
           WHERE group_id = ? AND type = 'text' AND is_deleted = 0 AND timestamp >= ?
           GROUP BY user_name""", (group_id, now_ms - WINDOW_DAYS * _DAY_MS)).fetchall())


def _count_since(conn, group_id: str, user_name: str, since_ms: int) -> int:
    return conn.execute(
        """SELECT COUNT(*) FROM messages
           WHERE group_id = ? AND user_name = ? AND type = 'text' AND is_deleted = 0 AND timestamp > ?""",
        (group_id, user_name, since_ms)).fetchone()[0]


def _fetch_lines(conn, group_id: str, user_name: str, since_ms: int) -> list[dict]:
    """整段期間平均取樣，不然話多的人只看得到最近幾天，看不出反覆出現的特徵。"""
    rows = conn.execute(
        """SELECT content, date(timestamp/1000, 'unixepoch', 'localtime') FROM messages
           WHERE group_id = ? AND user_name = ? AND type = 'text' AND is_deleted = 0
             AND timestamp >= ? AND LENGTH(content) > 2 AND content NOT LIKE '[%'
             AND content NOT LIKE 'http%'
           ORDER BY timestamp""",
        (group_id, user_name, since_ms)).fetchall()
    step = max(1.0, len(rows) / SAMPLE_SIZE)
    picked = [rows[int(i * step)] for i in range(min(len(rows), SAMPLE_SIZE))]
    return [{"text": r[0].replace("\n", " ")[:120], "day": r[1]} for r in picked]


class BlockedKeyword(Exception):
    """CGU 閘道因禁用關鍵字拒收。"""
    def __init__(self, word: str):
        super().__init__(word)
        self.word = word


def _blocked_word(err: Exception) -> str | None:
    if "content_blocked" not in str(err):
        return None
    m = re.search(r"「([^」]+)」", str(err))
    return m.group(1) if m else None


async def _generate(prompt: str, temperature: float = 1.0) -> str | None:
    messages = [{"role": "user", "content": prompt}]
    # 呼叫時才讀 env：以 script 執行時 .env 在 import 之後才載入
    from llm_keys import cgu_chat
    model = os.getenv("NICKNAME_MODEL", "gpt-6.1-sol")
    try:
        return await cgu_chat(model=model, messages=messages, temperature=temperature,
                              max_completion_tokens=8000, timeout=90)
    except Exception as e:
        word = _blocked_word(e)
        if word:
            raise BlockedKeyword(word) from e
        logger.warning(f"[NICKNAME] {model} 失敗: {e}")
    providers = (
        (os.getenv("FALLBACK_BASE_URL", "https://raygoai.cc/v1"), os.getenv("FALLBACK_API_KEY", ""),
         os.getenv("FALLBACK_MODEL", "deepseek-v4-pro")),
    )
    for base, key, model in providers:
        if not key:
            continue
        try:
            async with AsyncOpenAI(base_url=base, api_key=key) as client:
                resp = await client.chat.completions.create(
                    model=model, messages=messages, temperature=temperature,
                    max_completion_tokens=8000, timeout=90,
                )
            return resp.choices[0].message.content
        except Exception as e:
            logger.warning(f"[NICKNAME] {model} 失敗: {e}")
    return None


def _save_aliases(data: dict) -> None:
    """先備份再以暫存檔 + rename 寫入，避免 bot 讀到寫一半的 JSON。"""
    from corpus_config import ALIASES_FILE_PATH
    shutil.copy2(ALIASES_FILE_PATH, ALIASES_FILE_PATH.with_suffix(".json.bak"))
    tmp = ALIASES_FILE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, ALIASES_FILE_PATH)


def _drop_blocked(lines: list[dict], blocked: str) -> list[dict]:
    return [ln for ln in lines if blocked not in ln["text"]]


def _review_member(member: str, entry: dict, lines: list[dict], taken: set[str],
                   others: list[str] | None = None) -> dict | None:
    """回傳 {"new": [達標稱號], "still_fits": [名字]}；LLM 沒回應時回 None（下次再試）。"""
    for _ in range(4):
        try:
            raw = asyncio.run(_generate(build_prompt(member, entry, lines, taken)))
            break
        except BlockedKeyword as e:   # 閘道不收這個詞：不送含這個詞的發言
            fewer = _drop_blocked(lines, e.word)
            if len(fewer) == len(lines):
                return None
            lines = fewer
    else:
        return None
    if not _parse_json(raw):
        return None
    current = {a["name"] for a in entry.get("auto_aliases", [])}
    fits = _parse_json(raw).get("still_fits")
    still = [f["name"] for f in (fits if isinstance(fits, list) else [])
             if isinstance(f, dict) and f.get("name") in current and _valid_evidence(f.get("evidence"), lines)]
    candidates = parse_candidates(raw, lines, taken)
    if not candidates:
        return {"new": [], "still_fits": still}
    try:
        verdict = asyncio.run(_generate(build_judge_prompt(member, entry, candidates, lines, others), temperature=0.2))
    except BlockedKeyword:
        return None
    if not _parse_json(verdict):
        return None
    good = parse_verdict(verdict, candidates)
    # 還沒有通過評審的稱號時一次補滿，之後每次最多新增一個
    slots = MAX_AUTO_ALIASES if not any(is_quality(a) for a in entry.get("auto_aliases", [])) else 1
    return {"new": good[:slots], "still_fits": still}


def refresh_nicknames(dry_run: bool = False, force: bool = False) -> list[dict]:
    """每日檢查：素材夠的成員才評估。回傳新增的稱號。"""
    from corpus_config import load_aliases
    from travel.db import get_conn

    group_id = os.getenv("MAIN_LINE_GROUP_ID", "")
    if not group_id:
        logger.warning("[NICKNAME] MAIN_LINE_GROUP_ID 未設定，跳過")
        return []

    aliases = load_aliases()
    now_ms = int(time.time() * 1000)
    today = date.today()
    taken = {n for e in aliases.values()
             for n in e.get("aliases", []) + [a["name"] for a in e.get("auto_aliases", [])]} | set(aliases)

    todo = []
    with get_conn() as conn:
        for member, window_msgs in _fetch_counts(conn, group_id, now_ms).items():
            if member not in aliases:
                continue
            checked = aliases[member].get("auto_checked_ms")
            days_since = (now_ms - checked) / _DAY_MS if checked else None
            new_msgs = _count_since(conn, group_id, member, checked or 0)
            if due_for_check(new_msgs, window_msgs, None if force else days_since):
                todo.append((member, _fetch_lines(conn, group_id, member, now_ms - WINDOW_DAYS * _DAY_MS)))

    reviews: dict[str, dict] = {}
    for member, lines in todo:
        others = [a["name"] for m, e in aliases.items() if m != member
                  for a in e.get("auto_aliases", []) if is_quality(a)]
        others += [c["name"] for r in reviews.values() for c in r["new"]]
        review = _review_member(member, aliases[member], lines, taken, others)
        if review is None:
            logger.warning(f"[NICKNAME] {member} 沒有可用的 LLM 回應，下次再試")
            continue
        reviews[member] = review
        taken |= {c["name"] for c in review["new"]}

    # 寫入前重讀，避免蓋掉跑 LLM 期間手動改過的內容
    latest = load_aliases()
    changed = False
    added = []
    for member, entry in latest.items():
        review = reviews.get(member)
        if review:
            entry["auto_checked_ms"] = now_ms
            changed = True
            for a in entry.get("auto_aliases", []):
                if a["name"] in review["still_fits"]:
                    a["last_seen"] = today.isoformat()
            for c in review["new"]:
                alias = {"name": c["name"], "reason": c["reason"], "created": today.isoformat(),
                         "last_seen": today.isoformat(), "weight": c["weight"],
                         "evidence": len(c["evidence"]), "window_days": WINDOW_DAYS}
                if push_auto_alias(entry, alias, today):
                    added.append({"member": member, **alias})
        changed |= drop_expired(entry, today)
    logger.info(f"[NICKNAME] 檢查 {len(todo)} 人，新增 {len(added)} 個稱號")
    if changed and not dry_run:
        _save_aliases(latest)
    return added


if __name__ == "__main__":
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只印結果，不寫入 aliases.json")
    ap.add_argument("--force", action="store_true", help="忽略距離上次檢查的時間與新發言數")
    args = ap.parse_args()
    for r in refresh_nicknames(dry_run=args.dry_run, force=args.force):
        print(f"{r['member']} → {r['name']}（{r['weight']} 分，{r['evidence']} 則佐證）：{r['reason']}")
