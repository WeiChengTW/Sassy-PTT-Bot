"""年度回顧：個人版與群組版的故事卡資料。全部由資料庫統計，不呼叫 LLM。

回傳的欄位沒有足夠資料時為 None／空陣列，前端會略過那張卡。
"""
import json
import math
from datetime import datetime

from travel.badges import compute_badge_emoji
from travel.db import get_conn
from travel.leaderboards import _topic_starts
from travel.period import period_filter
from travel.quotes import _LAUGH_RE, fetch_candidates
from travel.stats_extended import _longest_date_streak, _resolve_name

MIN_MSGS = 30            # 少於此數不做回顧
MIN_AWARD_MSGS = 100     # 稱號比的是比例，發言太少的人比例會失真
NEAR_MS = 2 * 60 * 1000  # 兩人前後 2 分鐘內接連發言＝接話
REAL = "user_id NOT LIKE 'imported:%'"

# (key, 稱號, 說明)；說明的 {v} 為本人數值、{x} 為群組平均的倍數
AWARDS = [
    ("night", "深夜守門人", "{v} 的訊息在凌晨 0–5 點送出，是群組平均的 {x} 倍"),
    ("morning", "早八戰士", "{v} 的訊息在早上 5–9 點送出，是群組平均的 {x} 倍"),
    ("sticker", "貼圖外交官", "{v} 的訊息是貼圖，是群組平均的 {x} 倍"),
    ("media", "現場記者", "{v} 的訊息是照片或影片，是群組平均的 {x} 倍"),
    ("starts", "話題點火人", "{v} 的訊息是冷場後第一個開口，是群組平均的 {x} 倍"),
    ("length", "小作文作者", "平均一則 {v}，是群組平均的 {x} 倍"),
    ("laugh", "笑點擔當", "{v} 的訊息在笑，是群組平均的 {x} 倍"),
]


def available_years(group_id: str, user_id: str | None = None) -> list[int]:
    """訊息數足夠做回顧的年份，新到舊。"""
    who, params = (" AND user_id=?", [user_id]) if user_id else ("", [])
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT CAST(strftime('%Y', timestamp/1000,'unixepoch','localtime') AS INTEGER) AS y
                FROM messages WHERE group_id=? AND {REAL}{who}
                GROUP BY y HAVING COUNT(*) >= ? ORDER BY y DESC""",
            (group_id, *params, MIN_MSGS)).fetchall()
    return [r["y"] for r in rows]


def _json_list(raw) -> list:
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _keywords(rows: list, user_id: str | None, limit: int = 5) -> list[dict]:
    """年度關鍵字。個人版偏好「比別人更常講」的詞，不然每個人都一樣。"""
    total: dict[str, int] = {}
    mine: dict[str, int] = {}
    for r in rows:
        for w in {str(k).strip() for k in _json_list(r["keywords"])}:
            if not 2 <= len(w) <= 8 or w.isdigit():
                continue
            total[w] = total.get(w, 0) + 1
            if r["user_id"] == user_id:
                mine[w] = mine.get(w, 0) + 1
    pool = mine if user_id else total
    score = (lambda w: pool[w] * math.sqrt(pool[w] / total[w])) if user_id else (lambda w: pool[w])
    top = sorted((w for w in pool if pool[w] >= 3), key=lambda w: (-score(w), w))[:limit]
    return [{"word": w, "count": pool[w]} for w in top]


def _sticker(rows: list) -> dict | None:
    count: dict[str, int] = {}
    for r in rows:
        if r["type"] != "sticker":
            continue
        try:
            sid = str((json.loads(r["metadata"] or "{}") or {}).get("sticker_id") or "")
        except ValueError:
            continue
        if sid.isdigit():
            count[sid] = count.get(sid, 0) + 1
    if not count:
        return None
    sid = max(count, key=lambda s: count[s])
    if count[sid] < 3:
        return None
    return {"sticker_id": sid, "count": count[sid], "total": sum(count.values())}


def _partner(conn, rows: list, user_id: str) -> dict | None:
    """最佳拍檔：前後 2 分鐘內跟你接連發言最多次的人。"""
    count: dict[str, int] = {}
    for a, b in zip(rows, rows[1:]):
        if a["user_id"] != b["user_id"] and user_id in (a["user_id"], b["user_id"]) \
                and b["timestamp"] - a["timestamp"] <= NEAR_MS:
            other = b["user_id"] if a["user_id"] == user_id else a["user_id"]
            count[other] = count.get(other, 0) + 1
    if not count:
        return None
    uid = max(count, key=lambda u: count[u])
    return {"name": _resolve_name(conn, uid), "count": count[uid]} if count[uid] >= 10 else None


def _metrics(rows: list, starts: dict[str, int]) -> dict[str, dict]:
    """每人的稱號指標（比例或平均）。"""
    acc: dict[str, dict] = {}
    for r in rows:
        m = acc.setdefault(r["user_id"], dict(n=0, text=0, chars=0, night=0, morning=0, sticker=0, media=0, laugh=0))
        m["n"] += 1
        m["night"] += r["h"] < 5
        m["morning"] += 5 <= r["h"] < 9
        m["sticker"] += r["type"] == "sticker"
        m["media"] += r["type"] in ("image", "video")
        if r["type"] == "text" and r["content"]:
            m["text"] += 1
            m["chars"] += len(r["content"])
            m["laugh"] += bool(_LAUGH_RE.search(r["content"]))
    out = {}
    for uid, m in acc.items():
        if m["n"] >= MIN_AWARD_MSGS:
            out[uid] = {k: m[k] / m["n"] for k in ("night", "morning", "sticker", "media", "laugh")}
            out[uid]["starts"] = starts.get(uid, 0) / m["n"]
            out[uid]["length"] = m["chars"] / m["text"] if m["text"] else 0
    return out


def _award_text(key: str, tpl: str, value: float, ratio: float) -> str:
    v = f"{value:.0f} 個字" if key == "length" else f"{value * 100:.0f}%" if value >= 0.095 else f"{value * 100:.1f}%"
    return tpl.format(v=v, x=f"{ratio:.1f}")


def _awards(metrics: dict[str, dict]) -> dict[str, dict]:
    """每人一個稱號：取自己超出群組平均最多的那一項。回傳 user_id → {title, reason, ratio}。"""
    if len(metrics) < 3:
        return {}
    avg = {k: sum(m[k] for m in metrics.values()) / len(metrics) for k, _, _ in AWARDS}
    out = {}
    for uid, m in metrics.items():
        ratio, key, title, tpl = max(
            ((m[k] / avg[k] if avg[k] else 0), k, t, d) for k, t, d in AWARDS)
        if ratio >= 1.2:
            out[uid] = {"title": title, "reason": _award_text(key, tpl, m[key], ratio), "ratio": round(ratio, 2)}
        else:
            out[uid] = {"title": "平衡大師", "reason": "作息、貼圖、話題樣樣都貼近群組平均，是最標準的群友", "ratio": 1.0}
    return out


def _quote(cands: list[dict], user_id: str | None) -> dict | None:
    """最受歡迎的一句：先看引起的反應，再看情緒強度。"""
    pool = [c for c in cands if user_id is None or c["user_id"] == user_id]
    if not pool:
        return None
    c = max(pool, key=lambda c: (min(c["laughs"], 5) + min(c["replies"], 5), c["score"], len(c["content"])))
    return {"content": c["content"], "user_name": c["user_name"], "timestamp": c["timestamp"],
            "laughs": c["laughs"], "replies": c["replies"]}


def _trips(conn, group_id: str, user_id: str | None, start_ms: int, end_ms: int) -> dict | None:
    who, params = ("""AND EXISTS (SELECT 1 FROM trip_participants p
                       WHERE p.trip_id=t.id AND p.user_id=?)""", [user_id]) if user_id else ("", [])
    rows = conn.execute(
        f"""SELECT t.* FROM trips t WHERE t.group_id=? AND t.start_date>=? AND t.start_date<? {who}
            ORDER BY t.start_date""", (group_id, start_ms // 1000, end_ms // 1000, *params)).fetchall()
    if not rows:
        return None
    items = [{"id": r["id"], "title": r["title"], "start_date": r["start_date"],
              "emoji": compute_badge_emoji(dict(r))} for r in rows]
    return {"count": len(items), "items": items[-6:]}


def compute_recap(group_id: str, year: int, user_id: str | None = None) -> dict | None:
    """user_id 有給＝個人版，否則群組版。訊息太少回 None。"""
    from travel.period import parse_period
    period = str(year)
    start_ms, end_ms = parse_period(period)
    # 還沒發生的旅行不算進今年的回顧
    end_ms = min(end_ms, int(datetime.now().timestamp() * 1000))
    pf, pp = period_filter(period)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT user_id, type, content, keywords, metadata, timestamp,
                       CAST(strftime('%H', timestamp/1000,'unixepoch','localtime') AS INTEGER) AS h,
                       date(timestamp/1000,'unixepoch','localtime') AS d
                FROM messages WHERE group_id=?{pf} AND {REAL} ORDER BY timestamp""",
            (group_id, *pp)).fetchall()
        mine = [r for r in rows if r["user_id"] == user_id] if user_id else rows
        if len(mine) < MIN_MSGS:
            return None

        per_user: dict[str, int] = {}
        for r in rows:
            per_user[r["user_id"]] = per_user.get(r["user_id"], 0) + 1
        ranking = sorted(per_user, key=lambda u: -per_user[u])

        hours, months, days = [0] * 24, [0] * 12, {}
        for r in mine:
            hours[r["h"]] += 1
            months[int(r["d"][5:7]) - 1] += 1
            days[r["d"]] = days.get(r["d"], 0) + 1
        busiest = max(days, key=lambda d: days[d])
        streak = _longest_date_streak(sorted(days))
        awards = _awards(_metrics(rows, _topic_starts(conn, group_id, period)))
        cands = fetch_candidates(group_id, period)

        data = {
            "scope": "me" if user_id else "group",
            "year": year,
            "partial_until": rows[-1]["d"] if year == datetime.now().year else None,
            "total": len(mine),
            "active_days": len(days),
            "months": months,
            "hours": hours,
            "peak_hour": hours.index(max(hours)),
            "busiest_day": {"date": busiest, "count": days[busiest]},
            "streak": streak if streak and streak["days"] >= 3 else None,
            "keywords": _keywords(rows, user_id),
            "sticker": _sticker(mine),
            "quote": _quote(cands, user_id),
            "trips": _trips(conn, group_id, user_id, start_ms, end_ms),
        }
        if user_id:
            data.update({
                "name": _resolve_name(conn, user_id),
                "rank": ranking.index(user_id) + 1,
                "members": len(ranking),
                "share_percent": round(len(mine) * 100 / len(rows), 1),
                "partner": _partner(conn, rows, user_id),
                "award": awards.get(user_id),
            })
        else:
            best: dict[str, tuple] = {}   # 同稱號只頒給倍數最高的人
            for uid, a in awards.items():
                if a["ratio"] >= 1.2 and a["ratio"] > best.get(a["title"], (0,))[0]:
                    best[a["title"]] = (a["ratio"], uid, a["reason"])
            data.update({
                "members": len(ranking),
                "top_members": [{"name": _resolve_name(conn, u), "count": per_user[u]} for u in ranking[:3]],
                "awards": [{"title": t, "name": _resolve_name(conn, u), "reason": why}
                           for t, (_, u, why) in sorted(best.items(), key=lambda x: -x[1][0])[:5]],
            })
    return data
