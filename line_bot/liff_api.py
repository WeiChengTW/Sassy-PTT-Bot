"""Flask Blueprint — LIFF API endpoints（一般 + 管理員）。"""
import os
import time
import urllib.parse
import urllib.request

from flask import Blueprint, g, request, jsonify

from travel.stats import get_dashboard_data, get_trips_list, get_trip_detail, get_user_badges
from travel.trip_crud import create_trip, add_participants, end_trip, set_participants
from travel.badges import award_badges_for_trip
from travel.stats_extended import (
    get_leaderboard_data, get_interaction_data,
    get_topics_data, get_profile_data, get_profile_extras,
    get_pulse_data, get_compare_data,
)
from travel.leaderboards import get_all_boards
from travel.cache import cached

liff_bp = Blueprint("liff", __name__, url_prefix="/liff")

# 「重新分析」背景工作鎖：同時間只跑一個
import threading as _threading
_analysis_lock = _threading.Lock()

# token → (user_id, expiry_epoch)
_token_cache: dict[str, tuple[str, float]] = {}

# group_id → (name, expiry_epoch)
_group_name_cache: dict[str, tuple[str, float]] = {}
_GROUP_NAME_TTL = 3600  # 1 hour


def _get_group_name(group_id: str) -> str:
    """Fetch group name from LINE API, cached for 1 hour."""
    import json as _json
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not token or not group_id:
        return group_id

    now = time.time()
    cached = _group_name_cache.get(group_id)
    if cached and cached[1] > now:
        return cached[0]

    try:
        req = urllib.request.Request(
            f"https://api.line.me/v2/bot/group/{group_id}/summary",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = _json.loads(resp.read())
        name = body.get("groupName", group_id)
    except Exception:
        name = group_id

    _group_name_cache[group_id] = (name, now + _GROUP_NAME_TTL)
    return name
_TOKEN_TTL = 300  # seconds

_member_pic_cache: dict[tuple[str, str], tuple[str | None, float]] = {}
_MEMBER_PIC_TTL = 6 * 3600  # 6 hours


def _get_member_picture(group_id: str, user_id: str) -> str | None:
    """LINE 群組成員大頭貼網址，快取 6 小時；抓不到回 None。"""
    import json as _json
    token = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
    if not token or not group_id or not user_id:
        return None
    now = time.time()
    cached_pic = _member_pic_cache.get((group_id, user_id))
    if cached_pic and cached_pic[1] > now:
        return cached_pic[0]
    try:
        req = urllib.request.Request(
            f"https://api.line.me/v2/bot/group/{group_id}/member/{user_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            pic = _json.loads(resp.read()).get("pictureUrl")
    except Exception:
        pic = None
    _member_pic_cache[(group_id, user_id)] = (pic, now + _MEMBER_PIC_TTL)
    return pic



def _verify_liff_token(token: str) -> str | None:
    """Verify a LINE LIFF ID token via LINE's oauth2 verify endpoint.

    Returns user_id (sub) on success, None on failure.
    Falls back to None if LIFF_CHANNEL_ID is not configured.
    """
    channel_id = os.getenv("LIFF_CHANNEL_ID", "")
    if not channel_id:
        return None

    now = time.time()
    cached = _token_cache.get(token)
    if cached and cached[1] > now:
        return cached[0]

    try:
        import json as _json
        data = urllib.parse.urlencode({"id_token": token, "client_id": channel_id}).encode()
        req = urllib.request.Request(
            "https://api.line.me/oauth2/v2.1/verify",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = _json.loads(resp.read())
        user_id = body.get("sub", "")
        if user_id:
            _token_cache[token] = (user_id, now + _TOKEN_TTL)
            return user_id
    except Exception:
        pass
    return None


@liff_bp.before_request
def _require_liff_token():
    """設定 LIFF_CHANNEL_ID 時，每個請求都必須帶有效的 LINE ID token（Authorization: Bearer）。

    驗證成功的 user_id 存在 g.liff_user_id，之後一律用它，不信任 X-LIFF-UserId 標頭
    （否則拿到網址、知道管理員 LINE ID 的人就能冒充管理員）。
    token 缺少或過期（LINE 的 ID token 約 1 小時失效）→ 401，前端會重新整理換新 token。
    未設定 LIFF_CHANNEL_ID（本機開發、測試）則沿用 X-LIFF-UserId。
    """
    g.liff_user_id = None
    if not os.getenv("LIFF_CHANNEL_ID"):
        return None
    auth = request.headers.get("Authorization", "")
    user_id = _verify_liff_token(auth[7:]) if auth.startswith("Bearer ") else None
    if not user_id:
        return jsonify({"error": "unauthorized", "reason": "token_invalid"}), 401
    g.liff_user_id = user_id
    return None


def _get_liff_user_id() -> str:
    """目前請求的 LINE user_id：有驗證過的 token 就用它，否則（未設定驗證）用 X-LIFF-UserId。"""
    if getattr(g, "liff_user_id", None):
        return g.liff_user_id
    return request.headers.get("X-LIFF-UserId", "")


def _get_liff_group_id() -> str:
    return request.headers.get("X-LIFF-GroupId", request.args.get("group_id", ""))


def _admin_user_ids() -> set[str]:
    raw = os.getenv("ADMIN_USER_IDS", "")
    return {uid.strip() for uid in raw.split(",") if uid.strip()}


def _is_admin(user_id: str) -> bool:
    return user_id in _admin_user_ids()


def _is_member(user_id: str, group_id: str) -> bool:
    """True if user has any message in the group. 私訊全部存在共用的 'dm'，不算群組。"""
    if group_id == "dm":
        return False
    from travel.db import get_conn
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM messages WHERE user_id=? AND group_id=? LIMIT 1",
            (user_id, group_id),
        ).fetchone()
    return row is not None


def _forbid(reason: str):
    return jsonify({"error": "forbidden", "reason": reason}), 403


def _resolve_group_id(user_id: str, group_id: str) -> str:
    """For admins: use ?g= override if given, else most active group.
    For regular users: use LIFF group context; if opened outside a group
    (no context), fall back to the user's own most-active group.
    """
    from travel.db import get_conn
    if _is_admin(user_id):
        override = request.args.get("g", "").strip()
        if override:
            return override
        with get_conn() as conn:
            row = conn.execute(
                "SELECT group_id FROM messages GROUP BY group_id ORDER BY COUNT(*) DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else group_id
    # 一般成員：僅在「無群組情境」（group_id 為空，例如 1:1／rich menu 開啟）時
    # 才退回其最活躍群組。若明確帶入某群組，一律採用該值、交由 _require_member 驗證；
    # 非該群成員即回 403，避免以他群 group_id 跨群存取。
    # （前端 auth store 已用 /^C[0-9a-f]{32}$/ 過濾，非群組情境只會送空字串。）
    if user_id and not group_id:
        with get_conn() as conn:
            row = conn.execute(
                """SELECT group_id FROM messages WHERE user_id=? AND group_id != 'dm'
                   GROUP BY group_id ORDER BY COUNT(*) DESC LIMIT 1""",
                (user_id,),
            ).fetchone()
        if row:
            return row[0]
    return group_id


def _require_member(user_id: str, group_id: str):
    """Return 403 tuple if user is not a member of group_id, else None.

    Admins bypass the check. If group_id is empty (opened outside LINE group
    context), fall back to any group the user has messages in.
    """
    if _is_admin(user_id):
        return None
    if not group_id:
        return _forbid("no_group_context")
    if not _is_member(user_id, group_id):
        return _forbid("not_member")
    return None


# ── 一般 endpoints ──────────────────────────────────────────────────────────

@liff_bp.route("/me")
def me():
    user_id = _get_liff_user_id()
    group_id = _get_liff_group_id()
    role = "admin" if _is_admin(user_id) else "member"
    return jsonify({"user_id": user_id, "role": role, "group_id": group_id})


@liff_bp.route("/dashboard")
def dashboard():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    period = request.args.get("period", "all")
    data = cached("dashboard", group_id, f"{period}:{days}",
                  lambda: get_dashboard_data(group_id, days, period))
    data["group_name"] = _get_group_name(group_id)
    return jsonify(data)


@liff_bp.route("/trips")
def trips():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    return jsonify(get_trips_list(group_id))


@liff_bp.route("/trips/<trip_id>")
def trip_detail(trip_id):
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    data = get_trip_detail(trip_id)
    trip = data.get("trip", {})
    if not trip or not trip.get("id"):
        return jsonify({"error": "not_found"}), 404
    # 只能存取「目前瀏覽群組」所屬的 trip；admin 可跨群（?g= 群組切換一致）。
    if not _is_admin(user_id) and trip.get("group_id") != group_id:
        return _forbid("cross_group")
    return jsonify(data)


@liff_bp.route("/badges/<user_id>")
def badges(user_id):
    requester = _get_liff_user_id()
    group_id = _resolve_group_id(requester, _get_liff_group_id())
    if not _is_admin(requester) and requester != user_id:
        return _forbid("not_self_or_admin")
    if not _is_admin(requester) and group_id:
        err = _require_member(requester, group_id)
        if err:
            return err
    return jsonify(get_user_badges(user_id, group_id))


# ── 管理員 endpoints ─────────────────────────────────────────────────────────

@liff_bp.route("/admin/trips", methods=["POST"])
def admin_create_trip():
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    body = request.get_json() or {}
    group_id = body.get("group_id") or _resolve_group_id(user_id, _get_liff_group_id())
    start_date = body.get("start_date", 0)
    end_date = body.get("end_date")
    if end_date is not None:
        try:
            end_date = int(end_date)
        except (ValueError, TypeError):
            end_date = None

    try:
        trip_id = create_trip(
            group_id=group_id,
            title=body.get("title", ""),
            location=body.get("location", ""),
            start_date=start_date,
            end_date=end_date,
            trip_types=body.get("types", body.get("type")),
            custom_emoji=body.get("custom_emoji"),
            created_by=user_id,
        )
    except ValueError as e:
        return jsonify({"error": str(e), "reason": str(e)}), 400
    return jsonify({"trip_id": trip_id, "status": "planning"})


@liff_bp.route("/admin/trips/<trip_id>/update", methods=["POST"])
def admin_update_trip(trip_id):
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    body = request.get_json() or {}
    from travel.trip_crud import update_trip

    start_date_raw = body.get("start_date")
    end_date_raw = body.get("end_date")
    try:
        start_date = int(start_date_raw) if start_date_raw is not None else None
    except (ValueError, TypeError):
        start_date = None
    if end_date_raw is None:
        end_date = None
    else:
        try:
            end_date = int(end_date_raw)
        except (ValueError, TypeError):
            end_date = None

    try:
        result = update_trip(
            trip_id,
            title=body.get("title"),
            location=body.get("location"),
            rarity=body.get("rarity"),
            trip_types=body.get("types", body.get("trip_types")),
            custom_emoji=body.get("custom_emoji"),
            start_date=start_date,
            end_date=end_date,
        )
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e), "reason": str(e)}), 400


@liff_bp.route("/admin/trips/<trip_id>/title", methods=["POST"])
def admin_update_trip_title(trip_id):
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    body = request.get_json() or {}
    new_title = body.get("title", "")
    if not new_title:
        return jsonify({"error": "empty_title"}), 400
    from travel.trip_crud import update_trip_title
    result = update_trip_title(trip_id, new_title)
    return jsonify(result)


@liff_bp.route("/admin/trips/<trip_id>/participants", methods=["POST"])
def admin_add_participants(trip_id):
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    body = request.get_json() or {}
    user_ids = body.get("user_ids", [])
    # replace=true：以勾選名單為準（沒勾的移除）；預設只新增，維持舊行為
    if body.get("replace"):
        return jsonify(set_participants(trip_id, user_ids))
    return jsonify(add_participants(trip_id, user_ids))


@liff_bp.route("/admin/trips/<trip_id>/end", methods=["POST"])
def admin_end_trip(trip_id):
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    result = end_trip(trip_id)
    return jsonify(result)


@liff_bp.route("/admin/trips/<trip_id>/award-badges", methods=["POST"])
def admin_award_badges(trip_id):
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    awarded = award_badges_for_trip(trip_id)
    # 有新發出的徽章就排頒獎卡，下次機器人在群組回覆時附上（背景執行，不拖慢回應）
    if awarded:
        from line_bot.notify import announce_badges
        _threading.Thread(target=announce_badges, args=(trip_id, awarded), daemon=True).start()
    return jsonify({"awarded": awarded})


@liff_bp.route("/admin/analyze-topics", methods=["POST"])
def admin_analyze_topics():
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    import threading
    from travel.llm_analyzer import RECENT_DAYS, fetch_pending_analysis, run_recent_analysis
    from travel.sentiment_windows import run_sentiment_backfill
    since_ms = int((time.time() - RECENT_DAYS * 86400) * 1000)
    pending = len(fetch_pending_analysis(since_ms=since_ms))
    # 數千則要跑好幾分鐘，HTTP 等不了 → 背景執行；同時間只跑一個
    if not _analysis_lock.acquire(blocking=False):
        return jsonify({"started": False, "running": True, "pending": pending})
    group_id = _resolve_group_id(user_id, _get_liff_group_id())

    def run():
        try:
            run_recent_analysis()
            run_sentiment_backfill(group_id or None)   # only_null：只補還沒評的情緒視窗
            from travel.quotes import warm_highlight_quotes
            warm_highlight_quotes(group_id or None)     # 金句候選要有情緒分數，補完就重選
        finally:
            _analysis_lock.release()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({"started": True, "running": True, "pending": pending})


@liff_bp.route("/admin/groups")
def admin_groups():
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    from travel.db import get_conn
    with get_conn() as conn:
        # dm 是私訊，不是群組
        rows = conn.execute(
            """SELECT group_id, COUNT(*) AS msg_count FROM messages
               WHERE group_id != 'dm' GROUP BY group_id ORDER BY msg_count DESC"""
        ).fetchall()
    groups = [{"group_id": r["group_id"], "msg_count": r["msg_count"],
               "name": _display_group_name(r["group_id"])} for r in rows]
    return jsonify(groups)


def _display_group_name(group_id: str) -> str:
    """匯入的舊群組（imported:messenger:內中 Hub）顯示成「📥 內中 Hub（Messenger 匯入）」。"""
    if group_id.startswith("imported:"):
        _, source, *rest = group_id.split(":", 2)
        name = rest[0] if rest else source
        return f"📥 {name}（{source.capitalize()} 匯入）" if rest else f"📥 {name}（匯入）"
    return _get_group_name(group_id)


@liff_bp.route("/admin/members")
def admin_members():
    """回傳群組成員名單（seed 過的 members 表 + 尚未入表的 messages 送信者）。"""
    user_id = _get_liff_user_id()
    if not _is_admin(user_id):
        return _forbid("not_admin")
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    from travel.db import get_conn
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT user_id, display_name, source, resolved
               FROM members WHERE group_id=?""",
            (group_id,),
        ).fetchall()
        members = [dict(r) for r in rows]
        known = {m["user_id"] for m in members}
        # 安全網：把已說話但不在 members 表的送信者補進來（排除純匯入的合成 id）。
        # manual:* 不在 members 表代表已被 reconcile_member 接回真實 id，只剩舊訊息掛著，
        # 再補進來會變成同名重複（例：李孟倢出現兩次）。
        senders = conn.execute(
            """SELECT user_id, user_name, COUNT(*) AS msg_count
               FROM messages WHERE group_id=? AND user_name IS NOT NULL
                 AND user_id NOT LIKE 'imported:%' AND user_id NOT LIKE 'manual:%'
               GROUP BY user_id ORDER BY msg_count DESC""",
            (group_id,),
        ).fetchall()
    for s in senders:
        if s["user_id"] not in known:
            members.append({
                "user_id": s["user_id"],
                "display_name": s["user_name"],
                "source": "auto",
                "resolved": 1,
            })
    members.sort(key=lambda m: m["display_name"] or "")
    return jsonify(members)


@liff_bp.route("/periods")
def periods():
    """回傳目前 group 有資料的年 / 年月清單，供前端時間篩選。"""
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    from travel.db import get_conn
    with get_conn() as conn:
        year_rows = conn.execute(
            """SELECT DISTINCT strftime('%Y', timestamp/1000,'unixepoch','localtime') AS y
               FROM messages WHERE group_id=? ORDER BY y DESC""",
            (group_id,),
        ).fetchall()
        month_rows = conn.execute(
            """SELECT DISTINCT strftime('%Y-%m', timestamp/1000,'unixepoch','localtime') AS m
               FROM messages WHERE group_id=? ORDER BY m DESC""",
            (group_id,),
        ).fetchall()
    return jsonify({
        "years": [r["y"] for r in year_rows if r["y"]],
        "months": [r["m"] for r in month_rows if r["m"]],
    })


# ── Phase 3 分析 endpoints ───────────────────────────────────────────────────

@liff_bp.route("/leaderboard")
def leaderboard():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    return jsonify(get_leaderboard_data(group_id, request.args.get("period", "all")))


@liff_bp.route("/leaderboards")
def leaderboards():
    """資料驅動排行榜（15 種）。與舊 /leaderboard 並存。"""
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    period = request.args.get("period", "all")
    return jsonify(cached("leaderboards", group_id, period,
                          lambda: get_all_boards(group_id, period)))


@liff_bp.route("/interactions")
def interactions():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    data = dict(get_interaction_data(group_id, request.args.get("period", "all")))
    data["network_nodes"] = _with_node_pictures(group_id, data.get("network_nodes") or [])
    return jsonify(data)


def _with_node_pictures(group_id: str, nodes: list[dict]) -> list[dict]:
    """網絡圖節點附上 LINE 大頭貼（並行抓、各自快取 6 小時）；不改動快取裡的原資料。"""
    from concurrent.futures import ThreadPoolExecutor
    if not nodes:
        return nodes
    with ThreadPoolExecutor(max_workers=6) as pool:
        pics = list(pool.map(lambda n: _get_member_picture(group_id, n.get("id", "")), nodes))
    return [{**n, "picture_url": pic} for n, pic in zip(nodes, pics)]


@liff_bp.route("/topics")
def topics():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    return jsonify(get_topics_data(group_id, request.args.get("period", "all")))


@liff_bp.route("/profile/<target_user_id>")
def profile(target_user_id: str):
    requester = _get_liff_user_id()
    group_id = _resolve_group_id(requester, _get_liff_group_id())
    if not _is_admin(requester) and requester != target_user_id:
        return _forbid("not_self_or_admin")
    period = request.args.get("period", "all")
    return jsonify({
        **get_profile_data(target_user_id, group_id, period),
        **get_profile_extras(target_user_id, group_id, period),
    })


@liff_bp.route("/recap")
def recap():
    """年度回顧。scope=me 只能看自己的（一律用驗證過的 user_id），scope=group 看群組的。"""
    from travel.recap import available_years, compute_recap
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    target = None if request.args.get("scope") == "group" else user_id
    years = available_years(group_id, target)
    if not years:
        return jsonify({"years": [], "recap": None})
    year = request.args.get("year", type=int)
    if year not in years:   # 沒指定，或這個對象那年沒有足夠資料
        year = years[0]
    data = cached("recap", group_id, f"{target or 'group'}:{year}",
                  lambda: compute_recap(group_id, year, target), ttl=6 * 3600)
    if data:
        data["group_name"] = _get_group_name(group_id)
    return jsonify({"years": years, "recap": data})


@liff_bp.route("/pulse")
def pulse():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    return jsonify(get_pulse_data(group_id, request.args.get("period", "all")))


@liff_bp.route("/compare")
def compare():
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    a = request.args.get("a", "").strip()
    b = request.args.get("b", "").strip()
    if not a or not b:
        return jsonify({"error": "missing_users", "reason": "需要 a 與 b 兩個 user_id"}), 400
    return jsonify(get_compare_data(group_id, a, b, request.args.get("period", "all")))


@liff_bp.route("/nicknames")
def nicknames():
    """機器人自動取的稱號（只屬於主群），目前分數高的排前面。"""
    from corpus_config import load_aliases
    from line_bot.auto_nickname import MAX_AUTO_ALIASES, alias_score, is_quality
    user_id = _get_liff_user_id()
    group_id = _resolve_group_id(user_id, _get_liff_group_id())
    err = _require_member(user_id, group_id)
    if err:
        return err
    members = []
    if group_id and group_id == os.getenv("MAIN_LINE_GROUP_ID", ""):
        for name, entry in load_aliases().items():
            autos = entry.get("auto_aliases") or []
            if autos:
                members.append({
                    "name": name,
                    "aliases": entry.get("aliases", []),
                    "auto_aliases": [
                        {**a, "quality": is_quality(a)}
                        for a in sorted(reversed(autos), key=alias_score, reverse=True)],
                })
        members.sort(key=lambda m: m["auto_aliases"][0].get("created", ""), reverse=True)
        _attach_member_pictures(group_id, members)
    return jsonify({"max_per_member": MAX_AUTO_ALIASES, "members": members})


def _attach_member_pictures(group_id: str, members: list[dict]) -> None:
    """稱號以 user_name 為 key（與 auto_nickname 相同），查出 user_id 後並行抓大頭貼。"""
    from concurrent.futures import ThreadPoolExecutor
    from travel.db import get_conn
    names = [m["name"] for m in members]
    if not names:
        return
    with get_conn() as conn:
        placeholders = ",".join("?" * len(names))
        rows = conn.execute(
            # SQLite：MAX() 放在 SELECT 時，裸欄位 user_id 取自最新那一筆
            f"""SELECT user_name, user_id, MAX(timestamp) FROM messages
                WHERE group_id = ? AND user_name IN ({placeholders})
                GROUP BY user_name""",
            (group_id, *names),
        ).fetchall()
    ids = {r[0]: r[1] for r in rows}
    with ThreadPoolExecutor(max_workers=6) as pool:
        pics = dict(zip(names, pool.map(
            lambda n: _get_member_picture(group_id, ids.get(n, "")), names)))
    for m in members:
        m["user_id"] = ids.get(m["name"])
        m["picture_url"] = pics.get(m["name"])
