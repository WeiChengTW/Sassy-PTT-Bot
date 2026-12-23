"""每日倒數的內容：考研期間照各校筆試日提醒，全部考完切回畢業倒數。

考試日取自 EXAM_SCHEDULE_URL（grad-exam-116 的 data.json，每天自動核對各校官網）。
每次成功抓取都存到本機快取；抓不到就用快取。只收資工所有筆試的學校（書審／面試不算）。
學校與日期由程式直接寫進訊息（header），LLM 只負責吐槽那句，避免講錯考試日。
"""
import json
import logging
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)
_WEEKDAYS = "一二三四五六日"


@dataclass
class Plan:
    kind: str      # exam（倒數下一場）/ exam_day / countdown（一般事件）/ arrived（事件當天）
    event: str
    days: int
    header: str = ""
    schools: str = ""   # 今天（exam_day）或下一場的學校


def parse_exams(raw: dict) -> dict[date, list[str]]:
    exams: dict[date, list[str]] = {}
    for s in raw.get("schools") or []:
        if s.get("csie") != "exam":
            continue
        name = str(s.get("name") or "").strip()[:12]
        for iso in s.get("exam") or []:
            try:
                d = date.fromisoformat(iso)
            except (TypeError, ValueError):
                logger.warning(f"[EXAM] {name} 日期格式錯誤，略過: {iso!r}")
                continue
            if name:
                exams.setdefault(d, []).append(name)
    return dict(sorted(exams.items()))


def _fetch(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read(1_000_000))


def load_exams(url: str, cache: Path, fetch=_fetch) -> dict[date, list[str]]:
    """抓最新日程；失敗或內容空白時用上次的快取。沒設網址 → 空（不啟用考研模式）。"""
    if not url:
        return {}
    try:
        raw = fetch(url)
        exams = parse_exams(raw)
        if exams:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache)
            return exams
        logger.warning("[EXAM] 日程沒有任何筆試日，改用快取")
    except Exception as e:
        logger.warning(f"[EXAM] 抓日程失敗，改用快取: {e}")
    try:
        return parse_exams(json.loads(cache.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def _day(d: date) -> str:
    return f"{d.month}/{d.day}（{_WEEKDAYS[d.weekday()]}）"


def plan_for(today: date, exams: dict[date, list[str]], fallback: tuple[str, date] | None,
             graduation: date) -> Plan | None:
    """今天要推什麼。None＝沒有事件了，不推（不耗推播額度）。"""
    upcoming = [(d, "、".join(names)) for d, names in sorted(exams.items()) if d > today]
    if today in exams:
        schools = "、".join(exams[today])
        header = f"📝 今天考試：{schools}\n"
        if upcoming:
            d, nxt = upcoming[0]
            header += f"下一場：{nxt} {_day(d)}，還有 {(d - today).days} 天"
        else:
            header += "這是最後一場"
        return Plan("exam_day", "考研", 0, header, schools)
    if upcoming:
        d, schools = upcoming[0]
        days = (d - today).days
        if days == 1:
            header = f"📝 明天考試：{schools} {_day(d)}"
        else:
            label = "考研第一場" if d == min(exams) else "下一場"
            header = f"📝 {label}：{schools} {_day(d)}，還有 {days} 天"
        return Plan("exam", "考研", days, header, schools)

    # 沒有考試了（或日程從來沒抓到）：其他設定的事件 → 畢業
    for event, target in (*([fallback] if fallback and not exams else []), ("畢業", graduation)):
        days = (target - today).days
        if days >= 0:
            return Plan("countdown" if days else "arrived", event, days)
    return None
