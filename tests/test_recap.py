"""年度回顧。"""
import json
import time
from datetime import datetime

import pytest

from travel.db import get_conn, init_db
from travel.migrations import migrate
from travel.recap import available_years, compute_recap


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "c.db"))
    init_db()
    migrate()


N = 0


def add(uid, when, text="早安", mtype="text", kw=None, meta=None, group="G"):
    global N
    N += 1
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO messages (line_message_id,group_id,user_id,user_name,type,content,keywords,metadata,timestamp)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (f"m{N}", group, uid, f"名{uid}", mtype, text, json.dumps(kw or []), json.dumps(meta or {}),
             int(when.timestamp() * 1000)))


def fill():
    for i in range(40):
        d = datetime(2025, 3, 1 + i % 5, 2, i)
        add("U1", d, kw=["拉麵"])
        add("U2", d.replace(second=20), kw=["開會"])
    for i in range(5):
        add("U1", datetime(2025, 12, 31, 23, i), None, "sticker", meta={"sticker_id": "777"})
    add("U1", datetime(2024, 5, 1, 12))            # 別年
    add("U1", datetime(2025, 5, 1, 12), group="X")  # 別群


def test_personal_recap():
    fill()
    r = compute_recap("G", 2025, "U1")
    assert (r["total"], r["rank"], r["members"], r["peak_hour"]) == (45, 1, 2, 2)
    assert (r["months"][2], r["months"][11]) == (40, 5)
    assert r["share_percent"] == 52.9
    assert r["busiest_day"] == {"date": "2025-03-01", "count": 8}
    assert r["streak"]["days"] == 5
    assert r["keywords"] == [{"word": "拉麵", "count": 40}]
    assert r["sticker"] == {"sticker_id": "777", "count": 5, "total": 5}
    assert r["partner"]["name"] == "名U2"
    assert r["partial_until"] is None and r["trips"] is None


def test_group_recap_and_years():
    fill()
    r = compute_recap("G", 2025)
    assert r["total"] == 85 and [m["count"] for m in r["top_members"]] == [45, 40]
    assert available_years("G") == [2025] and available_years("G", "U1") == [2025]
    assert compute_recap("G", 2024, "U1") is None


def test_award_picks_trait_furthest_above_average():
    for i in range(100):
        add("NIGHT", datetime(2025, 1, 1 + i % 28, 3, i % 60))
        add("DAY1", datetime(2025, 1, 1 + i % 28, 14, i % 60))
        add("DAY2", datetime(2025, 1, 1 + i % 28, 15, i % 60))
    assert compute_recap("G", 2025, "NIGHT")["award"]["title"] == "深夜守門人"
    assert "深夜守門人" in [a["title"] for a in compute_recap("G", 2025)["awards"]]


def test_future_trips_are_excluded():
    from travel.trip_crud import create_trip
    now = int(time.time())
    for i in range(30):
        add("U1", datetime.fromtimestamp(now - 60 - i))
    year = datetime.fromtimestamp(now - 90).year
    create_trip("G", "去過", "x", now - 60, None, "U1")
    create_trip("G", "還沒去", "x", now + 86400, None, "U1")
    trips = compute_recap("G", year)["trips"]
    assert trips is None or [t["title"] for t in trips["items"]] == ["去過"]


def test_api_only_returns_own_recap():
    from flask import Flask
    from line_bot.liff_api import liff_bp
    fill()
    app = Flask(__name__)
    app.register_blueprint(liff_bp)
    c = app.test_client()
    h = {"X-LIFF-UserId": "U2", "X-LIFF-GroupId": "G"}
    assert c.get("/liff/recap?scope=me&user_id=U1", headers=h).get_json()["recap"]["name"] == "名U2"
    assert c.get("/liff/recap?scope=group", headers=h).get_json()["recap"]["scope"] == "group"
    assert c.get("/liff/recap?year=1999", headers=h).get_json()["recap"]["year"] == 2025
    assert c.get("/liff/recap", headers={**h, "X-LIFF-UserId": "Uout"}).status_code == 403
