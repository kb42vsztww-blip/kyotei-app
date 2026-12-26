import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from threading import Condition, Lock
from contextlib import contextmanager
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlsplit

import requests
from bs4 import BeautifulSoup
from flask import Flask, has_request_context, jsonify, render_template_string, request

app = Flask(__name__)

# Simple in-memory cache to avoid hammering target sites (5 minutes TTL)
_FETCH_CACHE: Dict[tuple, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 300
REQUEST_TIMEOUT = 10

# Upstream requests remain single-flight. Individual screens may pass waiting
# batch/deadline lookups, but never interrupt an already-running HTTP request.
class UpstreamQueue:
    def __init__(self):
        self.changed = Condition()
        self.active = False
        self.foreground = 0
        self.background = 0

    @contextmanager
    def turn(self, priority):
        with self.changed:
            attr = "foreground" if priority else "background"
            setattr(self, attr, getattr(self, attr) + 1)
            try:
                self.changed.wait_for(lambda: not self.active and (priority or self.foreground == 0))
                self.active = True
            finally:
                setattr(self, attr, getattr(self, attr) - 1)
        try:
            yield
        finally:
            with self.changed:
                self.active = False
                self.changed.notify_all()


_UPSTREAM_QUEUE = UpstreamQueue()
_CACHE_LOCK = Lock()
_SCHEDULE_LOCK = Lock()


def upstream_turn():
    priority = has_request_context() and request.path in ("/api/race/current", "/api/fetch")
    return _UPSTREAM_QUEUE.turn(priority)


def recent_cache(cache, key, ttl, clock):
    with _CACHE_LOCK:
        entry = cache.get(key)
        return entry if entry and clock() - entry[0] < ttl else None


def put_cache(cache, key, entry, limit=200):
    with _CACHE_LOCK:
        if key not in cache and len(cache) >= limit:
            cache.pop(next(iter(cache)), None)
        cache[key] = entry

# 閲覧キー（VIEW_KEY）と送り込みキー（PUSH_KEY）は環境変数から読む。
# コード内には書かない。VIEW_KEY 未設定なら閲覧は今まで通り鍵なし。
# PUSH_KEY 未設定なら送り込み口は常に閉じる。
VIEW_KEY = os.environ.get("VIEW_KEY", "")
PUSH_KEY = os.environ.get("PUSH_KEY", "")

KEY_REQUIRED_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>競艇予想ラボ Cloud</title></head>
<body style="font-family:sans-serif;text-align:center;padding:3rem 1rem;">
<h1 style="font-size:1.1rem;">合言葉が必要です</h1>
<p style="font-size:0.85rem;color:#475569;">合言葉入りのURLから開いてください。</p>
</body></html>
"""


def view_key_ok() -> bool:
    if not VIEW_KEY:
        return True
    if "key" in request.args:
        return request.args.get("key") == VIEW_KEY
    return request.cookies.get("kyotei_view_key") == VIEW_KEY


@app.before_request
def enforce_view_key():
    if request.path in ("/health", "/api/push"):
        return None
    if view_key_ok():
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "合言葉が必要です"}), 401
    return KEY_REQUIRED_HTML, 401

GRADE_BONUS = {"A1": 1.0, "A2": 0.72, "B1": 0.42, "B2": 0.15}
DEFAULT_WEIGHTS = {"course": 30, "winRate": 25, "motor": 18, "exTime": 15, "st": 12}

# 全国24場リスト（場コード・名前・傾向・開催時間帯メモ）
VENUES = [
    {"code": "01", "name": "桐生", "type": "standard", "badge": "ナイター"},
    {"code": "02", "name": "戸田", "type": "rough", "badge": "荒れやすい"},
    {"code": "03", "name": "江戸川", "type": "rough", "badge": "難水面"},
    {"code": "04", "name": "平和島", "type": "rough", "badge": "荒れやすい"},
    {"code": "05", "name": "多摩川", "type": "standard", "badge": "静水面"},
    {"code": "06", "name": "浜名湖", "type": "standard", "badge": "標準"},
    {"code": "07", "name": "蒲郡", "type": "in_strong", "badge": "ナイター"},
    {"code": "08", "name": "常滑", "type": "in_strong", "badge": "イン寄り"},
    {"code": "09", "name": "津", "type": "standard", "badge": "標準"},
    {"code": "10", "name": "三国", "type": "standard", "badge": "モーニング"},
    {"code": "11", "name": "びわこ", "type": "rough", "badge": "標準・風注意"},
    {"code": "12", "name": "住之江", "type": "in_strong", "badge": "ナイター"},
    {"code": "13", "name": "尼崎", "type": "in_strong", "badge": "イン寄り"},
    {"code": "14", "name": "鳴門", "type": "rough", "badge": "モーニング"},
    {"code": "15", "name": "丸亀", "type": "in_strong", "badge": "ナイター"},
    {"code": "16", "name": "児島", "type": "standard", "badge": "標準"},
    {"code": "17", "name": "宮島", "type": "standard", "badge": "潮位注意"},
    {"code": "18", "name": "徳山", "type": "in_strong", "badge": "モーニング"},
    {"code": "19", "name": "下関", "type": "in_strong", "badge": "ナイター"},
    {"code": "20", "name": "若松", "type": "standard", "badge": "ナイター"},
    {"code": "21", "name": "芦屋", "type": "in_strong", "badge": "モーニング"},
    {"code": "22", "name": "福岡", "type": "rough", "badge": "うねり注意"},
    {"code": "23", "name": "唐津", "type": "standard", "badge": "モーニング"},
    {"code": "24", "name": "大村", "type": "in_strong", "badge": "ナイター"},
]


def get_course_base(course_id: int, env: Dict[str, Any]) -> float:
    base_map = {
        "in_strong": [1.00, 0.56, 0.44, 0.36, 0.24, 0.14],
        "standard": [0.92, 0.58, 0.48, 0.40, 0.28, 0.17],
        "rough": [0.78, 0.56, 0.52, 0.46, 0.34, 0.22],
    }
    arr = base_map.get(env.get("venueType", "standard"), base_map["standard"])
    val = arr[max(0, min(5, course_id - 1))]

    wind_dir = env.get("windDir", "calm")
    wind = float(env.get("windSpeed", 0) or 0)
    wave = float(env.get("waveHeight", 0) or 0)

    if wind_dir == "tail" and wind >= 2:
        if course_id == 1:
            val += 0.04 * (wind / 5)
        elif course_id == 2:
            val += 0.03 * (wind / 5)
        elif course_id >= 4:
            val -= 0.02 * (wind / 5)
    elif wind_dir == "head" and wind >= 2:
        if course_id == 1:
            val -= 0.06 * (wind / 5)
        elif course_id in (3, 4):
            val += 0.05 * (wind / 5)
        elif course_id == 5:
            val += 0.03 * (wind / 5)
    elif wind_dir == "cross" and wind >= 3:
        if course_id == 1:
            val -= 0.03 * (wind / 6)
        elif course_id in (4, 5):
            val += 0.03 * (wind / 6)

    if wave >= 4:
        if course_id == 1:
            val -= 0.03 * (wave / 8)
        elif course_id in (2, 3):
            val += 0.02 * (wave / 8)

    return max(0.05, min(1.15, val))


def score_boats(
    boats: List[Dict[str, Any]], env: Dict[str, Any], weights: Dict[str, Any], *, pre_exhibition: bool = False
) -> Dict[str, Any]:
    w = {k: float(weights.get(k, DEFAULT_WEIGHTS[k]) or 0) for k in DEFAULT_WEIGHTS}
    if pre_exhibition:
        w["exTime"] = 0.0
    total_w = max(1.0, sum(w.values()))

    ex_times = [] if pre_exhibition else [float(b.get("exTime", 6.8) or 6.8) for b in boats]
    min_ex = min(ex_times) if ex_times else 6.75
    max_ex = max(ex_times) if ex_times else 6.85
    ex_range = max(0.05, max_ex - min_ex)

    scored = []
    for b in boats:
        bid = int(b["id"])
        win_rate = float(b["winRate"] if pre_exhibition else (b.get("winRate", 5.0) or 5.0))
        motor = float(b["motor"] if pre_exhibition else (b.get("motor", 35.0) or 35.0))
        ex_time = None if pre_exhibition else float(b.get("exTime", 6.8) or 6.8)
        st = float(b.get("st", 0.17) or 0.17)
        grade = str(b.get("grade", "B1")).upper()
        is_f = bool(b.get("f", False))

        course_score = get_course_base(bid, env)
        win_norm = max(0.0, min(1.0, (win_rate - 3.0) / 5.5))
        grade_norm = GRADE_BONUS.get(grade, 0.42)
        win_combined = win_norm * 0.78 + grade_norm * 0.22
        motor_norm = max(0.0, min(1.0, (motor - 20.0) / 38.0))
        ex_norm = 0.0 if pre_exhibition else max(0.0, min(1.0, (max_ex - ex_time) / ex_range))
        st_eff = st + (0.03 if is_f else 0.0)
        st_norm = max(0.0, min(1.0, (0.26 - st_eff) / 0.16))

        raw_weighted = (
            course_score * w["course"]
            + win_combined * w["winRate"]
            + motor_norm * w["motor"]
            + ex_norm * w["exTime"]
            + st_norm * w["st"]
        ) / total_w

        score = round(max(0.0, min(1.05, raw_weighted)) * 82.0 + 16.0, 1)
        tags = []
        if not pre_exhibition and ex_time == min_ex:
            tags.append("展示1位")
        if motor >= 43.0:
            tags.append("好モーター")
        if grade == "A1":
            tags.append("A1級")
        if is_f:
            tags.append("F持ち注意")
        if not tags:
            tags.append("展開待ち")

        scored.append(
            {
                **b,
                "id": bid,
                "score": score,
                "tags": tags,
                "rawStrength": math.exp(raw_weighted * 3.8),
            }
        )

    sum_strength = sum(x["rawStrength"] for x in scored) or 1.0
    for x in scored:
        x["winProb"] = round((x["rawStrength"] / sum_strength) * 100.0, 1)

    ranked = sorted(scored, key=lambda x: x["score"], reverse=True)
    marks = ["◎", "○", "▲", "△", "☆", ""]
    for idx, x in enumerate(ranked):
        x["rank"] = idx + 1
        x["mark"] = marks[idx] if idx < len(marks) else ""

    top = ranked[0]
    second = ranked[1]
    boat1 = next((x for x in ranked if x["id"] == 1), ranked[0])
    gap12 = max(0.0, top["score"] - second["score"])
    in_trust = round(max(8.0, min(88.0, boat1["winProb"] * 1.15)))
    chaos_score = round(max(10.0, min(95.0, 100.0 - in_trust * 0.72 - gap12 * 1.4)))

    if top["id"] == 1:
        style = "1コース 逃げ"
    elif top["id"] == 2:
        style = "2コース 差し"
    elif top["id"] in (3, 4):
        style = f"{top['id']}コース まくり / まくり差し"
    else:
        style = f"{top['id']}コース まくり差し（穴気配）"

    combos = []
    for i, a in enumerate(ranked):
        for j, b in enumerate(ranked):
            if j == i:
                continue
            for k, c in enumerate(ranked):
                if k == i or k == j:
                    continue
                p1 = a["rawStrength"] / sum_strength
                p2 = b["rawStrength"] / max(1e-6, sum_strength - a["rawStrength"])
                p3 = c["rawStrength"] / max(
                    1e-6, sum_strength - a["rawStrength"] - b["rawStrength"]
                )
                combos.append(
                    {
                        "key": f"{a['id']}-{b['id']}-{c['id']}",
                        "a": a["id"],
                        "b": b["id"],
                        "c": c["id"],
                        "prob": round(p1 * p2 * p3 * 100.0, 2),
                    }
                )
    combos.sort(key=lambda x: x["prob"], reverse=True)

    return {
        "ranked": ranked,
        "inTrust": in_trust,
        "chaosScore": chaos_score,
        "likelyStyle": style,
        "combos": combos[:12],
    }


def parse_boats_from_text(text: str) -> List[Dict[str, Any]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    boats = [
        {
            "id": i,
            "label": f"{i}号艇",
            "grade": "B1",
            "winRate": 5.00,
            "motor": 35.0,
            "st": 0.17,
            "exTime": 6.78,
            "f": False,
        }
        for i in range(1, 7)
    ]

    found = set()
    for ln in lines:
        m_id = re.match(r"^([1-6])(?:\s|号艇|枠|\.|）|\))", ln)
        if not m_id:
            continue
        bid = int(m_id.group(1))
        if bid in found:
            continue
        boat = boats[bid - 1]

        m_grade = re.search(r"\b(A1|A2|B1|B2)\b", ln)
        if m_grade:
            boat["grade"] = m_grade.group(1)

        m_ex = re.search(r"\b(6\.\d{2}|7\.[0-4]\d)\b", ln)
        if m_ex:
            boat["exTime"] = float(m_ex.group(1))

        m_st = re.search(r"\b(0\.\d{2})\b", ln)
        if m_st:
            boat["st"] = float(m_st.group(1))

        m_motor = re.search(r"(\d{2}\.\d)\s*%?", ln)
        if m_motor:
            val = float(m_motor.group(1))
            if 10.0 <= val <= 90.0:
                boat["motor"] = val

        m_win = re.search(r"\b([2-9]\.\d{2})\b", ln)
        if m_win:
            val = float(m_win.group(1))
            if val != boat["exTime"]:
                boat["winRate"] = val

        if re.search(r"\bF[12]\b|F持ち", ln):
            boat["f"] = True

        found.add(bid)

    return boats


@app.route("/")
def index():
    resp = app.make_response(render_template_string(HTML_TEMPLATE, venues=VENUES, cloud_history_enabled=bool(_DATABASE_URL and VIEW_KEY)))
    if VIEW_KEY and request.args.get("key") == VIEW_KEY:
        resp.set_cookie("kyotei_view_key", VIEW_KEY, max_age=30 * 24 * 3600, httponly=True)
    return resp


@app.route("/api/venues")
def api_venues():
    return jsonify(VENUES)


@app.route("/api/predict", methods=["POST"])
def api_predict():
    payload = request.get_json(silent=True) or {}
    boats = payload.get("boats", [])
    env = payload.get("env", {})
    weights = payload.get("weights", DEFAULT_WEIGHTS)
    if len(boats) != 6:
        return jsonify({"error": "6艇分のデータが必要です"}), 400
    return jsonify(score_boats(boats, env, weights))


BIYORI_ORIGIN = "https://kyoteibiyori.com"


def race_identity(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.username or parts.password or parts.port is not None:
        raise ValueError("競艇日和またはBOAT RACE公式のレース直リンクを入力してください。")
    if parts.hostname in ("kyoteibiyori.com", "www.kyoteibiyori.com") and parts.path == "/race_shusso.php":
        keys = ("hiduke", "place_no", "race_no")
    elif parts.hostname in ("boatrace.jp", "www.boatrace.jp") and parts.path in (
        "/owpc/pc/race/racelist", "/owpc/pc/race/beforeinfo", "/owpc/sp/race/racelist", "/owpc/sp/race/beforeinfo"
    ):
        keys = ("hd", "jcd", "rno")
    else:
        raise ValueError("Google経由ではなく、競艇日和またはBOAT RACE公式のレース直リンクを入力してください。")
    query = parse_qs(parts.query, keep_blank_values=True)
    if any(len(query.get(k, [])) != 1 for k in keys):
        raise ValueError("日付・開催場・レース番号が入った直リンクを入力してください。")
    day, venue, race = (query[k][0] for k in keys)
    if not re.fullmatch(r"20[0-9]{6}", day) or not all(re.fullmatch(r"[0-9]{1,2}", v) for v in (venue, race)):
        raise ValueError("レースURLの日付・開催場・レース番号を確認してください。")
    datetime.strptime(day, "%Y%m%d")
    venue, race = int(venue), int(race)
    if not 1 <= venue <= 24 or not 1 <= race <= 12:
        raise ValueError("レースURLの開催場・レース番号を確認してください。")
    return {"hiduke": day, "place_no": venue, "race_no": race}


def race_rows(rows, identity):
    if not isinstance(rows, list) or len(rows) != 6:
        raise ValueError("6艇分を確認できません。")
    ordered = {}
    racers = set()
    for row in rows:
        if not isinstance(row, dict) or any(str(row.get(k)) != str(v) for k, v in identity.items()):
            raise ValueError("取得元の日付・開催場・レースが一致しません。")
        lane, player = str(row.get("course")), str(row.get("player_no"))
        if not re.fullmatch("[1-6]", lane) or not re.fullmatch("[0-9]{4}", player) or lane in ordered or player in racers:
            raise ValueError("艇番・選手を6艇分照合できません。")
        ordered[lane] = row
        racers.add(player)
    return [ordered[str(i)] for i in range(1, 7)]


def verified_number(value, low, high):
    raw = str(value).strip()
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        return None
    n = float(raw)
    return n if low <= n <= high else None


def racer_display_name(value):
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 1 <= len(name) <= 45 and name not in ("-", "－", "―", "—") else None


def import_boats(roster, exhibition, identity):
    roster = race_rows(roster, identity)
    if exhibition is not None:
        try:
            exhibition = race_rows(exhibition, identity)
            if any(str(a["player_no"]) != str(b["player_no"]) for a, b in zip(roster, exhibition)):
                exhibition = None
        except ValueError:
            exhibition = None
    boats = []
    for n, row in enumerate(roster):
        st = str(row.get("ave_start", ""))
        f = str(row.get("flying", ""))
        grade = row.get("kyubetsu")
        boats.append({
            "id": n + 1, "label": f"{n + 1}号艇",
            "racerName": racer_display_name(row.get("player_name")),
            "grade": grade if isinstance(grade, str) and grade in GRADE_BONUS else None,
            "winRate": verified_number(row.get("zenkoku_shoritsu"), 0, 10),
            "motor": verified_number(row.get("motor_niren"), 0, 100),
            "st": int(st) / 100 if re.fullmatch(r"0[0-9]{2}", st) and int(st) > 0 else None,
            "exTime": verified_number(exhibition[n].get("display"), 5, 9) if exhibition else None,
            "f": int(f) > 0 if re.fullmatch(r"[0-9]+", f) else None,
        })
    return boats


_PREVIEW_ROSTER_CACHE = {}

def fetch_biyori_race(identity, roster_only=False):
    key = tuple(identity[k] for k in ("hiduke", "place_no", "race_no"))
    # Requests go only to fixed, public endpoints; pasted URLs are not fetched.
    with requests.Session() as session:
        def send(method, path, **kwargs):
            with upstream_turn():
                response = session.request(method, BIYORI_ORIGIN + path,
                                           timeout=REQUEST_TIMEOUT, allow_redirects=False, **kwargs)
            if response.status_code != 200:
                raise ValueError(f"競艇日和の応答を取得できません（HTTP {response.status_code}）。")
            return response
        cached = recent_cache(_PREVIEW_ROSTER_CACHE, key, 30, time.monotonic)
        if cached:
            roster = cached[1]
        else:
            html = send("GET", "/race_shusso.php", params={**identity, "slider": 0})
            soup = BeautifulSoup(html.content, "html.parser")
            fields = {item.get("name"): item.get("value") for item in soup.select("input[name][value]")}
            if any(fields.get(k) != str(v) for k, v in identity.items()):
                raise ValueError("取得元の日付・開催場・レースが一致しません。")
            token = re.search(r'var CSRF_TOKEN\s*=\s*"([^"]+)"', html.text)
            if not token or not fields.get("race_name") or not fields.get("kaisai_key"):
                raise ValueError("競艇日和の出走表を確認できません。")
            body = {**identity, "race_name": fields["race_name"], "kaisai_key": fields["kaisai_key"],
                    "season": 2021, "term": 1, "taikai_count": int(fields.get("taikai_count") or "0"),
                    "group_no": int(fields.get("group_no") or "0"), "type": 0, "grade": 0}
            result = send("POST", "/request_race_shusso_detail_v4.php",
                          data={"data": json.dumps(body, ensure_ascii=False), "token": token[1]}).json()
            roster = result.get("race_list") if isinstance(result, dict) else None
            race_rows(roster, identity)
            if roster_only:
                put_cache(_PREVIEW_ROSTER_CACHE, key, (time.monotonic(), roster))
        exhibition = None
        if not roster_only:
            try:
                exhibition = send("POST", "/request_chokuzen_info_v2.php",
                                  data={"data": json.dumps(identity)}).json()
            except (ValueError, requests.RequestException):
                exhibition = None
        boats = import_boats(roster, exhibition, identity)
        return [{**boat, "_player": str(row["player_no"])}
                for boat, row in zip(boats, race_rows(roster, identity))]


BOATRACE_INDEX = "https://www.boatrace.jp/owpc/pc/race/index"
JST = timezone(timedelta(hours=9))
_SCHEDULE_CACHE = {}


def daily_codes(html, day):
    soup = BeautifulSoup(html, "html.parser")
    codes = set()
    for link in soup.select('a[href*="/race/racelist?"]'):
        parsed = urlsplit(link["href"])
        if parsed.path != "/owpc/pc/race/racelist" or parsed.netloc not in ("", "www.boatrace.jp"):
            continue
        q = parse_qs(parsed.query)
        code = q.get("jcd", [""])[0].zfill(2)
        if q.get("hd") == [day] and any(v["code"] == code for v in VENUES):
            codes.add(code)
    if not codes:
        raise ValueError("公式の開催一覧を確認できませんでした。")
    return codes


# Official cancellation confirmed for this date only (2026-12-26 07:39 JST).
# Preserve all previously saved predictions; do not carry the exception to another day.
CONFIRMED_CANCELLED = {"20261226": {"10": "中止順延"}}
# Latest verified official Omura schedule on this date. Use only as a fallback
# if the official source cannot be fetched; later official updates take precedence.
OMURA_CHANGED_DAY = "20261226"
OMURA_CONFIRMED_TIMES = dict(enumerate(
    ("16:21", "16:43", "17:05", "17:27", "17:49", "18:11",
     "18:33", "18:55", "19:22", "19:54", "20:22", "20:50"), 1))

SCHEDULE_TTL_SECONDS = 1800


def today_schedule(day=None):
    with _SCHEDULE_LOCK:
        return _today_schedule_locked(day)


def _today_schedule_locked(day=None):
    day = day or datetime.now(JST).strftime("%Y%m%d")
    now = time.monotonic()
    cached = _SCHEDULE_CACHE.get(day)
    if cached and now - cached["ts"] < SCHEDULE_TTL_SECONDS:
        return cached["data"]
    response = None
    last_error = None
    for _attempt in range(3):
        try:
            with upstream_turn():
                response = requests.get(BOATRACE_INDEX, params={"hd": day}, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            last_error = exc
            response = None
            time.sleep(2)
    if response is None:
        raise last_error
    codes = daily_codes(response.content, day)
    data = {"day": day, "venues": [v for v in VENUES if v["code"] in codes]}
    _SCHEDULE_CACHE[day] = {"ts": now, "data": data}
    for old_day in list(_SCHEDULE_CACHE):
        if old_day != day and now - _SCHEDULE_CACHE[old_day]["ts"] >= SCHEDULE_TTL_SECONDS:
            _SCHEDULE_CACHE.pop(old_day, None)
    return data


OFFICIAL_BASE = "https://www.boatrace.jp/owpc/pc/race/"
ROSTER_FIELDS = ("grade", "winRate", "motor", "st", "f")
AUTO_FIELDS = ROSTER_FIELDS + ("exTime",)
_OFFICIAL_LOCK = Lock()
_official_next = 0.0
# Official deadlines are shared across browser tabs; all requests still obey the
# existing upstream pacing and retry rules.
_DEADLINE_CACHE = {}
_DEADLINE_LOCK = Lock()
_DEADLINE_INFLIGHT = [Lock() for _ in range(24)]
_DEADLINE_TTL_SECONDS = 180


def cached_deadlines(day, code):
    entry = _DEADLINE_CACHE.get((day, code))
    if not entry:
        return None
    # A complete verified schedule belongs to one date and venue. A missing
    # race/time still expires for retry; ordinary race page reads can update it.
    if day == OMURA_CHANGED_DAY and code == "24":
        return entry[1] if time.monotonic() - entry[0] < 60 else None
    return entry[1] if len(entry[1]) == 12 or time.monotonic() - entry[0] < _DEADLINE_TTL_SECONDS else None


def remember_deadlines(html, identity):
    day, code = identity['hiduke'], f"{identity['place_no']:02d}"
    try:
        times = parse_deadlines(html, day, int(code))
    except (ValueError, requests.RequestException):
        return None
    if times:
        if len(_DEADLINE_CACHE) >= 48 and (day, code) not in _DEADLINE_CACHE:
            _DEADLINE_CACHE.pop(next(iter(_DEADLINE_CACHE)), None)
        previous = _DEADLINE_CACHE.get((day, code))
        if previous:
            times = {**previous[1], **times}
        _DEADLINE_CACHE[(day, code)] = (time.monotonic(), times)
    return times


def official_html(page, identity):
    global _official_next
    query = {"hd": identity["hiduke"], "jcd": f"{identity['place_no']:02d}", "rno": identity["race_no"]}
    with upstream_turn(), _OFFICIAL_LOCK:
        delay = _official_next - time.monotonic()
        if delay > 2:
            raise ValueError("公式の取得を一時停止しています。")
        if delay > 0:
            time.sleep(delay)
        _official_next = time.monotonic() + 1
        response = requests.get(OFFICIAL_BASE + page, params=query, timeout=(5, 20), allow_redirects=False)
        if response.status_code in (403, 429, 503):
            _official_next = time.monotonic() + 60
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("公式のレース情報を取得できません。")
    return response.content


def official_get(page, identity):
    html = official_html(page, identity)
    # The race page already has all twelve deadlines. Reuse the verified table
    # instead of fetching the same venue again just to display its schedule.
    if page == "racelist":
        with _DEADLINE_LOCK:
            remember_deadlines(html, identity)
    return parse_official(html, page, identity)


def parse_official(html, page, identity):
    soup = BeautifulSoup(html, "html.parser")
    active = soup.select_one(".tab3_tabs > li.is-active")
    title = {"racelist": "出走表", "beforeinfo": "直前情報"}[page]
    if active is None or active.get_text(strip=True) != title:
        raise ValueError("公式のページ種別が一致しません。")
    links = []
    for anchor in active.parent.select('a[href*="/race/raceresult?"]'):
        parts = urlsplit(anchor["href"])
        if parts.path == "/owpc/pc/race/raceresult" and parts.netloc in ("", "www.boatrace.jp"):
            links.append(parse_qs(parts.query))
    expected = {"hd": [identity["hiduke"]], "jcd": [f"{identity['place_no']:02d}"],
                "rno": [str(identity["race_no"])]}
    if len(links) != 1 or any(links[0].get(k) != v for k, v in expected.items()):
        raise ValueError("公式の開催日・場・レースが一致しません。")
    rows = []
    for lane in range(1, 7):
        markers = soup.select(f"td.is-boatColor{lane}.is-fs14")
        if len(markers) != 1 or int(markers[0].get_text(strip=True)) != lane:
            raise ValueError("公式の艇番を照合できません。")
        cells = markers[0].parent.find_all("td", recursive=False)
        if len(cells) < (7 if page == "racelist" else 5):
            raise ValueError("公式の6艇分を確認できません。")
        ids = set()
        for anchor in cells[2].select('a[href*="toban="]'):
            p = urlsplit(anchor["href"])
            ids.update(parse_qs(p.query).get("toban", []))
        if len(ids) != 1 or not re.fullmatch(r"[0-9]{4}", next(iter(ids))):
            raise ValueError("公式の選手を照合できません。")
        row = {"id": lane, "label": f"{lane}号艇", "_player": next(iter(ids))}
        if page == "beforeinfo":
            row["exTime"] = verified_number(cells[4].get_text(strip=True), 5, 9)
        else:
            name_link = cells[2].select_one('a[href*="toban="]')
            row["racerName"] = racer_display_name(name_link.get_text(strip=True) if name_link else None)
            grades = set(cells[2].stripped_strings) & GRADE_BONUS.keys()
            start = list(cells[3].stripped_strings)
            national = list(cells[4].stripped_strings)
            motor = list(cells[6].stripped_strings)
            flying = re.fullmatch(r"F([0-9]+)", start[0]) if len(start) == 3 else None
            row.update(grade=next(iter(grades)) if len(grades) == 1 else None,
                       winRate=verified_number(national[0], 0, 10) if len(national) == 3 else None,
                       motor=verified_number(motor[1], 0, 100) if len(motor) == 3 else None,
                       st=verified_number(start[2], .01, .99) if len(start) == 3 else None,
                       f=int(flying[1]) > 0 if flying else None,
                       exTime=None)
        rows.append(row)
    if len({b["_player"] for b in rows}) != 6:
        raise ValueError("公式の選手が重複しています。")
    return rows


_PREVIEW_OFFICIAL_CACHE = {}

def official_fill(boats, identity, roster_only=False):
    boats = [dict(boat) for boat in boats] if boats else None
    used = False
    if not boats or any(b[k] is None for b in boats for k in ROSTER_FIELDS):
        try:
            key = tuple(identity[k] for k in ("hiduke", "place_no", "race_no"))
            stored = recent_cache(_PREVIEW_OFFICIAL_CACHE, key, 30, time.monotonic)
            if stored:
                official = [dict(row) for row in stored[1]]
            else:
                official = official_get("racelist", identity)
                if roster_only:
                    put_cache(_PREVIEW_OFFICIAL_CACHE, key, (time.monotonic(), [dict(row) for row in official]))
        except (ValueError, requests.RequestException):
            official = None
        if official and not boats:
            boats, used = official, True
        elif official and all(a["_player"] == b["_player"] for a, b in zip(boats, official)):
            for a, b in zip(boats, official):
                if not a.get("racerName") and b.get("racerName"):
                    a["racerName"] = b["racerName"]
                for k in ROSTER_FIELDS:
                    if a[k] is None and b[k] is not None:
                        a[k], used = b[k], True
    if not boats:
        raise ValueError("BOAT RACE公式・競艇日和から出走表を確認できませんでした。")
    if not roster_only and any(b["exTime"] is None for b in boats) and not any(b[k] is None for b in boats for k in ROSTER_FIELDS):
        try:
            official = official_get("beforeinfo", identity)
        except (ValueError, requests.RequestException):
            official = None
        if official and all(a["_player"] == b["_player"] for a, b in zip(boats, official)):
            for a, b in zip(boats, official):
                if a["exTime"] is None and b["exTime"] is not None:
                    a["exTime"], used = b["exTime"], True
    return boats, used


def biyori_fill(boats, identity, roster_only=False):
    try:
        biyori = fetch_biyori_race(identity, roster_only=True) if roster_only else fetch_biyori_race(identity)
    except (ValueError, requests.RequestException):
        biyori = None
    if not biyori:
        return boats, False
    if not boats:
        return biyori, True
    if not all(a["_player"] == b["_player"] for a, b in zip(boats, biyori)):
        return boats, False
    boats = [dict(boat) for boat in boats]
    used = False
    for a, b in zip(boats, biyori):
        if not a.get("racerName") and b.get("racerName"):
            a["racerName"] = b["racerName"]
        for k in AUTO_FIELDS:
            if a.get(k) is None and b.get(k) is not None:
                a[k], used = b[k], True
    return boats, used


def fill_saved_measured_st(boats, identity):
    """Use only the explicitly saved measured-ST supplement for this exact racer."""
    if not _DATABASE_URL or not boats or not any(b.get("st") is None for b in boats):
        return boats, False
    day, code, race = identity["hiduke"], f'{identity["place_no"]:02d}', identity["race_no"]
    try:
        with connect_import_storage() as connection:
            row = connection.execute(_NATIVE_SELECT, (datetime.strptime(day, "%Y%m%d").date().isoformat(),
                                                   code, race, "pre")).fetchone()
        record = row[0] if row else None
        if (not valid_native_record(record) or
            (record["day"], record["venue"], record["race"], record["phase"]) != (day, code, race, "pre")):
            return boats, False
        supplement = record.get("st_supplement")
        if not isinstance(supplement, dict) or supplement.get("method") != "直近の完了3節までの実測正常ST平均":
            return boats, False
        lane, player = supplement.get("lane"), supplement.get("player")
        value = supplement.get("value")
        if (type(lane) is not int or not 1 <= lane <= 6 or type(player) is not int or
            not 1000 <= player <= 9999 or type(value) not in (float, int) or not math.isfinite(value) or
            not .01 <= value <= .99 or type(supplement.get("sample_count")) is not int or
            supplement["sample_count"] <= 0):
            return boats, False
        roster = safe_pre_roster(record)
        saved = next((b for b in roster or [] if b["id"] == lane), None)
        live = next((b for b in boats if b["id"] == lane), None)
        def normalize_name(name):
            return "".join(name.split()) if isinstance(name, str) else ""
        if (not saved or not live or live.get("st") is not None or str(live.get("_player")) != str(player) or
            saved["st"] != value or not normalize_name(saved.get("racerName")) or
            normalize_name(saved.get("racerName")) != normalize_name(live.get("racerName")) or
            normalize_name(supplement.get("name")) != normalize_name(live.get("racerName"))):
            return boats, False
        return [{**b, "st": value} if b["id"] == lane else dict(b) for b in boats], True
    except Exception:
        # A storage/read problem must not invent a missing value or block other verified fields.
        return boats, False


def get_verified_race(identity, prefer="official", roster_only=False):
    fields = ROSTER_FIELDS if roster_only else AUTO_FIELDS
    key = tuple(identity[k] for k in ("hiduke", "place_no", "race_no")) + (prefer,)
    now = time.time()
    with _CACHE_LOCK:
        cached = _FETCH_CACHE.get(key)
    if cached and now - cached["ts"] < CACHE_TTL_SECONDS:
        return {**cached["data"], "cached": True}
    if prefer == "biyori":
        boats, _biyori_used = biyori_fill(None, identity) if not roster_only else biyori_fill(None, identity, roster_only=True)
        source = "ボートレース日和" if boats else "BOAT RACE公式"
        if not boats or any(b[k] is None for b in boats for k in fields):
            try:
                boats, used = official_fill(boats, identity) if not roster_only else official_fill(boats, identity, roster_only=True)
            except ValueError:
                used = False
            if used and source != "BOAT RACE公式":
                source += "＋BOAT RACE公式"
    else:
        try:
            boats, _official_used = official_fill(None, identity) if not roster_only else official_fill(None, identity, roster_only=True)
        except ValueError:
            boats = None
        source = "BOAT RACE公式" if boats else "ボートレース日和"
        if not boats or any(b[k] is None for b in boats for k in fields):
            boats, used = biyori_fill(boats, identity) if not roster_only else biyori_fill(boats, identity, roster_only=True)
            if used and source != "ボートレース日和":
                source += "＋ボートレース日和"
    if not boats:
        raise ValueError("BOAT RACE公式・競艇日和から出走表を確認できませんでした。")
    boats, supplemented = fill_saved_measured_st(boats, identity)
    if supplemented:
        source += "（保存済み実測ST補完）"
        # The official exhibition fetch normally waits for a complete roster.
        # Once the approved missing ST is filled, retrieve only missing exhibition data.
        if not roster_only and any(b.get("exTime") is None for b in boats) and not any(b.get(k) is None for b in boats for k in ROSTER_FIELDS):
            try:
                boats, _ = official_fill(boats, identity)
            except (ValueError, requests.RequestException):
                pass
    missing = any(b[k] is None for b in boats for k in fields)
    data = {"raceName": f"{identity['hiduke']} {VENUES[identity['place_no'] - 1]['name']} {identity['race_no']}R",
            "boats": [{k: v for k, v in b.items() if k != "_player"} for b in boats],
            "missing": missing, "source": source}
    if not roster_only and not missing:
        put_cache(_FETCH_CACHE, key, {"ts": time.time(), "data": data})
    return {**data, "cached": False}


def fetch_error(exc):
    if isinstance(exc, requests.Timeout):
        return "取得元の応答が時間内に届かず、出走表は未取得です。"
    if isinstance(exc, requests.RequestException):
        return "取得元に接続できず、出走表は未取得です。"
    message = str(exc)
    return message if any("\u3000" <= c <= "\u9fff" for c in message) else "出走表を確認できず、未取得です。"


def allowed_pre_day(day):
    now = datetime.now(JST).date()
    return day in (now.strftime("%Y%m%d"), (now + timedelta(days=1)).strftime("%Y%m%d"))


@app.get("/api/today")
def api_today():
    day = request.args.get("day")
    if day is not None and not allowed_pre_day(day):
        return jsonify({"error": "本日または翌日を指定してください。"}), 400
    try:
        schedule = today_schedule(day) if day else today_schedule()
        cancelled = CONFIRMED_CANCELLED.get(schedule["day"], {})
        return jsonify({**schedule, "venues": [v for v in schedule["venues"] if v["code"] not in cancelled],
                        "cancelled": cancelled})
    except (ValueError, requests.RequestException):
        return jsonify({"error": "公式の開催一覧を取得できませんでした。"}), 502


@app.post("/api/today/predict")
def api_today_predict():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "レースの指定を確認してください。"}), 400
    code, race = payload.get("venue"), payload.get("race")
    if not isinstance(code, str) or not re.fullmatch(r"(?:0[1-9]|1[0-9]|2[0-4])", code) or type(race) is not int or not 1 <= race <= 12:
        return jsonify({"error": "開催場とレース番号を確認してください。"}), 400
    is_pre = payload.get("phase") == "pre"
    day = payload.get("day")
    if is_pre and not allowed_pre_day(day):
        return jsonify({"error": "本日または翌日を指定してください。"}), 409
    try:
        schedule = today_schedule(day) if is_pre else today_schedule()
    except (ValueError, requests.RequestException):
        return jsonify({"error": "公式の開催一覧を取得できませんでした。"}), 502
    if day != schedule["day"]:
        return jsonify({"error": "日付が変わりました。開催一覧の取得からやり直してください。"}), 409
    if code in CONFIRMED_CANCELLED.get(schedule["day"], {}):
        return jsonify({"error": "開催中止", "status": "cancelled"}), 409
    venue = next((v for v in schedule["venues"] if v["code"] == code), None)
    if venue is None:
        return jsonify({"error": "指定日の開催一覧にない場です。"}), 404
    identity = {"hiduke": schedule["day"], "place_no": int(code), "race_no": race}
    if is_pre:
        return batch_pre_prediction(identity, venue)
    try:
        data = get_verified_race(identity, prefer="official")
    except (ValueError, requests.RequestException) as exc:
        return jsonify({"error": fetch_error(exc)}), 502
    if data["missing"]:
        roster_fields = ("grade", "winRate", "motor", "st", "f")
        missing = any(b[k] is None for b in data["boats"] for k in roster_fields)
        return jsonify({"status": "waiting", "reason": "出走表の項目が未取得" if missing else "展示タイムが未取得"})
    env = {"venueType": venue["type"], "windDir": "calm", "windSpeed": 0, "waveHeight": 1}
    prediction = score_boats(data["boats"], env, DEFAULT_WEIGHTS)
    return jsonify({"status": "ready", "combos": prediction["combos"][:6]})



def parse_deadlines(html, day, venue):
    soup = BeautifulSoup(html, "html.parser")
    for table in soup.find_all("table"):
        target = next((td for td in table.find_all("td") if td.get_text(strip=True) == "締切予定時刻"), None)
        if target is None or table.thead is None:
            continue
        race_numbers = []
        for a in table.thead.select("a[href]"):
            try:
                url = urlsplit(a["href"])
                if url.path != "/owpc/pc/race/racelist" or url.netloc not in ("", "www.boatrace.jp"):
                    continue
                ident = race_identity("https://www.boatrace.jp" + url.path + "?" + url.query)
                if ident["hiduke"] != day or ident["place_no"] != venue:
                    raise ValueError("公式の開催日または場が一致しません。")
                race_numbers.append(ident["race_no"])
            except KeyError as exc:
                raise ValueError("公式のレースを照合できません。") from exc
        cells = target.find_next_siblings("td")
        if race_numbers != list(range(1, 13)) or len(cells) != 12:
            continue
        times = {}
        for number, cell in zip(race_numbers, cells):
            raw = cell.get_text(strip=True)
            if re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", raw):
                times[number] = raw.zfill(5)
            elif raw in ("中止", "中止順延", "不成立"):
                times[number] = raw
        return times
    raise ValueError("公式の締切予定を確認できません。")


@app.get("/api/race/deadlines")
def api_deadlines():
    day, code = request.args.get("day", ""), request.args.get("venue", "")
    if not re.fullmatch(r"20[0-9]{6}", day) or not re.fullmatch(r"(?:0[1-9]|1[0-9]|2[0-4])", code):
        return jsonify({"error": "開催日・場を確認してください。"}), 400
    try:
        datetime.strptime(day, "%Y%m%d")
        cancelled = CONFIRMED_CANCELLED.get(day, {}).get(code)
        if cancelled:
            return jsonify({"day": day, "venue": code, "deadlines": {i: cancelled for i in range(1, 13)}})
        with _DEADLINE_LOCK:
            cached = cached_deadlines(day, code)
        if cached is not None:
            return jsonify({"day": day, "venue": code, "deadlines": cached})
        with _DEADLINE_INFLIGHT[int(code) - 1]:
            # Concurrent tabs waiting for this same page reuse the first result.
            with _DEADLINE_LOCK:
                cached = cached_deadlines(day, code)
            if cached is not None:
                return jsonify({"day": day, "venue": code, "deadlines": cached})
            identity = {"hiduke": day, "place_no": int(code), "race_no": 1}
            html = official_html("racelist", identity)
            with _DEADLINE_LOCK:
                times = remember_deadlines(html, identity)
            if times is None:
                raise ValueError("公式の締切予定を確認できません。")
        return jsonify({"day": day, "venue": code, "deadlines": times})
    except (ValueError, requests.RequestException):
        if day == OMURA_CHANGED_DAY and code == "24":
            with _DEADLINE_LOCK:
                previous = _DEADLINE_CACHE.get((day, code))
                fallback = {**OMURA_CONFIRMED_TIMES, **(previous[1] if previous else {})}
                _DEADLINE_CACHE[(day, code)] = (time.monotonic(), fallback)
            return jsonify({"day": day, "venue": code, "deadlines": fallback})
        return jsonify({"error": "公式の締切予定を確認できません。"}), 502


@app.post("/api/race/predict-pre")
def api_predict_pre_race():
    return pre_race_prediction(request.get_json(silent=True))

def pre_race_prediction(payload):
    error = "展示前予想には6艇分の級別・勝率・モーター2連率・平均ST・F情報が必要です。"
    if not isinstance(payload, dict):
        return jsonify({"error": error}), 400
    boats = payload.get("boats")
    if (not isinstance(boats, list) or len(boats) != 6
            or any(not isinstance(b, dict) or type(b.get("id")) is not int for b in boats)
            or {b["id"] for b in boats} != set(range(1, 7))):
        return jsonify({"error": error}), 400
    clean = []
    for b in boats:
        grade = b.get("grade")
        if not isinstance(grade, str) or grade not in GRADE_BONUS or type(b.get("f")) is not bool:
            return jsonify({"error": error}), 400
        row = {"id": b["id"], "grade": grade, "f": b["f"], "exTime": None}
        for key, low, high in (("winRate", 0, 10), ("motor", 0, 100), ("st", .01, .99)):
            raw = b.get(key)
            value = verified_number(raw, low, high)
            if type(raw) not in (int, float) or value is None:
                return jsonify({"error": error}), 400
            row[key] = value
        clean.append(row)
    env = payload.get("env")
    env = env if isinstance(env, dict) else {}
    wind = verified_number(env.get("windSpeed"), 0, 100)
    env = {"venueType": env.get("venueType") if env.get("venueType") in ("standard", "in_strong", "rough") else "standard",
           "windDir": env.get("windDir") if env.get("windDir") in ("calm", "tail", "head", "cross") else "calm",
           "windSpeed": wind or 0, "waveHeight": 1}
    return jsonify(score_boats(clean, env, DEFAULT_WEIGHTS, pre_exhibition=True))


def race_response_with_deadlines(data, identity):
    day, code = identity["hiduke"], f'{identity["place_no"]:02d}'
    with _DEADLINE_LOCK:
        entry = _DEADLINE_CACHE.get((day, code))
        times = dict(entry[1]) if entry else None
    if times:
        return {**data, "schedule": {"day": day, "venue": code, "deadlines": times}}
    return data


@app.post("/api/race/current")
def api_current_race():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "開催場・レース番号を確認してください。"}), 400
    code, race = payload.get("venue"), payload.get("race")
    if (not isinstance(code, str) or not re.fullmatch(r"(?:0[1-9]|1[0-9]|2[0-4])", code)
            or type(race) is not int or not 1 <= race <= 12):
        return jsonify({"error": "開催場・レース番号を確認してください。"}), 400
    identity = {"hiduke": datetime.now(JST).strftime("%Y%m%d"), "place_no": int(code), "race_no": race}
    try:
        if payload.get("rosterOnly") is not True:
            return jsonify(race_response_with_deadlines(get_verified_race(identity), identity))
        result = get_verified_race(identity, roster_only=True)
        if not result["missing"] and not all(b.get("exTime") is not None for b in result["boats"]):
            preview = pre_race_prediction({"boats": result["boats"], "env": payload.get("env")})
            if preview.status_code == 200:
                result["previewPrediction"] = preview.get_json()
        return jsonify(race_response_with_deadlines(result, identity))
    except (ValueError, requests.RequestException) as exc:
        return jsonify({"error": fetch_error(exc)}), 502


@app.route("/api/fetch", methods=["POST"])
def api_fetch():
    payload = request.get_json(silent=True) or {}
    try:
        identity = race_identity(str(payload.get("url", "")).strip())
        if (str(payload.get("venue", "")).lstrip("0") != str(identity["place_no"])
                or str(payload.get("race", "")) != str(identity["race_no"])):
            raise ValueError("画面の開催場・レース番号とリンクが一致しません。")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    try:
        return jsonify(race_response_with_deadlines(get_verified_race(identity), identity))
    except (ValueError, requests.RequestException) as exc:
        return jsonify({"error": fetch_error(exc)}), 502


@app.route("/api/parse", methods=["POST"])
def api_parse():
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text", "")).strip()
    if not text:
        return jsonify({"error": "テキストが空です"}), 400
    return jsonify({"boats": parse_boats_from_text(text)})


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


# 送り込まれた予想（Ω展示後・MIYUKI）の保存。app.py と同じフォルダの
# DATABASE_URL が設定されている本番は PostgreSQL で管理する。
# 未設定の場合に限り、従来どおり imported_data.json を使う。
# 同じ日付・種別はレース単位で更新し、未送信・空の予想は消さない。
IMPORTED_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "imported_data.json")
_IMPORT_LOCK = Lock()
_TICKET_RE = re.compile(r"^([1-6])-([1-6])-([1-6])$")


def clean_tickets(values) -> List[str]:
    cleaned: List[str] = []
    if not isinstance(values, list):
        return cleaned
    for value in values:
        if not isinstance(value, str):
            continue
        m = _TICKET_RE.fullmatch(value.strip())
        if not m:
            continue
        a, b, c = m.groups()
        if len({a, b, c}) != 3:
            continue
        key = f"{a}-{b}-{c}"
        if key not in cleaned:
            cleaned.append(key)
    return cleaned


def clean_import_races(kind: str, races) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    if not isinstance(races, list):
        return cleaned
    for race in races:
        if not isinstance(race, dict):
            continue
        jcd = race.get("jcd")
        race_no = race.get("raceNo")
        if not isinstance(jcd, str) or not re.fullmatch(r"(?:0[1-9]|1[0-9]|2[0-4])", jcd):
            continue
        if type(race_no) is not int or not 1 <= race_no <= 12:
            continue
        if kind == "omega":
            entry: Dict[str, Any] = {
                "jcd": jcd,
                "raceNo": race_no,
                "main": clean_tickets(race.get("main")),
                "osae": clean_tickets(race.get("osae")),
            }
            deadline = race.get("deadline")
            if isinstance(deadline, str) and re.fullmatch(r"(?:[01]?[0-9]|2[0-3]):[0-5][0-9]", deadline):
                entry["deadline"] = deadline
        else:
            entry = {"jcd": jcd, "raceNo": race_no, "tickets": clean_tickets(race.get("tickets"))}
        cleaned.append(entry)
    return cleaned


def load_imported() -> Dict[str, Any]:
    try:
        with open(IMPORTED_DATA_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_imported(data: Dict[str, Any]) -> None:
    tmp_path = IMPORTED_DATA_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp_path, IMPORTED_DATA_PATH)


# An explicitly selected durable backend must never fall back to the local disk.
_DATABASE_URL = os.environ.get("DATABASE_URL", "")
_IMPORTS_DDL = """CREATE TABLE IF NOT EXISTS kyotei_imported_predictions (
    race_date date NOT NULL,
    kind text NOT NULL CHECK (kind IN ('omega', 'miyuki')),
    races jsonb NOT NULL CHECK (jsonb_typeof(races) = 'array'),
    PRIMARY KEY (race_date, kind)
)"""
_IMPORTS_SELECT = """SELECT kind, races FROM kyotei_imported_predictions
    WHERE race_date = CAST(%s AS date)"""
_IMPORTS_INSERT = """INSERT INTO kyotei_imported_predictions (race_date, kind, races)
    VALUES (CAST(%s AS date), %s, CAST(%s AS jsonb))"""
_IMPORTS_UPSERT = _IMPORTS_INSERT + """ ON CONFLICT (race_date, kind)
    DO UPDATE SET races = EXCLUDED.races"""
_IMPORTS_ARCHIVE_DDL = """CREATE TABLE IF NOT EXISTS kyotei_imported_revisions (
    race_date date NOT NULL, kind text NOT NULL, archived_at timestamptz NOT NULL DEFAULT now(),
    races jsonb NOT NULL CHECK (jsonb_typeof(races) = 'array')
)"""
_IMPORTS_ARCHIVE = """INSERT INTO kyotei_imported_revisions (race_date, kind, races)
    VALUES (CAST(%s AS date), %s, CAST(%s AS jsonb))"""


def merge_imported_races(kind, old, incoming):
    # Only nonempty predictions replace a race. Other races and the opposite
    # prediction source are left unchanged, including on empty submissions.
    key = lambda r: (r["jcd"],r["raceNo"])
    old = [r for r in old if isinstance(r,dict) and "jcd" in r and "raceNo" in r] if isinstance(old,list) else []
    merged = {key(r):r for r in old}
    for race in incoming:
        has_picks = bool(race.get("tickets")) if kind=="miyuki" else bool(race.get("main") or race.get("osae"))
        if not has_picks:
            continue
        merged[key(race)] = race
    return list(merged.values())


class ImportStorageUnavailable(RuntimeError):
    pass


@contextmanager
def connect_import_storage():
    parsed = urlsplit(_DATABASE_URL)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname or
            query.get("sslmode") not in (["require"], ["verify-ca"], ["verify-full"])):
        raise ImportStorageUnavailable("A PostgreSQL TLS connection URL is required.")
    import psycopg

    with psycopg.connect(_DATABASE_URL, connect_timeout=5) as connection:
        connection.execute(
            "SELECT set_config('statement_timeout', '5000', true), "
            "set_config('lock_timeout', '3500', true)"
        )
        yield connection


def read_imported_day(day: str) -> Dict[str, Any]:
    # Preserve the original API response for missing/invalid day entries.
    if not _DATABASE_URL:
        value = load_imported().get(day)
        return value if isinstance(value, dict) else {}
    try:
        with connect_import_storage() as connection:
            return dict(connection.execute(_IMPORTS_SELECT, (day,)).fetchall())
    except Exception:
        # The driver error may contain connection details. Do not expose it.
        raise ImportStorageUnavailable from None


def store_imported_day_kind(day: str, kind: str, races: list) -> None:
    if _DATABASE_URL:
        try:
            with connect_import_storage() as connection:
                connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(f"import:{day}:{kind}",))
                day_entry = dict(connection.execute(_IMPORTS_SELECT,(day,)).fetchall())
                previous = day_entry.get(kind,[])
                merged = merge_imported_races(kind,previous,races)
                if merged != previous:
                    if previous:
                        connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",("imported_revision_ddl",))
                        connection.execute(_IMPORTS_ARCHIVE_DDL)
                        connection.execute(_IMPORTS_ARCHIVE,(day,kind,json.dumps(previous,ensure_ascii=False)))
                    connection.execute(_IMPORTS_UPSERT,(day,kind,json.dumps(merged,ensure_ascii=False)))
            return  # success only after the connection context committed
        except Exception:
            raise ImportStorageUnavailable from None
    with _IMPORT_LOCK:
        data = load_imported()
        day_entry = data.get(day)
        if not isinstance(day_entry, dict):
            day_entry = {}
        day_entry[kind] = merge_imported_races(kind,day_entry.get(kind,[]),races)
        data[day] = day_entry
        save_imported(data)


@app.post("/api/push")
def api_push():
    if not PUSH_KEY or request.headers.get("X-Push-Key") != PUSH_KEY:
        return jsonify({"error": "送り込みキーが違います"}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "データ形式を確認してください"}), 400
    day = payload.get("date")
    kind = payload.get("kind")
    if not isinstance(day, str) or not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", day) or kind not in ("omega", "miyuki"):
        return jsonify({"error": "日付と種別を確認してください"}), 400
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return jsonify({"error": "日付を確認してください"}), 400
    races = clean_import_races(kind, payload.get("races"))
    try:
        store_imported_day_kind(day, kind, races)
    except ImportStorageUnavailable:
        return jsonify({"error": "取り込み保存先に接続できませんでした。再試行してください。"}), 503
    return jsonify({"status": "ok", "date": day, "kind": kind, "races": len(races)})


@app.get("/api/imported")
def api_imported():
    day = request.args.get("date", "")
    if not re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", day):
        return jsonify({"error": "日付を確認してください"}), 400
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        # Older clients received an empty day for this syntactically shaped date.
        day_entry = {}
    else:
        try:
            day_entry = read_imported_day(day)
        except ImportStorageUnavailable:
            return jsonify({"error": "取り込み保存先を読み込めませんでした。再試行してください。"}), 503
    omega = day_entry.get("omega")
    miyuki = day_entry.get("miyuki")
    return jsonify({
        "date": day,
        "omega": {"races": omega if isinstance(omega, list) else []},
        "miyuki": {"races": miyuki if isinstance(miyuki, list) else []},
    })


_NATIVE_DDL = """CREATE TABLE IF NOT EXISTS kyotei_cloud_first (
    race_date date NOT NULL,
    venue text NOT NULL,
    race_no smallint NOT NULL CHECK (race_no BETWEEN 1 AND 12),
    phase text NOT NULL CHECK (phase IN ('pre','post')),
    saved_at timestamptz NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (race_date, venue, race_no, phase, saved_at)
)"""
_NATIVE_INSERT = """INSERT INTO kyotei_cloud_first (race_date, venue, race_no, phase, saved_at, record)
VALUES (CAST(%s AS date), %s, %s, %s, CAST(%s AS timestamptz), CAST(%s AS jsonb))
ON CONFLICT (race_date, venue, race_no, phase, saved_at) DO NOTHING"""
_NATIVE_SELECT = """SELECT record FROM kyotei_cloud_first
WHERE race_date=CAST(%s AS date) AND venue=%s AND race_no=%s AND phase=%s
ORDER BY saved_at ASC LIMIT 1"""
# Same browser records are idempotent. A historical copy is never replaced.
def valid_native_record(record):
    if not isinstance(record, dict):
        return False
    day, venue, race, phase = (record.get(k) for k in ('day','venue','race','phase'))
    if (not isinstance(day, str) or not re.fullmatch(r'20\d{6}', day)
            or not isinstance(venue, str) or not re.fullmatch(r'(?:0[1-9]|1[0-9]|2[0-4])', venue)
            or type(race) is not int or not 1 <= race <= 12 or phase not in ('pre','post')):
        return False
    if record.get('key') != f'{day}:{venue}:{race}:{phase}':
        return False
    try:
        datetime.strptime(day, '%Y%m%d')
        timestamp = datetime.fromisoformat(record['savedAt'].replace('Z','+00:00'))
        if timestamp.utcoffset() is None:
            return False
    except (ValueError, TypeError, KeyError, AttributeError):
        return False
    combos = record.get('combos')
    if not isinstance(combos, list) or not 1 <= len(combos) <= 12:
        return False
    keys = []
    for c in combos:
        if not isinstance(c, dict):
            return False
        key, prob = c.get('key'), c.get('prob')
        if (not isinstance(key, str) or not re.fullmatch(r'[1-6]-[1-6]-[1-6]', key)
                or len(set(key.split('-'))) != 3 or type(prob) not in (int, float)
                or not math.isfinite(prob) or not 0 <= prob <= 100):
            return False
        keys.append(key)
    if len(set(keys)) != len(keys):
        return False
    try:
        return len(json.dumps(record, ensure_ascii=False, allow_nan=False)) <= 20000
    except (TypeError, ValueError):
        return False

def save_native(connection, records):
    if not isinstance(records,list) or not records or len(records)>100 or not all(map(valid_native_record,records)):
        raise ValueError('invalid archive')
    for row in records:
        date = datetime.strptime(row['day'], '%Y%m%d').date().isoformat()
        connection.execute(_NATIVE_INSERT,(date,row['venue'],row['race'],row['phase'],row['savedAt'],
                                   json.dumps(row,ensure_ascii=False,allow_nan=False)))
    return len(records)


_NATIVE_LIST = """SELECT record FROM (
  SELECT DISTINCT ON (race_date,venue,race_no,phase) race_date,venue,race_no,phase,saved_at,record
  FROM kyotei_cloud_first ORDER BY race_date,venue,race_no,phase,saved_at
) firsts ORDER BY saved_at DESC LIMIT %s"""

_NATIVE_DAY_LIST = """SELECT DISTINCT ON (venue,race_no,phase) record
FROM kyotei_cloud_first WHERE race_date=%s AND phase=%s
ORDER BY venue,race_no,phase,saved_at ASC"""


def safe_native_display(row):
    if not valid_native_record(row):
        return None
    venue = next((v for v in VENUES if v["code"] == row["venue"]), None)
    out = {k: row[k] for k in ("day","venue","race","phase","key","savedAt","combos")}
    out["venueName"] = venue["name"]
    out["combos"] = [{"key": c["key"], "prob": c["prob"]} for c in row["combos"]]
    ranked = row.get("ranked")
    if isinstance(ranked,list) and len(ranked)==6 and all(isinstance(b,dict) for b in ranked):
        clean = []
        for b in ranked:
            if type(b.get("id")) is not int or not 1<=b["id"]<=6 or not isinstance(b.get("grade"),str) or b["grade"] not in GRADE_BONUS:
                break
            if b.get("mark") not in ("◎","○","▲","△","☆","") or not isinstance(b.get("tags"),list) or any(t not in ("展示1位","好モーター","A1級","F持ち注意","展開待ち") for t in b["tags"]):
                break
            fields=("winRate","motor","st","score","winProb")
            if any(type(b.get(k)) not in (float,int) or not math.isfinite(b[k]) for k in fields):
                break
            if b.get("exTime") is not None and (type(b["exTime"]) not in (float,int) or not math.isfinite(b["exTime"])):
                break
            result={k:b[k] for k in ("id","grade","mark","tags",*fields)}
            result["exTime"]=b.get("exTime")
            clean.append(result)
        if len(clean)==6 and {b["id"] for b in clean}==set(range(1,7)):
            out["ranked"]=clean
            style=row.get("likelyStyle")
            out["likelyStyle"]=style if isinstance(style,str) and re.fullmatch(r"[1-6]コース [ぁ-んァ-ヶ一-龯 /（）]+",style) else ""
    if row.get("phase") == "pre":
        roster = safe_pre_roster(row)
        if roster:
            out["roster"] = roster
    return out

def safe_pre_roster(row):
    roster = row.get("roster")
    if not isinstance(roster, list) or len(roster) != 6 or not all(isinstance(b, dict) for b in roster):
        return None
    if {b.get("id") for b in roster if type(b.get("id")) is int} != set(range(1,7)):
        return None
    clean = []
    for b in roster:
        if not isinstance(b.get("grade"),str) or b["grade"] not in GRADE_BONUS or type(b.get("f")) is not bool:
            return None
        out = {"id": b["id"], "label": str(b["id"]) + "号艇", "grade": b["grade"],
               "f": b["f"], "exTime": None}
        for k, lo, hi in (("winRate",0,10),("motor",0,100),("st",.01,.99)):
            val = b.get(k)
            if type(val) not in (float,int) or not math.isfinite(val) or not lo <= val <= hi:
                return None
            out[k] = val
        name = b.get("racerName")
        out["racerName"] = name[:80] if isinstance(name,str) else ""
        clean.append(out)
    return sorted(clean,key=lambda b:b["id"])


def read_first_pre(connection, day, code, race):
    iso = datetime.strptime(day,"%Y%m%d").date().isoformat()
    raw = connection.execute(_NATIVE_SELECT,(iso,code,race,"pre")).fetchone()
    if not raw:
        return None
    record = safe_native_display(raw[0])
    if record and len(record["combos"]) == 12:
        return record
    return None


def batch_pre_prediction(identity, venue):
    day, code, race = identity["hiduke"], venue["code"], identity["race_no"]
    if _DATABASE_URL:
        try:
            with connect_import_storage() as connection:
                existing = read_first_pre(connection,day,code,race)
            if existing:
                return jsonify({"status":"ready","combos":existing["combos"],"saved":True,"record":existing})
        except Exception:
            return jsonify({"error":"保存済み予想の確認に失敗しました。再試行してください。"}),503
    try:
        data = get_verified_race(identity,prefer="biyori",roster_only=True)
    except (ValueError,requests.RequestException) as exc:
        return jsonify({"error":fetch_error(exc)}),502
    roster = safe_pre_roster({"roster":data["boats"]})
    if roster is None:
        return jsonify({"status":"waiting","reason":"出走表の項目が未取得"})
    env = {"venueType":venue["type"],"windDir":"calm","windSpeed":0,"waveHeight":1}
    prediction = score_boats(roster,env,DEFAULT_WEIGHTS,pre_exhibition=True)
    record = {"day":day,"venue":code,"race":race,"venueName":venue["name"],"phase":"pre",
              "key":f"{day}:{code}:{race}:pre","savedAt":datetime.now(timezone.utc).isoformat(),
              "combos":[{"key":c["key"],"prob":c["prob"]} for c in prediction["combos"][:12]],
              "ranked":prediction["ranked"],"likelyStyle":prediction["likelyStyle"],"roster":roster}
    if not _DATABASE_URL:
        return jsonify({"status":"ready","combos":record["combos"],"saved":False,"record":record})
    try:
        with connect_import_storage() as connection:
            # Atomic serialization for the nightly batch; never overwrite an earlier record.
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(record["key"],))
            existing = read_first_pre(connection,day,code,race)
            if existing:
                record = existing
            else:
                save_native(connection,[record])
        display = safe_native_display(record)
        return jsonify({"status":"ready","combos":display["combos"],"saved":True,"record":display})
    except Exception:
        return jsonify({"error":"展示前予想の保存に失敗しました。再試行してください。"}),503


@app.get("/api/history/cloud")
def api_cloud_history_get():
    if not _DATABASE_URL or not VIEW_KEY:
        return jsonify({"status":"disabled","records":[]})
    try:
        key=request.args.get("raceKey","")
        with connect_import_storage() as connection:
            if key:
                match=re.fullmatch(r"(20[0-9]{6}):((?:0[1-9]|1[0-9]|2[0-4])):([1-9]|1[0-2]):(pre|post)",key)
                if not match:
                    return jsonify({"error":"レース情報を確認してください"}),400
                day,venue,race,phase=match.groups()
                iso=datetime.strptime(day,"%Y%m%d").date().isoformat()
                data=connection.execute(_NATIVE_SELECT,(iso,venue,int(race),phase)).fetchall()
            elif "day" in request.args:
                day, phase = request.args.get("day"), request.args.get("phase")
                if not re.fullmatch(r"20[0-9]{6}", day or "") or phase not in ("pre", "post"):
                    return jsonify({"error":"日付と予想区分を確認してください"}),400
                iso=datetime.strptime(day,"%Y%m%d").date().isoformat()
                data=connection.execute(_NATIVE_DAY_LIST,(iso,phase)).fetchall()
            else:
                limit=max(1,min(10000,int(request.args.get("limit","31"))))
                data=connection.execute(_NATIVE_LIST,(limit,)).fetchall()
        records=[record for row in data if (record:=safe_native_display(row[0])) is not None]
        return jsonify({"status":"ok","records":records})
    except ValueError:
        return jsonify({"error":"レース情報を確認してください"}),400
    except Exception:
        return jsonify({"error":"クラウド保存先を読み込めませんでした"}),503

@app.post("/api/history/cloud")
def api_cloud_history_post():
    if not _DATABASE_URL or not VIEW_KEY:
        return jsonify({"error":"クラウド保存は未設定です"}),503
    data=request.get_json(silent=True)
    if not isinstance(data,dict):
        return jsonify({"error":"保存内容を確認してください"}),400
    try:
        with connect_import_storage() as connection:
            added=save_native(connection,data.get("records"))
        return jsonify({"status":"ok","records":added})
    except ValueError:
        return jsonify({"error":"保存内容を確認してください"}),400
    except Exception:
        return jsonify({"error":"クラウド保存先に接続できませんでした"}),503


# Official daily payouts are fetched once for all venues, not once per race.
_DAILY_RESULT_CACHE = {}
_DAILY_RESULT_LOCK = Lock()
_DAILY_RESULT_TTL = 90


def parse_daily_results(html, day, payouts=None):
    soup = BeautifulSoup(html, "html.parser")
    if not any("本日の払戻金一覧" in h.get_text(strip=True) for h in soup.find_all(["h2","h3"])):
        raise ValueError("公式払戻金一覧を確認できません。")
    results = {}
    verified_links = 0
    for row in soup.select("table tr"):
        cells = row.find_all("td", recursive=False)
        for index, cell in enumerate(cells):
            amount = cell.get_text(" ", strip=True)
            if not re.fullmatch(r"[¥￥]\s*(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", amount):
                continue
            yen = int(re.sub(r"[^0-9]", "", amount))
            if yen <= 0:
                continue
            for link in cell.select("a[href]"):
                parts = urlsplit(link["href"])
                if parts.path != "/owpc/pc/race/raceresult" or parts.netloc not in ("","www.boatrace.jp","boatrace.jp"):
                    continue
                q = parse_qs(parts.query)
                code, race = q.get("jcd",[""])[0], q.get("rno",[""])[0]
                if q.get("hd",[""])[0] != day or not re.fullmatch(r"(?:0[1-9]|1[0-9]|2[0-4])",code) or not re.fullmatch(r"(?:[1-9]|1[0-2])",race):
                    continue
                verified_links += 1
                def lanes_from(node):
                    nums = [n.get_text(strip=True) for n in node.select(".numberSet1_number")]
                    if nums:
                        return nums
                    text = node.get_text(" ",strip=True)
                    return re.findall(r"[1-6]",text) if re.fullmatch(r"[1-6](?:\s*[-–－]\s*|\s+)[1-6](?:\s*[-–－]\s*|\s+)[1-6]",text) else []
                lanes = lanes_from(cell) or (lanes_from(cells[index-1]) if index else [])
                if len(lanes)!=3 or len(set(lanes))!=3 or any(x not in "123456" or len(x)!=1 for x in lanes):
                    continue
                ticket = "-".join(lanes)
                key = code + "-" + race
                if ticket not in results.setdefault(key,[]):
                    results[key].append(ticket)
                if payouts is not None:
                    payouts.setdefault(key,{})[ticket] = yen
    if verified_links and not results:
        raise ValueError("公式結果の組番を確認できません。")
    return results


def daily_official_results(day):
    with _DAILY_RESULT_LOCK:
        old = _DAILY_RESULT_CACHE.get(day)
        if old and time.monotonic() - old["ts"] < _DAILY_RESULT_TTL:
            return old["results"], old["stale"], old.get("payouts",{})
        try:
            with upstream_turn():
                response = requests.get(OFFICIAL_BASE+"pay",params={"hd":day},timeout=(5,12))
            response.raise_for_status()
            fresh_payouts={}
            fresh = parse_daily_results(response.content,day,fresh_payouts)
            results = {**(old["results"] if old else {}), **fresh}
            payouts = {**(old.get("payouts",{}) if old else {}), **fresh_payouts}
            stale = False
        except (ValueError,requests.RequestException):
            results = old["results"] if old else {}
            payouts = old.get("payouts",{}) if old else {}
            stale = True
        if len(_DAILY_RESULT_CACHE)>=7 and day not in _DAILY_RESULT_CACHE:
            _DAILY_RESULT_CACHE.pop(next(iter(_DAILY_RESULT_CACHE)),None)
        _DAILY_RESULT_CACHE[day]={"ts":time.monotonic(),"results":results,"payouts":payouts,"stale":stale}
        return results, stale, payouts


# Display-only reference score: fitted on 2026-12-23; checked on 2026-12-24.
# No outcome, live odds, changes to tickets, or changes to stored predictions.
def overlap_expectation(pre, miyuki, omega):
    if not isinstance(pre, dict) or not isinstance(miyuki, dict) or not isinstance(omega, dict):
        return None
    def keys(rows):
        return {k for x in rows if isinstance(k := x.get("key") if isinstance(x, dict) else x, str)
                and re.fullmatch(r"[1-6]-[1-6]-[1-6]", k) and len(set(k.split("-"))) == 3}
    cloud = keys((pre.get("combos") or [])[:10])
    m = keys(miyuki.get("tickets") or [])
    o = keys((omega.get("main") or []) + (omega.get("osae") or []))
    if len(cloud) != 10 or not m or not o:
        return None
    ranked = pre.get("ranked") or []
    if len(ranked) != 6:
        return None
    w = {str(r.get("id")):r.get("winProb") for r in ranked}
    if set(w) != set("123456") or any(type(v) not in (int,float) or not math.isfinite(v) or v <= 0 for v in w.values()):
        return None
    overlap = (cloud & m) | (cloud & o) | (m & o)
    triple = cloud & m & o
    if not overlap:
        return 0
    total = sum(w.values())
    def mass(t):
        a,b,c = t.split("-")
        return w[a]/total * w[b]/(total-w[a]) * w[c]/(total-w[a]-w[b])
    def heads(tickets):
        n = {i:sum(t.startswith(i+"-") for t in tickets) for i in "123456"}
        return {i for i,v in n.items() if v == max(n.values())}
    features = (sum(mass(t) for t in sorted(overlap)),len(overlap),
                sum(mass(t) for t in sorted(triple)),int(bool(heads(cloud)&heads(m)&heads(o))))
    means = (.2014409118957879,8.131944444444445,.07414366834357616,.7361111111111112)
    std = (.06969554122557636,1.463664198442549,.052468958815975957,.4407397681284008)
    weights = (.3732377644316842,.0763301093613798,.09778641821276686,.01881460280385192)
    z = .03003086367192036 + sum(a*(x-mu)/sd for a,x,mu,sd in zip(weights,features,means,std))
    return math.floor(100/(1+math.exp(-max(-30,min(30,z)))))

@app.get("/api/race/daily-hits")
def api_daily_hits():
    day = request.args.get("day","")
    if day != datetime.now(JST).strftime("%Y%m%d"):
        return jsonify({"error":"本日の日付を確認してください。"}),400
    results, stale, payouts = daily_official_results(day)
    records, imports, storage_ok, overlap_scores = [], {}, True, {}
    try:
        iso=datetime.strptime(day,"%Y%m%d").date().isoformat()
        imports=read_imported_day(iso)
        if _DATABASE_URL:
            with connect_import_storage() as connection:
                for phase in ("pre","post"):
                    rows=connection.execute(_NATIVE_DAY_LIST,(iso,phase)).fetchall()
                    for row in rows:
                        r = safe_native_display(row[0])
                        if r is None:
                            continue
                        records.append({"key":r["key"],"combos":r["combos"]})
                        if phase == "pre":
                            # The reference score is based on the same saved first record, never a live recalculation.
                            k = (r["venue"],r["race"])
                            m = next((x for x in imports.get("miyuki",[]) if (x.get("jcd"),x.get("raceNo")) == k),None)
                            o = next((x for x in imports.get("omega",[]) if (x.get("jcd"),x.get("raceNo")) == k),None)
                            try:
                                score = overlap_expectation(r,m,o)
                                if score is not None:
                                    overlap_scores[k[0]+"-"+str(k[1])] = score
                            except (ValueError,TypeError,KeyError,ZeroDivisionError):
                                pass
    except Exception:
        storage_ok=False
    return jsonify({"day":day,"results":results,"payouts":payouts,"stale":stale,"storageOk":storage_ok,
                    "records":records,"miyuki":imports.get("miyuki",[]),"omega":imports.get("omega",[]),"overlapScores":overlap_scores if storage_ok else {}})


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-title" content="競艇予想ラボ" />
  <title>競艇予想ラボ Cloud</title>
  <script src="https://cdn.tailwindcss.com/3.4.17"></script>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Noto Sans JP", sans-serif;
      background: #e0f7fa;
      color: #0f172a;
      -webkit-tap-highlight-color: transparent;
    }
    .boat-1 { background: #fff; color: #0f172a; border: 2px solid #cbd5e1; }
    .boat-2 { background: #1e293b; color: #fff; border: 2px solid #0f172a; }
    .boat-3 { background: #dc2626; color: #fff; border: 2px solid #b91c1c; }
    .boat-4 { background: #2563eb; color: #fff; border: 2px solid #1d4ed8; }
    .boat-5 { background: #facc15; color: #0f172a; border: 2px solid #eab308; }
    .boat-6 { background: #16a34a; color: #fff; border: 2px solid #15803d; }
    .venue-card {
      background: #ffffff;
      border: 1.5px solid #38bdf8;
      border-radius: 10px;
      overflow: hidden;
      box-shadow: 0 1px 3px rgba(2, 132, 199, 0.12);
      transition: transform 0.1s ease;
    }
    .venue-card:active { transform: scale(0.96); }
    .venue-in { border-color: #0284c7; }
    .venue-rough { border-color: #f59e0b; }
    .vh-in { background: linear-gradient(180deg, #0284c7, #0369a1); color: #fff; }
    .vh-std { background: linear-gradient(180deg, #3b82f6, #2563eb); color: #fff; }
    .vh-rough { background: linear-gradient(180deg, #64748b, #475569); color: #fff; }
    .venue-card.venue-no-meeting {
      background: #1e293b;
      border-color: #475569;
      box-shadow: none;
    }
    .venue-no-meeting > div:first-child { background: #0f172a; color: #f8fafc; }
    .venue-no-meeting > div:nth-child(2) > div { color: #e2e8f0; }
    .venue-no-meeting > div:nth-child(2) > div:nth-child(2) { background: #334155; }
    .venue-no-meeting [data-meet] { color: #fff; }
    .ticket-winner { background:#dcfce7 !important; border-color:#16a34a !important; color:#14532d !important; box-shadow:0 0 0 1px #16a34a; border-radius:6px; }
    .ticket-winner .ticket-payout { font-size:10px; font-weight:800; color:#14532d; white-space:nowrap; }
    .ticket-winner > span { color:#14532d; }
    #combosOutput .ticket-winner { flex-wrap:wrap; gap:1px; }
    #combosOutput .ticket-winner .ticket-payout { flex-basis:100%; }
    .batch-ticket.ticket-winner { padding:2px 3px; display:inline-flex; flex-wrap:wrap; align-items:center; gap:3px; }
    .race-hit-grid { display:grid; grid-template-columns:1fr; gap:1px; font-size:9px; line-height:1.25; margin-top:3px; }
    .race-hit-grid:empty { display:none; }
    .race-hit-grid span { display:block; white-space:nowrap; }
    .race-hit-grid .hit-yes { font-weight:800; color:#b91c1c; background:#fef2f2; border-radius:3px; padding:0 2px; }
    .bg-sky-700 .race-hit-grid .hit-yes { color:#991b1b; }
    .no-scrollbar::-webkit-scrollbar { display: none; }
    .no-scrollbar { -ms-overflow-style: none; scrollbar-width: none; }
  </style>
</head>
<body class="min-h-screen pb-16">
  <!-- Header -->
  <header class="bg-gradient-to-r from-sky-800 via-blue-800 to-cyan-800 text-white px-3.5 py-3 sticky top-0 z-30 shadow-md">
    <div class="max-w-xl mx-auto flex items-center justify-between gap-2">
      <div class="flex items-center gap-2 min-w-0">
        <button id="backBtn" class="hidden px-2.5 py-1 rounded-lg bg-white/15 hover:bg-white/25 text-xs font-bold shrink-0">
          ← 24場
        </button>
        <div class="min-w-0">
          <h1 id="headerTitle" class="text-base font-extrabold truncate">全国24場 レース場一覧</h1>
          <p id="headerSub" class="text-[10px] text-cyan-200 truncate">場をタップして予想画面を開く</p>
        </div>
      </div>
      <span class="text-[10px] font-bold px-2 py-1 rounded-full bg-white/15 shrink-0">Cloud版</span>
    </div>
  </header>

  <!-- VIEW 1: 24 Venues Grid -->
  <main id="venuesView" class="max-w-xl mx-auto px-2.5 pt-3 space-y-3">
    <div class="bg-white/90 border border-sky-200 rounded-xl px-3 py-2 text-[11px] text-slate-600 flex flex-wrap items-center justify-between gap-1.5">
      <span>各場をタップすると、その場の水面傾向を反映して予想できます。</span>
      <div class="flex items-center gap-2 font-bold text-[10px]">
        <span class="inline-flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm bg-sky-700"></span>イン強</span>
        <span class="inline-flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm bg-blue-600"></span>標準</span>
        <span class="inline-flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm bg-slate-600"></span>波乱注意</span>
      </div>
    </div>

    <section class="bg-white rounded-xl border border-sky-200 p-3 space-y-2">
      <button id="allRaceBtn" type="button" class="px-3 py-2 rounded-lg bg-sky-700 text-white text-sm font-bold disabled:opacity-50">本日の全レース予想</button>
      <button id="retryRaceBtn" type="button" class="hidden px-3 py-2 rounded-lg border border-sky-300 text-sky-800 text-xs font-bold">未取得分だけ再確認</button>
      <p class="text-xs text-slate-600">開催場ごとに1〜12R。展示未取得は予想を出さず、取れた順に表示します。締切後の結果は参考用です。</p>
      <div class="flex flex-wrap items-center gap-2">
        <button id="allPreRaceBtn" type="button" class="px-3 py-2 rounded-lg bg-sky-700 text-white text-sm font-bold disabled:opacity-50">本日の展示前を一括予想</button>
        <button id="nextPreRaceBtn" type="button" class="px-3 py-2 rounded-lg bg-sky-700 text-white text-sm font-bold disabled:opacity-50">明日の展示前を一括予想・保存</button>
        <label class="text-xs font-bold text-sky-900">
          一括展示前の点数
          <select id="batchPrePointCount" class="border rounded px-2 py-1">
            <option value="4">4点</option>
            <option value="6">6点</option>
            <option value="8">8点</option>
            <option value="10" selected>10点</option>
            <option value="12">12点</option>
          </select>
        </label>
      </div>
      <p class="text-xs text-slate-600">展示前の一括予想は展示タイムを使いません。翌日分は出走表の公開後に保存し、当日の個別画面に反映します。取得できたレースから保存。未公開分は後から再確認できます。点数は再取得せず切り替えられます。</p>
      <p id="allRaceStatus" class="text-xs font-bold text-sky-900" role="status"></p>
      <div id="allRaceResults" class="space-y-2"></div>
    </section>

    <details id="predictionHistory" class="bg-white rounded-xl border border-sky-200 p-3 text-xs">
      <summary class="cursor-pointer font-bold">保存した予想</summary>
      <p class="my-2 text-slate-600">個別・一括の初回予想です。公式結果・的中表示は含みません。</p><p id="cloudHistoryStatus" class="text-xs text-slate-600"></p>
      <div id="historyList">読み込み中…</div>
      <button type="button" id="historyMore" class="hidden mt-2 px-2 py-1 rounded border border-sky-300">さらに表示</button>
    </details>

    <div id="venueGrid" class="grid grid-cols-4 gap-2">
      <!-- Populated by JS -->
    </div>

    <p class="text-center text-[10px] text-slate-500">🎯 MIYUKI・Ω・Cloudのどれか的中（1Rにつき1件、締切後保存含む）</p>
    <p class="text-center text-[10px] text-slate-500 pt-1">
      ※ 本日の開催日程・締切時刻は公式情報をご確認ください。予想画面のURL入力欄から外部ページ取得も試せます。
    </p>
  </main>

  <!-- VIEW 2: Race Detail & Prediction -->
  <main id="raceView" class="hidden max-w-xl mx-auto px-3 pt-3 space-y-3">
    <!-- 1R-12R Bar -->
    <div class="bg-white rounded-2xl border border-sky-200 p-2.5 shadow-sm">
      <div class="flex gap-1.5 overflow-x-auto no-scrollbar" id="raceBar"></div>
      <p id="raceSchedule" class="mt-2 text-xs font-bold text-slate-600" aria-live="polite"></p>
      <p id="raceHitLegend" class="mt-1 text-[10px] text-slate-600"></p>
      <p id="overlapExpectation" class="mt-1 text-xs font-bold text-slate-700" aria-live="polite">展示前 総合期待度：未確認</p>
    </div>

    <!-- URL Fetch Card -->
    <section class="bg-white rounded-2xl border border-slate-200 p-3.5 shadow-sm space-y-2">
      <h2 class="text-sm font-extrabold">1. レースURLから自動取得</h2>
      <div class="flex gap-2">
        <input id="raceUrlInput" type="url" placeholder="レースページのURLを貼り付け" class="flex-1 rounded-xl border border-slate-300 px-3 py-2 text-xs bg-slate-50 focus:outline-none focus:ring-2 focus:ring-sky-500" />
        <button id="fetchBtn" class="px-3.5 py-2 rounded-xl bg-sky-600 text-white text-xs font-bold whitespace-nowrap active:scale-95 transition">
          自動取得
        </button>
      </div>
      <div id="fetchStatus" class="text-[11px] text-slate-500 hidden"></div>
      <button id="refreshRaceBtn" type="button" class="hidden px-3 py-1.5 rounded-lg border border-sky-300 text-sky-800 text-[11px] font-bold">最新を取り直す</button>
    </section>

    <!-- Text Paste Card -->
    <section class="bg-white rounded-2xl border border-slate-200 p-3.5 shadow-sm space-y-2">
      <h2 class="text-sm font-extrabold">またはテキスト貼付で自動入力</h2>
      <textarea id="pasteText" rows="2" placeholder="出走表のテキストをコピーして貼り付け..." class="w-full rounded-xl border border-slate-300 p-2 text-xs bg-slate-50 focus:outline-none focus:ring-2 focus:ring-sky-500"></textarea>
      <button id="parseBtn" class="w-full py-2 rounded-xl bg-slate-900 text-white text-xs font-bold active:scale-95 transition">
        貼り付けた内容から数値を抽出
      </button>
    </section>

    <!-- Condition & Boat Inputs -->
    <section class="bg-white rounded-2xl border border-slate-200 p-3.5 shadow-sm space-y-2.5">
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-extrabold">2. 出走表＆水面条件</h2>
        <button id="predictBtn" class="px-3.5 py-1.5 rounded-lg bg-emerald-600 text-white text-xs font-bold">
          予想を更新
        </button>
      </div>
      <div class="grid grid-cols-3 gap-2 text-xs">
        <select id="venueType" class="rounded-lg border border-slate-300 p-2 bg-slate-50 font-semibold">
          <option value="in_strong">イン強め</option>
          <option value="standard">標準</option>
          <option value="rough">荒れやすい</option>
        </select>
        <select id="windDir" class="rounded-lg border border-slate-300 p-2 bg-slate-50 font-semibold">
          <option value="calm">無風</option>
          <option value="tail">追い風</option>
          <option value="head">向かい風</option>
          <option value="cross">横風</option>
        </select>
        <input id="windSpeed" type="number" min="0" max="10" value="2" class="rounded-lg border border-slate-300 p-2 bg-slate-50 text-right font-semibold" placeholder="風速m" />
      </div>
      <div class="grid grid-cols-12 gap-1 text-[10px] font-bold text-slate-400 px-1">
        <span class="col-span-2">艇/級</span>
        <span class="col-span-2 text-right">勝率</span>
        <span class="col-span-2 text-right">機力%</span>
        <span class="col-span-2 text-right">ST</span>
        <span class="col-span-3 text-right">展示</span>
        <span class="col-span-1 text-center">F</span>
      </div>
      <div id="boatInputs" class="space-y-1.5"></div>
    </section>

    <!-- Prediction Output -->
    <section class="bg-white rounded-2xl border border-slate-200 p-3.5 shadow-sm space-y-3">
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-extrabold">3. 予想結果</h2>
        <span id="styleBadge" class="text-xs font-bold px-2.5 py-1 rounded-full bg-slate-900 text-white">--</span>
      </div>
      <div class="flex gap-2" role="group" aria-label="予想の切替">
        <button id="phasePre" type="button" aria-pressed="true" class="px-3 py-2 rounded-lg border border-sky-700 text-xs font-bold aria-pressed:bg-sky-700 aria-pressed:text-white">展示前</button>
        <button id="phasePost" type="button" aria-pressed="false" class="px-3 py-2 rounded-lg border border-sky-700 text-xs font-bold aria-pressed:bg-sky-700 aria-pressed:text-white">展示後</button>
      </div>
      <label id="prePointControl" class="text-xs font-bold items-center gap-2">
        展示前の点数
        <select id="prePointCount" class="border rounded px-2 py-1" aria-label="展示前の点数">
          <option value="4">4点</option><option value="6">6点</option><option value="8">8点</option><option value="10" selected>10点</option><option value="12">12点</option>
        </select>
      </label>
      <p id="predictionSaveStatus" class="text-xs text-slate-600" aria-live="polite"></p>
      <div id="rankingOutput" class="space-y-1.5"></div>
      <div class="pt-2 border-t border-slate-100">
        <div class="text-[11px] font-bold text-slate-500 mb-1.5" id="combosCaption">おすすめ3連単（上位6点）</div>
        <div id="combosOutput" class="grid grid-cols-2 gap-2"></div>
        <div id="tripleOutput" class="mt-3 text-xs text-slate-700"></div>
      </div>
    </section>
  </main>

  <script>
    const VENUES = {{ venues | tojson }};
    let selectedVenue = VENUES[0];
    let selectedRace = 1;
    let selectedDate = null;
    let predictionPhase = null;
    let individualResult = null;
    let venueDay = null;
    let venueListRequest = null;
    const scheduledTimes = new Map();
    const scheduleRequests = new Map();

    let boats = [];
    let fetchAttempt = 0, predictAttempt = 0;
    let sourceController = null;
    let switchTimer = null;
    let venueDeadlineTimer = null, venueDeadlineSweep = false;

    function emptyBoats() {
      return Array.from({ length: 6 }, (_, i) => ({
        id: i + 1, label: (i + 1) + '号艇', grade: null,
        winRate: null, motor: null, st: null, exTime: null, f: null
      }));
    }

    function activePredictionPhase() {
      return predictionPhase ?? (boats.length === 6 && boats.every(b => b.exTime != null) ? 'post' : 'pre');
    }

    function drawPredictionPhase(phase) {
      document.getElementById('phasePre').setAttribute('aria-pressed', String(phase === 'pre'));
      document.getElementById('phasePost').setAttribute('aria-pressed', String(phase === 'post'));
      document.getElementById('prePointControl').hidden = phase !== 'pre';
    }

    function clearPrediction(label) {
      tripleAttempt++;
      individualResult = null;
      document.getElementById('styleBadge').textContent = label;
      document.getElementById('combosCaption').textContent = '';
      document.getElementById('rankingOutput').textContent = '';
      document.getElementById('combosOutput').textContent = '';
      document.getElementById('tripleOutput').textContent = '';
    }

    function invalidateRaceRequests() {
      clearTimeout(switchTimer);
      fetchAttempt++;
      predictAttempt++;
      sourceController?.abort();
      sourceController = null;
    }

    function loadSelectedRace(waitForSchedule = false) {
      invalidateRaceRequests();
      selectedDate = null;
      updateHeader();
      boats = emptyBoats();
      predictionPhase = null;
      drawPredictionPhase(activePredictionPhase());
      document.getElementById('raceUrlInput').value = '';
      document.getElementById('pasteText').value = '';
      const status = document.getElementById('fetchStatus');
      status.classList.remove('hidden');
      status.textContent = waitForSchedule ? `${selectedVenue.name}：締切時刻を確認中…` : `${selectedVenue.name} ${selectedRace}R：取得中…`;
      historyStatus.textContent = '';
      clearPrediction('データ取得中');
      renderBoatInputs();
      paintRaceSchedule();
      document.getElementById('refreshRaceBtn').classList.add('hidden');
      if (waitForSchedule) {
        document.getElementById('headerTitle').textContent = selectedVenue.name + '　締切確認中…';
      } else void openSelectedRace();
    }

    async function openSelectedRace() {
      const venue = selectedVenue.code, race = selectedRace, day = jstDate(), attempt = fetchAttempt;
      const current = () => attempt === fetchAttempt && selectedVenue?.code === venue && selectedRace === race &&
        !document.getElementById('raceView').classList.contains('hidden');
      let snap = null, pre = null;
      try { snap = await getSnapshot([day, venue, race].join(':')); } catch {}
      if (!current()) return;
      try {
        const key = [day, venue, race, 'pre'].join(':');
        pre = await getFirstPrediction(key);
        if (!pre && cloudHistoryEnabled) {
          const records = await cloudRead('raceKey='+encodeURIComponent(key));
          pre = records.find(r=>r.key===key) || null;
          if (pre) await addFirstPrediction(pre);
        }
      } catch {}
      if (!current()) return;
      if ((!snap || !Array.isArray(snap.boats) || snap.boats.length !== 6) && pre?.roster?.length===6) {
        snap = {day, venue, race, venueName:selectedVenue.name, raceName:day+' '+selectedVenue.name+' '+race+'R', boats:pre.roster, fromPre:true};
      }
      if (!snap || !Array.isArray(snap.boats) || snap.boats.length !== 6) {
        switchTimer = setTimeout(() => fetchRace(true), 180);
        return;
      }
      selectedDate = snap.day;
      updateHeader();
      boats = snap.boats;
      predictionPhase = null;
      renderBoatInputs();
      const status = document.getElementById('fetchStatus');
      status.classList.remove('hidden');
      status.textContent = `${snap.raceName || (selectedVenue.name + ' ' + race + 'R')}：${snap.fromPre ? '保存済み展示前予想を表示（展示後データを確認中）' : '保存したデータを表示しています。'}`;
      document.getElementById('refreshRaceBtn').classList.remove('hidden');
      await runPredict({ day: snap.day, venue, race, venueName: selectedVenue.name });
      const exhibitionComplete = boats.length === 6 && boats.every(b => b.exTime != null);
      const rosterComplete = boats.length === 6 && boats.every(b => ['grade','winRate','motor','st','f'].every(k => b[k] != null));
      if (current()) {
        if (exhibitionComplete && rosterComplete) void loadRaceSchedule();
        else switchTimer = setTimeout(() => fetchRace(true, !!snap.fromPre), 180);
      }
    }

    function jstDate(format = 'key') {
      const parts = new Intl.DateTimeFormat('en-US', {timeZone:'Asia/Tokyo', year:'numeric', month:'2-digit', day:'2-digit'}).formatToParts(new Date());
      const date = Object.fromEntries(parts.map(part => [part.type, part.value]));
      return format === 'key' ? date.year + date.month + date.day : `${date.year}年${Number(date.month)}月${Number(date.day)}日`;
    }

    function updateVenueBadges() {
      const known = venueDay?.day === jstDate();
      document.getElementById('venueGrid').querySelectorAll('[data-meet]').forEach(el => {
        const cancelled = known && venueDay.cancelled?.[el.dataset.meet];
        const notHeld = known && !venueDay.codes.has(el.dataset.meet);
        el.textContent = cancelled || (!known ? '開催未確認' : notHeld ? '開催なし' : '開催あり');
        const card = el.closest('.venue-card');
        card?.classList.toggle('venue-no-meeting', notHeld || !!cancelled);
        if (card) card.style.display = notHeld && !cancelled ? 'none' : '';
        if (cancelled) {
          const next = card?.querySelector('[data-next]');
          if (next) next.textContent = '';
        }
      });
      if (known) {
        for (const code of venueDay.codes) paintVenueDeadline(code,getScheduledTimes(venueDay.day,code));
        scheduleVenueDeadlineSweep();
      }
    }

    let venueDayRetries = 0;
    function loadVenueDay() {
      if (venueDay?.day === jstDate()) return Promise.resolve();
      if (venueListRequest) return venueListRequest;
      venueListRequest = (async () => {
        try {
          const res = await fetch('/api/today', {cache:'no-store'});
          if (!res.ok) return;
          const data = await res.json();
          if (Array.isArray(data.venues)) {
            venueDay = {day:data.day, codes:new Set(data.venues.map(v=>v.code)), cancelled:data.cancelled || {}};
            for (const [code,status] of Object.entries(venueDay.cancelled)) {
              rememberSchedule({day:data.day,venue:code,deadlines:Object.fromEntries(Array.from({length:12},(_,i)=>[i+1,status]))},data.day,code);
            }
            venueDayRetries = 0;
            updateVenueBadges();
          }
        } catch {} finally {
          venueListRequest = null;
          if (venueDay?.day !== jstDate() && venueDayRetries < 3) {
            venueDayRetries++;
            setTimeout(() => void loadVenueDay(), 5000);
          }
        }
      })();
      return venueListRequest;
    }

    function venueListVisible() {
      return !document.getElementById('venuesView').classList.contains('hidden');
    }

    function scheduleVenueDeadlineSweep() {
      if (!venueListVisible() || venueDeadlineSweep || venueDeadlineTimer !== null) return;
      venueDeadlineTimer = setTimeout(() => {
        venueDeadlineTimer = null;
        void loadVenueNextDeadlines();
      }, 1000);
    }

    const deadlineStorageKey = (day, code) => 'kyotei-cloud-deadlines-v1:' + day + ':' + code;

    function normalizedDeadlines(times) {
      const clean = {};
      if (!times || typeof times !== 'object') return clean;
      for (const [race, raw] of Object.entries(times)) {
        if (!/^(?:[1-9]|1[0-2])$/.test(race) || typeof raw !== 'string') continue;
        if (/^(?:[01]?[0-9]|2[0-3]):[0-5][0-9]$/.test(raw)) clean[race] = raw.padStart(5,'0');
        else if (/^(中止|中止順延|不成立)$/.test(raw)) clean[race] = raw;
      }
      return clean;
    }

    function getScheduledTimes(day, code) {
      const key = day + ':' + code;
      if (scheduledTimes.has(key)) return scheduledTimes.get(key);
      try {
        const stored = JSON.parse(localStorage.getItem(deadlineStorageKey(day,code)) || 'null');
        const times = normalizedDeadlines(stored?.times);
        if (Object.keys(times).length) {
          const info = {at:Number(stored.at)||0, times};
          scheduledTimes.set(key,info);
          return info;
        }
      } catch {}
      return null;
    }

    function rememberSchedule(data, day, code) {
      if (data?.day !== day || data?.venue !== code) return getScheduledTimes(day,code);
      const times = normalizedDeadlines(data.deadlines);
      if (!Object.keys(times).length) return getScheduledTimes(day,code);
      const info = {at:Date.now(), times:{...(getScheduledTimes(day,code)?.times || {}), ...times}};
      scheduledTimes.set(day+':'+code,info);
      try { localStorage.setItem(deadlineStorageKey(day,code),JSON.stringify(info)); } catch {}
      return info;
    }

    function completeSchedule(info) {
      return !!info?.times && Object.keys(info.times).length===12;
    }

    const omuraChangedDay = (day,code) => day==='20261226' && code==='24';
    let omuraDeadlineCheckedAt = 0;
    function getVenueDeadlines(day,code) {
      const key=day+':'+code, existing=getScheduledTimes(day,code);
      const changed=omuraChangedDay(day,code);
      if (!changed && completeSchedule(existing)) return Promise.resolve(existing);
      if (changed && completeSchedule(existing) && Date.now()-omuraDeadlineCheckedAt<60000) return Promise.resolve(existing);
      if (scheduleRequests.has(key)) return scheduleRequests.get(key);
      if (!changed && existing && Date.now()-existing.at<180000) return Promise.resolve(existing);
      const task = (async () => {
        try {
          const res = await fetch('/api/race/deadlines?' + new URLSearchParams({day,venue:code}), {cache:'no-store'});
          const data = res.ok ? await res.json() : null;
          if (changed && data?.day===day && data?.venue===code) omuraDeadlineCheckedAt=Date.now();
          return rememberSchedule(data,day,code);
        } catch { return getScheduledTimes(day,code); }
      })();
      scheduleRequests.set(key,task);
      void task.finally(() => {
        scheduleRequests.delete(key);
        if (!venueListVisible() && selectedVenue?.code===code && (selectedDate||jstDate())===day) paintRaceSchedule();
      });
      return task;
    }

    function nextRaceEntry(info, nowHM = null) {
      if (!nowHM) {
        const parts = new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date());
        nowHM = parts.find(p=>p.type==='hour').value + ':' + parts.find(p=>p.type==='minute').value;
      }
      return Object.entries(info?.times || {})
        .filter(([,t])=>/^[0-2]\d:[0-5]\d$/.test(t) && t>nowHM)
        .sort((a,b)=>a[1].localeCompare(b[1]) || Number(a[0])-Number(b[0]))[0] || null;
    }

    function initialRace(info) {
      const upcoming = nextRaceEntry(info);
      if (upcoming) return Number(upcoming[0]);
      // When the day is over, show the latest confirmed race, not the first.
      const finished = Object.entries(info?.times || {}).filter(([,t])=>/^[0-2]\d:[0-5]\d$/.test(t))
        .sort((a,b)=>b[1].localeCompare(a[1]) || Number(b[0])-Number(a[0]));
      return finished.length ? Number(finished[0][0]) : 1;
    }

    function paintVenueDeadline(code, info) {
      const el = document.querySelector(`[data-next="${code}"]`);
      if (!el) return;
      const next = nextRaceEntry(info);
      el.textContent = next ? `次 ${next[0]}R ${next[1]}` : completeSchedule(info) ? '本日終了' : '';
    }

    async function loadVenueNextDeadlines() {
      if (venueDeadlineSweep || !venueListVisible() || !venueDay || venueDay.day!==jstDate()) return;
      const day=venueDay.day;
      venueDeadlineSweep=true;
      try {
        // Paint every cached venue immediately, then request only unconfirmed times.
        for (const code of venueDay.codes) paintVenueDeadline(code,getScheduledTimes(day,code));
        for (const code of venueDay.codes) {
          if (!venueListVisible() || venueDay?.day!==day) break;
          if (!omuraChangedDay(day,code) && completeSchedule(getScheduledTimes(day,code))) continue;
          const info=await getVenueDeadlines(day,code);
          if (venueDay?.day===day) paintVenueDeadline(code,info);
        }
      } finally { venueDeadlineSweep=false; }
    }

    function paintRaceSchedule() {
      const day = selectedDate || jstDate(), code = selectedVenue.code;
      const key = day + ':' + code;
      const known = venueDay?.day === day;
      const expected = known && venueDay.codes.has(code);
      const info = getScheduledTimes(day,code);
      const value = info?.times?.[selectedRace];
      const loading = scheduleRequests.has(key);
      const exists = value || (info && Object.keys(info.times).length);
      const cancelled = known && venueDay.cancelled?.[code];
      const meet = cancelled || (known ? (expected ? '開催あり' : '開催なし') : exists ? '開催あり' : '開催未確認');
      let current = '締切予定：' + (value || (loading ? '確認中…' : '未確認'));
      if (cancelled) current = selectedRace + 'R：' + cancelled;
      else if (known && !expected) current = '締切予定：対象なし';
      else if (/^(中止|中止順延|不成立)$/.test(value || '')) current = selectedRace + 'R：' + value;
      else if (value) current += '（日本時間）';
      document.getElementById('raceSchedule').textContent = meet + '　' + current;
      document.getElementById('raceBar').querySelectorAll('[data-cutoff]').forEach(el => {
        el.textContent = info?.times?.[el.dataset.cutoff] || '—';
      });
    }

    async function loadRaceSchedule() {
      const day = selectedDate || jstDate(), code = selectedVenue.code;
      if (day === jstDate()) await loadVenueDay();
      if (code !== selectedVenue.code || day !== (selectedDate || jstDate())) return;
      if (venueDay?.day === day && !venueDay.codes.has(code)) { paintRaceSchedule(); return; }
      const pending = getVenueDeadlines(day,code);
      paintRaceSchedule();
      await pending;
      if (code === selectedVenue.code && day === (selectedDate || jstDate())) paintRaceSchedule();
    }

    const historyBox = document.getElementById('predictionHistory');
    const historyMore = document.getElementById('historyMore');
    const historyStatus = document.getElementById('predictionSaveStatus');
    let historyLimit = 30;
    let historyRender = 0;
    let dbOpen;
    const cloudHistoryEnabled = {{ cloud_history_enabled | tojson }};
    let archiveChain = Promise.resolve();
    async function cloudArchive(records) {
      if (!cloudHistoryEnabled || !records.length) return;
      const res = await fetch('/api/history/cloud',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({records})});
      if (!res.ok) throw new Error('クラウド保存失敗');
      const data=await res.json();
      if (data.status !== 'ok' || data.records !== records.length) throw new Error('クラウド保存確認失敗');
    }
    function archiveMarker(record) { return 'kyotei-cloud-archive-v1:'+record.key+':'+record.savedAt; }
    function archived(record) { try { return localStorage.getItem(archiveMarker(record))==='1'; } catch {return false;} }
    function queueArchive(records) {
      if (!cloudHistoryEnabled || !records.length) return;
      archiveChain=archiveChain.catch(()=>{}).then(async()=>{
        const pending=records.filter(record=>!archived(record));
        for(let i=0;i<pending.length;i+=50) {
          const group=pending.slice(i,i+50);
          await cloudArchive(group);
          for(const row of group) { try { localStorage.setItem(archiveMarker(row),'1'); } catch {} }
        }
        document.getElementById('cloudHistoryStatus').textContent='クラウド保存確認済み';
      }).catch(()=>{ document.getElementById('cloudHistoryStatus').textContent='クラウド保存未確認（この端末の保存は維持）'; });
    }
    async function syncExistingHistory() {
      if(!cloudHistoryEnabled) return;
      try {
        const rows=await readPredictions(Number.MAX_SAFE_INTEGER);
        queueArchive(rows);
      } catch {
        document.getElementById('cloudHistoryStatus').textContent='この端末の履歴のバックアップ未確認';
      }
    }
    async function cloudRead(query) {
      if (!cloudHistoryEnabled) return [];
      const response=await fetch('/api/history/cloud?'+query,{cache:'no-store'});
      if(!response.ok) throw new Error('クラウド履歴取得失敗');
      const data=await response.json();
      if(data.status!=='ok'||!Array.isArray(data.records)) throw new Error('クラウド履歴取得失敗');
      return data.records;
    }

    function predictionDb() {
      if (!dbOpen) {
        dbOpen = new Promise((resolve, reject) => {
          const req = indexedDB.open('kyotei-cloud-predictions', 2);
          req.onupgradeneeded = () => {
            const db = req.result;
            if (!db.objectStoreNames.contains('first')) {
              const store = db.createObjectStore('first', {keyPath:'key'});
              store.createIndex('bySavedAt','savedAt');
            }
            if (!db.objectStoreNames.contains('snap')) {
              db.createObjectStore('snap', {keyPath:'key'});
            }
          };
          req.onsuccess = () => {
            const db = req.result;
            db.onversionchange = () => { db.close(); dbOpen = null; };
            resolve(db);
          };
          req.onerror = () => reject(req.error);
          req.onblocked = () => reject(new Error('保存領域を開けません'));
        }).catch(err => { dbOpen = null; throw err; });
      }
      return dbOpen;
    }

    async function addFirstPrediction(record) {
      const db = await predictionDb();
      return new Promise((resolve,reject) => {
        const tx = db.transaction('first','readwrite');
        const req = tx.objectStore('first').add(record);
        let existing = false;
        req.onerror = event => {
          if (req.error?.name === 'ConstraintError') { existing = true; event.preventDefault(); }
        };
        tx.oncomplete = () => { if(!existing) queueArchive([record]); resolve(!existing); };
        tx.onabort = () => reject(tx.error || req.error || new Error('保存できません'));
      });
    }

    async function getFirstPrediction(key) {
      const db = await predictionDb();
      return new Promise((resolve, reject) => {
        const req = db.transaction('first', 'readonly').objectStore('first').get(key);
        req.onsuccess = () => resolve(req.result || null);
        req.onerror = () => reject(req.error);
      });
    }

    async function putFirstPrediction(record) {
      const db = await predictionDb();
      return new Promise((resolve, reject) => {
        const tx = db.transaction('first', 'readwrite');
        tx.objectStore('first').put(record);
        tx.oncomplete = () => resolve();
        tx.onabort = () => reject(tx.error || new Error('保存できません'));
      });
    }

    async function getSnapshot(key) {
      const db = await predictionDb();
      return new Promise((resolve, reject) => {
        const req = db.transaction('snap', 'readonly').objectStore('snap').get(key);
        req.onsuccess = () => resolve(req.result || null);
        req.onerror = () => reject(req.error);
      });
    }

    async function putSnapshot(record) {
      const db = await predictionDb();
      return new Promise((resolve, reject) => {
        const tx = db.transaction('snap', 'readwrite');
        tx.objectStore('snap').put(record);
        tx.oncomplete = () => resolve();
        tx.onabort = () => reject(tx.error || new Error('保存できません'));
      });
    }

    async function readPredictions(limit) {
      const db = await predictionDb();
      return new Promise((resolve,reject) => {
        const req = db.transaction('first','readonly').objectStore('first').index('bySavedAt').openCursor(null,'prev');
        const rows = [];
        req.onsuccess = () => {
          const cursor = req.result;
          if (!cursor || rows.length >= limit) { resolve(rows); return; }
          rows.push(cursor.value);
          cursor.continue();
        };
        req.onerror = () => reject(req.error);
      });
    }

    function phaseLabel(phase) { return phase === 'pre' ? '展示前' : '展示後'; }

    async function displayHistory() {
      const id = ++historyRender;
      const list = document.getElementById('historyList');
      try {
        let rows = await readPredictions(historyLimit + 1);
        if (cloudHistoryEnabled) {
          try {
            const remote=await cloudRead('limit='+Math.min(10000,historyLimit+1));
            const localByKey=new Map(rows.map(row=>[row.key,row]));
            for(const row of remote) if(!localByKey.has(row.key)) localByKey.set(row.key,row);
            rows=[...localByKey.values()].sort((a,b)=>String(b.savedAt).localeCompare(String(a.savedAt)));
          } catch {
            document.getElementById('cloudHistoryStatus').textContent='クラウド履歴未取得（端末の保存を表示）';
          }
        }
        if (id !== historyRender) return;
        const fmt = new Intl.DateTimeFormat('ja-JP',{
          timeZone:'Asia/Tokyo', year:'numeric', month:'numeric', day:'numeric',
          hour:'2-digit', minute:'2-digit', second:'2-digit'});
        list.replaceChildren();
        if (!rows.length) list.textContent = 'まだ保存された予想はありません。';
        for (const row of rows.slice(0,historyLimit)) {
          const item = document.createElement('article');
          item.className = 'p-2 border-t border-slate-200';
          const title = document.createElement('div');
          title.className = 'font-bold';
          title.textContent = row.day.replace(/^(\d{4})(\d{2})(\d{2})$/,'$1/$2/$3') + ' ' + row.venueName + ' ' + row.race + 'R｜' + phaseLabel(row.phase);
          const stamp = document.createElement('div');
          stamp.textContent = '初回保存：' + fmt.format(new Date(row.savedAt)) + '（日本時間）';
          const combos = document.createElement('div');
          combos.textContent = row.combos.map(c=>c.key).join('、');
          item.append(title, stamp, combos);
          list.append(item);
        }
        historyMore.classList.toggle('hidden',rows.length <= historyLimit);
      } catch {
        if (id !== historyRender) return;
        list.textContent = 'このブラウザの保存履歴を開けませんでした。';
        historyMore.classList.add('hidden');
      }
    }

    async function rememberFirstPrediction(identity, phase, combos, current) {
      const valid = Array.isArray(combos) && combos.length > 0 &&
        combos.every(c => typeof c.key === 'string' && /^[1-6]-[1-6]-[1-6]$/.test(c.key) &&
          typeof c.prob === 'number' && Number.isFinite(c.prob));
      if (!identity || !valid) return;
      const key = [identity.day, identity.venue, identity.race, phase].join(':');
      const entry = {...identity, key, phase, savedAt: new Date().toISOString(), combos: combos.map(({key,prob})=>({key,prob}))};
      try {
        const added = await addFirstPrediction(entry);
        if (current()) historyStatus.textContent = phaseLabel(phase) + (added ? 'の初回予想を保存しました' : 'の初回予想は保存済み（上書きなし）');
        if (historyBox.open) void displayHistory();
      } catch {
        if (current()) historyStatus.textContent = 'このブラウザに予想を保存できませんでした。';
      }
    }

    historyBox.addEventListener('toggle', () => { if (historyBox.open) void displayHistory(); });
    historyMore.addEventListener('click', () => { historyLimit += 30; void displayHistory(); });

    function renderVenueGrid() {
      const grid = document.getElementById('venueGrid');
      const typeLabel = { in_strong: 'イン強', standard: '標準', rough: '波乱注意' };
      const headCls = { in_strong: 'vh-in', standard: 'vh-std', rough: 'vh-rough' };
      const cardCls = { in_strong: 'venue-in', standard: '', rough: 'venue-rough' };

      grid.innerHTML = VENUES.map(v => `
        <button data-code="${v.code}" class="venue-btn venue-card ${cardCls[v.type]} text-center w-full">
          <div class="${headCls[v.type]} py-1 px-1 text-[13px] font-extrabold leading-tight truncate">${v.name}</div>
          <div class="py-2 px-1 space-y-1">
            <div class="text-[10px] font-extrabold ${v.type==='in_strong'?'text-sky-700':v.type==='rough'?'text-amber-700':'text-blue-700'}">
              ${typeLabel[v.type]}
            </div>
            <div class="inline-block text-[9px] font-bold px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 truncate max-w-full">
              ${v.badge}
            </div>
            <div data-meet="${v.code}" class="text-[9px] font-bold text-slate-600">開催未確認</div>
            <div data-next="${v.code}" class="text-[9px] font-bold text-sky-800"></div>
            <div data-cloud-hits="${v.code}" class="text-xs font-extrabold text-sky-800">🎯 ―/12</div>
          </div>
        </button>
      `).join('');

      updateVenueBadges();
      grid.querySelectorAll('.venue-btn').forEach(btn => {
        btn.addEventListener('click', () => {
          const v = VENUES.find(x => x.code === btn.dataset.code);
          if (!v) return;
          openVenue(v);
        });
      });
    }

    async function openVenue(v) {
      clearTimeout(venueDeadlineTimer);
      venueDeadlineTimer = null;
      selectedVenue = v;
      selectedDate = null;
      const day=jstDate(), info=getScheduledTimes(day,v.code);
      const knownNotHeld=venueDay?.day===day && !venueDay.codes.has(v.code);
      selectedRace = completeSchedule(info) || knownNotHeld ? initialRace(info) : 0;
      document.getElementById('venuesView').classList.add('hidden');
      document.getElementById('raceView').classList.remove('hidden');
      document.getElementById('backBtn').classList.remove('hidden');
      document.getElementById('venueType').value = v.type;
      updateHeader();
      renderRaceBar();
      loadSelectedRace(selectedRace===0);
      window.scrollTo({ top: 0, behavior: 'smooth' });
      if (selectedRace!==0) return;
      const attempt=fetchAttempt;
      const schedule=await getVenueDeadlines(day,v.code);
      if (attempt!==fetchAttempt || selectedVenue.code!==v.code || selectedRace!==0 ||
          venueListVisible() || jstDate()!==day) return;
      selectedRace=initialRace(schedule);
      renderRaceBar();
      loadSelectedRace();
    }

    function showVenues() {
      invalidateRaceRequests();
      document.getElementById('raceView').classList.add('hidden');
      document.getElementById('venuesView').classList.remove('hidden');
      document.getElementById('backBtn').classList.add('hidden');
      document.getElementById('headerTitle').textContent = '全国24場 レース場一覧';
      document.getElementById('headerSub').textContent = '場をタップして予想画面を開く';
      void loadVenueDay();
      drawVenueHitCounts();
      setTimeout(refreshVenueHitCounts, 1000);
      if (venueDay?.day === jstDate()) {
        for (const code of venueDay.codes) paintVenueDeadline(code,getScheduledTimes(venueDay.day,code));
        scheduleVenueDeadlineSweep();
      }
    }

    function updateHeader() {
      document.getElementById('headerTitle').textContent = `${selectedVenue.name} ${selectedRace}R`;
      const tMap = { in_strong: 'イン強め', standard: '標準水面', rough: '荒れやすい' };
      const today = jstDate('label');
      const date = selectedDate ? `${selectedDate.slice(0,4)}年${Number(selectedDate.slice(4,6))}月${Number(selectedDate.slice(6,8))}日` : today;
      document.getElementById('headerSub').textContent = `${date}　${selectedVenue.badge} / ${tMap[selectedVenue.type]}`;
    }

    const dailyHitCache = new Map();
    const dailyHitInflight = new Map();

    function hitTicketKeys(rows) {
      return [...new Set((Array.isArray(rows) ? rows : []).map(x=>typeof x==='string'?x:x?.key)
        .filter(x=>typeof x==='string' && /^[1-6]-[1-6]-[1-6]$/.test(x) && new Set(x.split('-')).size===3))];
    }

    function hitStatus(actual,picks) {
      return !actual?.length || !picks?.length ? 'unknown' : picks.some(x=>actual.includes(x))?'hit':'miss';
    }

    function raceHitSummary(actual, imported, pre, post) {
      const m=hitTicketKeys(imported?.miyuki?.tickets);
      const o=hitTicketKeys([...(imported?.omega?.main||[]),...(imported?.omega?.osae||[])]);
      const p=hitTicketKeys(pre).slice(0,10), q=hitTicketKeys(post).slice(0,6);
      // This is the same union displayed by the existing triple-combine screen.
      // Only call it combined when all three sources are actually present.
      const combo = c => c.length&&m.length&&o.length ? mergeTripleSets(c,m,o).entries.map(x=>x.key) : [];
      return {m:hitStatus(actual,m),o:hitStatus(actual,o),pre:hitStatus(actual,p),post:hitStatus(actual,q),
        combinedPre:hitStatus(actual,combo(p)),combinedPost:hitStatus(actual,combo(q))};
    }

    function tagTicket(element, identity, ticket) {
      if (!identity?.day || !identity?.venue || !identity?.race) return;
      element.dataset.resultDay=identity.day;
      element.dataset.resultVenue=identity.venue;
      element.dataset.resultRace=String(identity.race);
      element.dataset.resultTicket=ticket;
    }

    function paintWinningTickets(root=document) {
      for(const el of root.querySelectorAll('[data-result-ticket]')) {
        const {resultDay:day,resultVenue:venue,resultRace:race,resultTicket:ticket}=el.dataset;
        const result=dailyHitCache.get(day), key=venue+'-'+race;
        const won=!!result?.results?.[key]?.includes(ticket);
        el.classList.toggle('ticket-winner',won);
        let label=el.querySelector('.ticket-payout');
        if(!won){label?.remove();continue;}
        const yen=result?.payouts?.[key]?.[ticket];
        if(!label){
          label=document.createElement('span');
          label.className='ticket-payout';
          el.appendChild(label);
        }
        label.textContent=Number.isSafeInteger(yen)&&yen>0?'🎯 '+yen.toLocaleString('ja-JP')+'円 /100円':'🎯 払戻未確認';
      }
    }

    // Any of the three sources can count; never count the same race twice.
    function venueCombinedHitCount(state, day, code) {
      let hits=0, checked=0;
      for(let race=1;race<=12;race++) {
        const actual=state?.results?.[code+'-'+race];
        if(!actual?.length)continue;
        const pre=hitTicketKeys(state.saved.get(day+':'+code+':'+race+':pre')).slice(0,10);
        const post=hitTicketKeys(state.saved.get(day+':'+code+':'+race+':post')).slice(0,6);
        const imported=state.imported.get(code+'-'+race);
        const m=hitTicketKeys(imported?.miyuki?.tickets);
        const o=hitTicketKeys([...(imported?.omega?.main||[]),...(imported?.omega?.osae||[])]);
        const picks=[...pre,...post,...m,...o];
        if(!picks.length)continue;
        checked++;
        if(hitStatus(actual,picks)==='hit')hits++;
      }
      return {hits,checked};
    }

    function drawVenueHitCounts() {
      const day=jstDate(), state=dailyHitCache.get(day);
      for(const el of document.querySelectorAll('#venueGrid [data-cloud-hits]')) {
        const code=el.dataset.cloudHits;
        if(!code)continue;
        const {hits,checked}=venueCombinedHitCount(state,day,code);
        el.textContent='🎯 '+(checked?hits:'―')+'/12';
        el.title='MIYUKI・Ω・Cloud 展示前10点／展示後6点のどれか的中（同一レースは1件、締切後保存含む）｜照合済 '+checked+'/12'+(state?.stale?'｜更新未確認':'');
        el.setAttribute('aria-label',el.textContent+' '+el.title);
      }
    }

    function refreshVenueHitCounts() {
      if(!venueListVisible()||document.hidden||batchRunning)return;
      const day=jstDate(), state=dailyHitCache.get(day);
      drawVenueHitCounts();
      if(!state||Date.now()-state.at>=120000)void loadRaceHitBadges(day,true);
    }

    function overlapScoreFor(day,code,race) {
      const scores=dailyHitCache.get(day)?.overlapScores;
      const n=scores?.[code+'-'+race];
      return Number.isInteger(n)&&n>=0&&n<=100 ? n : null;
    }

    function overlapScoreText(n) {
      return n===null?'未確認':n+'点';
    }

    function drawBatchOverlap(row) {
      if(!row.overlapLine || batch?.phase!=='pre')return;
      const score=overlapScoreFor(batch.day,row.venue,row.race);
      row.overlapLine.textContent='展示前 総合期待度 '+overlapScoreText(score)+'（参考・Cloud10点固定）';
    }

    function drawOverlapScores() {
      const day=selectedDate||jstDate(), code=selectedVenue?.code;
      const el=document.getElementById('overlapExpectation');
      if(el && !venueListVisible()) {
        const score=overlapScoreFor(day,code,selectedRace);
        el.textContent='展示前 2つ以上の総合期待度：'+overlapScoreText(score)+'（参考・Cloud10点固定／確率ではありません）';
      }
      for(const el of document.querySelectorAll('#raceBar [data-overlap-race]')){
        const n=overlapScoreFor(day,code,Number(el.dataset.overlapRace));
        el.textContent='期待 '+(n===null?'―':n+'点');
      }
      if(batch?.phase==='pre')batch.rows.forEach(drawBatchOverlap);
    }

    function drawRaceHitBadges() {
      drawOverlapScores();
      const day=selectedDate||jstDate(), code=selectedVenue?.code, state=dailyHitCache.get(day);
      const legend=document.getElementById('raceHitLegend');
      if (!legend || venueListVisible()) return;
      const symbols={hit:'🎯',miss:'×',unknown:'－'};
      const titleFor={hit:'的中',miss:'外れ',unknown:'未保存／未確認'};
      for(const el of document.querySelectorAll('#raceBar [data-hit-race]')) {
        const race=Number(el.dataset.hitRace), key=code+'-'+race;
        el.replaceChildren();
        const actual=state?.results?.[key];
        if (!actual?.length) continue; // no false misses before official result
        const entry=state.imported.get(key);
        const saved=state.saved;
        const pre=saved.get(day+':'+code+':'+race+':pre')||[];
        const post=saved.get(day+':'+code+':'+race+':post')||[];
        const r=raceHitSummary(actual,entry,pre,post);
        const lines=[['M',r.m],['Ω',r.o],['C前',r.pre,'後',r.post],['合前',r.combinedPre,'後',r.combinedPost]];
        for(const line of lines) {
          const item=document.createElement('span');
          item.textContent=line[0]+symbols[line[1]]+(line.length===4?' '+line[2]+symbols[line[3]]:'');
          if(line[1]==='hit'||line[3]==='hit')item.classList.add('hit-yes');
          el.appendChild(item);
        }
        el.setAttribute('aria-label','公式結果 '+actual.join('／')+'、MIYUKI '+titleFor[r.m]+'、Ω '+titleFor[r.o]+
          '、Cloud 展示前 '+titleFor[r.pre]+' 展示後 '+titleFor[r.post]+'、合体 展示前 '+titleFor[r.combinedPre]+' 展示後 '+titleFor[r.combinedPost]);
      }
      legend.textContent=!state?'公式の的中結果を確認中…':(state.stale?'公式結果の更新未確認。確認済み分のみ。 ':'')+
        'M=MIYUKI、Ω、C=Cloud、合=合体｜🎯的中 ×外れ －未確認｜前10点・後6点の保存照合（締切後保存含む）';
    }

    async function loadRaceHitBadges(day=jstDate(), allowList=false) {
      if ((!allowList && venueListVisible()) || day!==jstDate()) return;
      const old=dailyHitCache.get(day);
      if (old && Date.now()-old.at<90000) {drawRaceHitBadges();drawVenueHitCounts();paintWinningTickets();return;}
      if(dailyHitInflight.has(day))return dailyHitInflight.get(day);
      const task=(async()=>{
        try {
          const res=await fetch('/api/race/daily-hits?day='+encodeURIComponent(day),{cache:'no-store'});
          const data=res.ok?await res.json():null;
          if(data?.day!==day)throw new Error('結果未取得');
          const imported=new Map(old?.imported||[]);
          if (data.storageOk) {
            for(const r of data.miyuki||[]) {const k=r.jcd+'-'+r.raceNo;imported.set(k,{...imported.get(k),miyuki:r});}
            for(const r of data.omega||[]) {const k=r.jcd+'-'+r.raceNo;imported.set(k,{...imported.get(k),omega:r});}
          }
          const saved=new Map(old?.saved||[]);
          for(const r of data.records||[])if(r.key?.startsWith(day+':'))saved.set(r.key,r.combos);
          // Match existing first-prediction precedence: this browser's saved first wins.
          try{
            const local=await readPredictions(Number.MAX_SAFE_INTEGER);
            for(const r of local)if(r.day===day&&r.key?.startsWith(day+':')&&r.combos?.length)saved.set(r.key,r.combos);
          }catch{}
          for(const phase of ['pre','post']){
            try{
              const rows=JSON.parse(localStorage.getItem('kyotei-cloud-batch-ready-v1:'+day+':'+phase)||'[]');
              for(const r of rows)if(validBatchCombos(r.combos,phase)){
                const key=[day,r.venue,r.race,phase].join(':');
                if(!saved.has(key))saved.set(key,r.combos);
              }
            }catch{}
          }
          dailyHitCache.set(day,{at:Date.now(),results:{...(old?.results||{}),...(data.results||{})},payouts:{...(old?.payouts||{}),...(data.payouts||{})},saved,imported,overlapScores:data.storageOk&&data.overlapScores&&typeof data.overlapScores==='object'?data.overlapScores:{},stale:!!data.stale||!data.storageOk});
        }catch{
          dailyHitCache.set(day,{at:Date.now(),results:old?.results||{},payouts:old?.payouts||{},saved:old?.saved||new Map(),imported:old?.imported||new Map(),overlapScores:{},stale:true});
        }
        drawRaceHitBadges();
        drawVenueHitCounts();
        paintWinningTickets();
      })();
      dailyHitInflight.set(day,task);
      try{await task;}finally{dailyHitInflight.delete(day);}
    }

    function renderRaceBar() {
      const bar = document.getElementById('raceBar');
      bar.innerHTML = Array.from({ length: 12 }, (_, i) => i + 1).map(r => `
        <button data-r="${r}" aria-label="${r}R" class="r-btn px-2.5 py-1.5 rounded-lg text-xs font-extrabold whitespace-nowrap ${r===selectedRace?'bg-sky-700 text-white':'bg-slate-100 text-slate-700'}">
          <span>${r}R</span><span class="block text-[9px] font-normal" data-cutoff="${r}">—</span>
          <span class="block text-[9px] font-bold" data-overlap-race="${r}">期待 ―</span>
          <span class="race-hit-grid" data-hit-race="${r}"></span>
        </button>
      `).join('');
      drawRaceHitBadges();
      // Give the race's own data request first priority; no result fetch for 0R.
      if (selectedRace) setTimeout(() => void loadRaceHitBadges(), 1000);
      bar.querySelectorAll('.r-btn').forEach(btn => {
        btn.addEventListener('click', () => {
          const next = Number(btn.dataset.r);
          if (next === selectedRace) return;
          selectedRace = next;
          updateHeader();
          renderRaceBar();
          loadSelectedRace();
        });
      });
    }

    function renderBoatInputs() {
      const wrap = document.getElementById('boatInputs');
      wrap.innerHTML = boats.map(b => `
        <div class="grid grid-cols-12 gap-1 items-center text-xs bg-slate-50 p-1.5 rounded-xl border border-slate-100">
          <div class="col-span-12 flex items-center gap-2 min-w-0">
            <span class="w-5 h-5 rounded flex items-center justify-center font-extrabold text-[11px] shrink-0 boat-${b.id}">${b.id}</span>
            <span class="racer-name font-bold break-words" data-boat="${b.id}"></span>
          </div>
          <div class="col-span-2 flex items-center gap-0.5">
            <select data-id="${b.id}" data-f="grade" class="bi border border-slate-200 rounded px-0.5 py-1 text-[10px] font-bold bg-white">
              ${b.grade == null ? '<option value="" selected disabled>未取得</option>' : ''}
              ${['A1','A2','B1','B2'].map(g => `<option ${b.grade===g?'selected':''}>${g}</option>`).join('')}
            </select>
          </div>
          <input data-id="${b.id}" data-f="winRate" type="number" step="0.01" value="${b.winRate ?? ''}" placeholder="未取得" class="bi col-span-2 border border-slate-200 rounded px-1 py-1 text-right bg-white text-[11px]" />
          <input data-id="${b.id}" data-f="motor" type="number" step="0.1" value="${b.motor ?? ''}" placeholder="未取得" class="bi col-span-2 border border-slate-200 rounded px-1 py-1 text-right bg-white text-[11px]" />
          <input data-id="${b.id}" data-f="st" type="number" step="0.01" value="${b.st ?? ''}" placeholder="未取得" class="bi col-span-2 border border-slate-200 rounded px-1 py-1 text-right bg-white text-[11px]" />
          <input data-id="${b.id}" data-f="exTime" type="number" step="0.01" value="${b.exTime ?? ''}" placeholder="未取得" class="bi col-span-3 border border-slate-200 rounded px-1 py-1 text-right bg-white text-[11px]" />
          <label class="col-span-1 text-center text-[10px] font-bold">
            <input data-id="${b.id}" data-f="f" type="checkbox" ${b.f?'checked':''} class="bi accent-rose-600" />
          </label>
        </div>
      `).join('');
      wrap.querySelectorAll('.racer-name').forEach(el => {
        const boat = boats.find(b => b.id === Number(el.dataset.boat));
        el.textContent = boat?.racerName || '選手名未取得';
      });
      wrap.querySelectorAll('.bi').forEach(el => {
        if (el.type === 'checkbox' && boats.find(b => b.id === Number(el.dataset.id))?.f == null) {
          el.indeterminate = true; el.title = 'F数未取得';
        }
        el.addEventListener('change', e => {
          const b = boats.find(x => x.id === Number(e.target.dataset.id));
          const f = e.target.dataset.f;
          if (!b) return;
          if (e.target.type === 'checkbox') b[f] = e.target.checked;
          else if (e.target.type === 'number') b[f] = e.target.value === '' && b[f] === null ? null : Number(e.target.value) || 0;
          else b[f] = e.target.value;
        });
      });
    }

    function drawIndividualCombos(combos, phase, identity=null) {
      const selected = Number(document.getElementById('prePointCount').value);
      const count = phase === 'pre' ? ([4, 6, 8, 10, 12].includes(selected) ? selected : 10) : 6;
      const topCombos = combos.slice(0, count);
      document.getElementById('combosCaption').textContent = 'おすすめ3連単（上位' + count + '点）';
      document.getElementById('combosOutput').innerHTML = topCombos.map(c => `
        <div class="flex items-center justify-between px-3 py-2 rounded-lg border border-slate-200 bg-white text-xs font-bold">
          <span>${c.key}</span>
          <span class="text-sky-700">${c.prob}%</span>
        </div>
      `).join('');
      const container=document.getElementById('combosOutput');
      [...container.children].forEach((el,i)=>tagTicket(el,identity,topCombos[i].key));
      paintWinningTickets(container);
      return topCombos;
    }

    function mergeTripleSets(appKeys, miyukiKeys, omegaKeys) {
      const order = [];
      const src = new Map();
      const add = (keys, name) => {
        for (const k of keys) {
          if (!src.has(k)) { src.set(k, []); order.push(k); }
          if (!src.get(k).includes(name)) src.get(k).push(name);
        }
      };
      add(appKeys, 'アプリ'); add(miyukiKeys, 'MIYUKI'); add(omegaKeys, 'Ω');
      const entries = order.map(k => ({ key: k, srcs: src.get(k) }));
      entries.sort((a, b) => b.srcs.length - a.srcs.length);
      return { total: order.length, entries };
    }

    function tripleChip(key, srcs, identity=null) {
      const chip = document.createElement('span');
      const n = srcs.length;
      chip.style.cssText = 'display:inline-flex;flex-direction:column;align-items:center;padding:2px 7px;border-radius:8px;border:1px solid;font-weight:700;line-height:1.25;' +
        (n >= 3 ? 'background:#fee2e2;border-color:#f87171;color:#991b1b;'
          : n === 2 ? 'background:#dbeafe;border-color:#60a5fa;color:#1e40af;'
          : 'background:#f8fafc;border-color:#cbd5e1;color:#334155;');
      const k = document.createElement('span');
      k.textContent = key;
      const s = document.createElement('span');
      s.style.cssText = 'font-size:9px;font-weight:600;opacity:0.75;';
      s.textContent = srcs.map(x => x === 'アプリ' ? 'ア' : x === 'MIYUKI' ? 'M' : 'Ω').join('·');
      chip.append(k, s);
      tagTicket(chip,identity,key);
      return chip;
    }

    function fillTripleBox(box, merged, omegaMissing, identity=null) {
      const head = document.createElement('div');
      head.className = 'font-bold text-slate-800';
      head.textContent = 'トリプル合体（アプリ＋MIYUKI＋Ω） ' + merged.total + '点';
      box.appendChild(head);
      const wrap = document.createElement('div');
      wrap.style.cssText = 'display:flex;flex-wrap:wrap;gap:4px;margin-top:4px;';
      for (const e of merged.entries) wrap.appendChild(tripleChip(e.key, e.srcs,identity));
      box.appendChild(wrap);
      const legend = document.createElement('div');
      legend.style.cssText = 'font-size:10px;color:#64748b;margin-top:4px;';
      legend.textContent = '色：緑=的中（払戻100円あたり）、赤=3つ重なり、青=2つ、グレー=1つ';
      box.appendChild(legend);
      if (omegaMissing) {
        const d = document.createElement('div');
        d.textContent = 'Ωは展示後が出たら入ります';
        box.appendChild(d);
      }
      paintWinningTickets(box);
    }

    let tripleDay = null;
    let tripleMap = new Map();
    let tripleAttempt = 0;
    const importedDayCache = new Map();

    async function drawTriple(identity, combos, cachedOnly = false) {
      const box = document.getElementById('tripleOutput');
      if (!box || !identity?.day || !identity?.venue) return;
      const attempt = ++tripleAttempt;
      const current = () => attempt === tripleAttempt && selectedDate === identity.day &&
        selectedVenue?.code === identity.venue && selectedRace === identity.race &&
        !document.getElementById('raceView').classList.contains('hidden');
      let map = importedDayCache.get(identity.day);
      if (!cachedOnly || !map) {
        const iso = identity.day.slice(0,4)+'-'+identity.day.slice(4,6)+'-'+identity.day.slice(6,8);
        try {
          const res = await fetch('/api/imported?date='+iso,{cache:'no-store'});
          if (res.ok) {
            const data = await res.json();
            if (data.date === iso) {
              map = new Map();
              for (const r of data.omega?.races || []) {
                const k = r.jcd+'-'+r.raceNo;
                map.set(k,{...(map.get(k)||{}),omega:r});
              }
              for (const r of data.miyuki?.races || []) {
                const k = r.jcd+'-'+r.raceNo;
                map.set(k,{...(map.get(k)||{}),miyuki:r});
              }
              importedDayCache.set(identity.day,map);
            }
          }
        } catch {}
      }
      if (!current()) return;
      box.replaceChildren();
      tripleMap = map || new Map();
      tripleDay = identity.day;
      const entry = tripleMap.get(identity.venue + '-' + identity.race);
      const head = document.createElement('div');
      head.className = 'font-bold text-slate-800';
      if (!entry?.omega && !entry?.miyuki) {
        head.textContent = 'トリプル合体（アプリ＋MIYUKI＋Ω）：データ待ち';
        box.appendChild(head);
        return;
      }
      const merged = mergeTripleSets(combos.map(c => c.key), entry.miyuki?.tickets || [],
        [...(entry.omega?.main || []), ...(entry.omega?.osae || [])]);
      fillTripleBox(box, merged, !entry.omega,identity);
    }

    function readPredictionEnv() {
      return {
        venueType: document.getElementById('venueType').value,
        windDir: document.getElementById('windDir').value,
        windSpeed: Number(document.getElementById('windSpeed').value) || 0,
        waveHeight: 1
      };
    }

    async function runPredict(saveIdentity = null, previewOnly = false, preview = null) {
      const id = ++predictAttempt;
      const phase = activePredictionPhase();
      const preExhibition = phase === 'pre';
      const completeExhibition = boats.length === 6 && boats.every(b => b.exTime != null);
      drawPredictionPhase(phase);
      if (boats.length !== 6 || boats.some(b => ['grade','winRate','motor','st','f'].some(k => b[k] == null))) {
        clearPrediction('未取得の項目があります');
        return;
      }
      if (!preExhibition && !completeExhibition) {
        clearPrediction('展示タイムが未取得です');
        return;
      }
      const identity = saveIdentity || (selectedDate ? { day: selectedDate, venue: selectedVenue.code, race: selectedRace } : null);
      const fixedKey = identity ? [identity.day, identity.venue, identity.race, phase].join(':') : null;
      let data = null;
      let fixedRecord = null;
      if (fixedKey) {
        try { fixedRecord = await getFirstPrediction(fixedKey); } catch {}
        if (id !== predictAttempt) return;
        if (fixedRecord && Array.isArray(fixedRecord.ranked) && Array.isArray(fixedRecord.combos) && fixedRecord.combos.length === (preExhibition ? 12 : 6)) {
          data = { ranked: fixedRecord.ranked, combos: fixedRecord.combos, likelyStyle: fixedRecord.likelyStyle };
          historyStatus.textContent = phaseLabel(phase) + 'の初回予想を表示しています（固定）';
        }
      }
      if (!data) {
        const env = readPredictionEnv();
        try {
          if (preview?.data && preview.key === JSON.stringify(env) && preExhibition) {
            data = preview.data;
          } else {
          const res = await fetch(preExhibition ? '/api/race/predict-pre' : '/api/predict', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ boats: boats.map(({ racerName, ...boat }) => boat), env })
          });
          data = await res.json();
          if (!res.ok || data.error) throw new Error(data.error || '予想計算に失敗しました');
          }
        } catch (err) {
          if (id === predictAttempt) clearPrediction(preExhibition && err.message.includes('6艇分') ? err.message : '予想を更新できませんでした');
          return;
        }
        if (id !== predictAttempt) return;
        if (fixedKey && !previewOnly) {
          try {
            if (!fixedRecord) {
              await addFirstPrediction({ ...identity, key: fixedKey, phase, savedAt: new Date().toISOString(), combos: data.combos.map(({key, prob}) => ({key, prob})), ranked: data.ranked, likelyStyle: data.likelyStyle });
              historyStatus.textContent = phaseLabel(phase) + 'の初回予想を保存しました';
              if (historyBox.open) void displayHistory();
            } else if (Array.isArray(fixedRecord.combos) && fixedRecord.combos.length === (preExhibition ? 12 : 6)) {
              data = { ...data, combos: fixedRecord.combos };
              if (!Array.isArray(fixedRecord.ranked)) {
                await putFirstPrediction({ ...fixedRecord, ranked: data.ranked, likelyStyle: data.likelyStyle });
              }
              historyStatus.textContent = phaseLabel(phase) + 'の初回予想を表示しています（固定）';
            }
          } catch {}
          if (id !== predictAttempt) return;
        }
      }
      document.getElementById('styleBadge').textContent = preExhibition ? '展示前予想（展示タイム不使用）' : '展示後｜' + data.likelyStyle;
      document.getElementById('rankingOutput').innerHTML = data.ranked.map(b => `
        <div class="flex items-center justify-between p-2 rounded-xl border border-slate-100 bg-slate-50">
          <div class="flex items-center gap-2">
            <span class="w-5 text-center font-extrabold text-sky-700">${b.mark || '-'}</span>
            <span class="w-7 h-7 rounded-lg flex items-center justify-center font-extrabold boat-${b.id}">${b.id}</span>
            <div class="text-xs">
              <div class="font-bold">${b.grade} / ${b.tags.join('・')}</div>
              <div class="text-[10px] text-slate-500">勝率${b.winRate} 機${b.motor}% ST${b.st} 展示${preExhibition ? "―" : b.exTime}</div>
            </div>
          </div>
          <div class="text-right">
            <div class="font-extrabold text-sm">${b.score}点</div>
            <div class="text-[10px] text-sky-700 font-semibold">${b.winProb}%</div>
          </div>
        </div>
      `).join('');
      individualResult = { id, phase, combos: data.combos, identity:previewOnly?null:identity };
      const topCombos = drawIndividualCombos(data.combos, phase,previewOnly?null:identity);
      if (identity && !previewOnly) void drawTriple(identity, topCombos);
    }

    document.getElementById('backBtn').addEventListener('click', showVenues);
    async function fetchRace(automatic = false, savedRoster = false) {
      invalidateRaceRequests();
      const id = fetchAttempt, venue = selectedVenue.code, race = selectedRace;
      const current = () => id === fetchAttempt && selectedVenue?.code === venue && selectedRace === race;
      const controller = new AbortController();
      sourceController = controller;
      const url = document.getElementById('raceUrlInput').value.trim();
      const status = document.getElementById('fetchStatus');
      status.classList.remove('hidden');
      status.textContent = `${selectedVenue.name} ${race}R：取得中…`;
      let showedRoster = savedRoster;
      try {
        if (automatic && !savedRoster) {
          // Preview only. A prediction is saved by the existing complete-data path below.
          try {
            const env = readPredictionEnv();
            const early = await fetch('/api/race/current', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ venue, race, rosterOnly: true, env }),
              signal: controller.signal
            });
            const pre = early.ok ? await readJsonResponse(early) : null;
            if (!current()) return;
            if (pre?.boats?.length === 6) {
              if (pre.schedule) rememberSchedule(pre.schedule,jstDate(),venue);
              selectedDate = /^([0-9]{8})\s/.exec(pre.raceName || "")?.[1] || null;
              updateHeader();
              boats = pre.boats;
              renderBoatInputs();
              showedRoster = true;
              status.textContent = `${selectedVenue.name} ${race}R：出走表を先に表示（展示の取得中）`;
              if (activePredictionPhase() === "pre") void runPredict(null, true, {key:JSON.stringify(env), data:pre.previewPrediction});
            }
          } catch {
            if (!current()) return;
          }
        }
        const res = await fetch(automatic ? '/api/race/current' : '/api/fetch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(automatic ? { venue, race } : { url, venue, race }),
          signal: controller.signal
        });
        const data = await readJsonResponse(res);
        if (!current()) return;
        if (!res.ok) {
          status.textContent = `${selectedVenue.name} ${race}R：${data.error || '取得に失敗しました'}`;
          if (automatic) { if (!showedRoster || activePredictionPhase() === 'post') clearPrediction('レースデータ未取得'); void loadRaceSchedule(); }
          return;
        }
        selectedDate = /^([0-9]{8})\s/.exec(data.raceName || "")?.[1] || null;
        if (selectedDate && data.schedule) rememberSchedule(data.schedule,selectedDate,venue);
        updateHeader();
        paintRaceSchedule();
        boats = data.boats;
        renderBoatInputs();
        document.getElementById('refreshRaceBtn').classList.add('hidden');
        const day = /^([0-9]{8})\s/.exec(data.raceName || '')?.[1];
        const identity = day ? {day, venue, race, venueName:selectedVenue.name} : null;
        if (identity && boats.length === 6) {
          void putSnapshot({ key: [identity.day, identity.venue, identity.race].join(':'), day: identity.day, venue, race, venueName: selectedVenue.name, raceName: data.raceName, source: data.source, missing: !!data.missing, boats, savedAt: new Date().toISOString() }).catch(() => {});
        }
        await runPredict(identity);
        if (current()) status.textContent = data.missing
          ? `${data.raceName}：確認できた項目のみ反映。空欄は未取得です。`
          : `${data.raceName}：6艇分を反映しました（${data.source}）。`;
        if (current() && (!automatic || !completeSchedule(getScheduledTimes(selectedDate || jstDate(),venue)))) void loadRaceSchedule();
      } catch (err) {
        if (current()) {
          if (automatic) void loadRaceSchedule();
          status.textContent = `${selectedVenue.name} ${race}R：通信エラーが発生しました。`;
          if (automatic && (!showedRoster || activePredictionPhase() === 'post')) clearPrediction('レースデータ未取得');
        }
      } finally {
        if (sourceController === controller) sourceController = null;
      }
    }

    document.getElementById('fetchBtn').addEventListener('click', () => fetchRace());

    document.getElementById('refreshRaceBtn').addEventListener('click', () => {
      document.getElementById('refreshRaceBtn').classList.add('hidden');
      fetchRace(true);
    });

    document.getElementById('parseBtn').addEventListener('click', async () => {
      const text = document.getElementById('pasteText').value.trim();
      if (!text) return;
      invalidateRaceRequests();
      historyStatus.textContent = '';
      const id = fetchAttempt;
      const res = await fetch('/api/parse', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text })
      });
      const data = await res.json();
      if (id === fetchAttempt && res.ok && data.boats) {
        document.getElementById('fetchStatus').classList.add('hidden');
        boats = data.boats;
        renderBoatInputs();
        await runPredict();
      }
    });

    document.getElementById('predictBtn').addEventListener('click', () => runPredict());

    function switchPredictionPhase(phase) {
      if (phase === activePredictionPhase()) return;
      predictionPhase = phase;
      historyStatus.textContent = '';
      clearPrediction('確認中…');
      return runPredict();
    }

    document.getElementById('phasePre').addEventListener('click', () => switchPredictionPhase('pre'));
    document.getElementById('phasePost').addEventListener('click', () => switchPredictionPhase('post'));
    document.getElementById('prePointCount').addEventListener('change', () => {
      const result = individualResult;
      if (activePredictionPhase() === 'pre' && result?.phase === 'pre' && result.id === predictAttempt) {
        const top = drawIndividualCombos(result.combos, 'pre',result.identity);
        if (selectedDate) void drawTriple({day:selectedDate,venue:selectedVenue.code,race:selectedRace},top,true);
      }
    });

    const allBtn = document.getElementById('allRaceBtn');
    const preBatchBtn = document.getElementById('allPreRaceBtn');
    const nextPreBtn = document.getElementById('nextPreRaceBtn');
    const preBatchCount = document.getElementById('batchPrePointCount');
    const retryBtn = document.getElementById('retryRaceBtn');
    const allStatus = document.getElementById('allRaceStatus');
    const allResults = document.getElementById('allRaceResults');
    let batch = null;
    let batchRunning = false;
    const batchCache = new Map();
    const batchKey = (day, phase) => day + ':' + phase;
    const batchStorageKey = (day, phase) => 'kyotei-cloud-batch-ready-v1:' + batchKey(day, phase);

    function validBatchCombos(combos, phase) {
      return Array.isArray(combos) && combos.length === (phase === 'pre' ? 12 : 6) &&
        new Set(combos.map(c => c?.key)).size === combos.length &&
        combos.every(c => c && /^[1-6]-[1-6]-[1-6]$/.test(c.key) &&
          new Set(c.key.split('-')).size === 3 && Number.isFinite(c.prob) && c.prob >= 0 && c.prob <= 100);
    }

    function saveBatchReady(state) {
      const ready = state.rows.filter(row => row.status === 'ready' && validBatchCombos(row.combos,state.phase))
        .map(row => ({venue:row.venue,race:row.race,combos:row.combos}));
      try { localStorage.setItem(batchStorageKey(state.day,state.phase), JSON.stringify(ready)); } catch {}
    }

    async function restoreBatchReady(state) {
      const records = new Map();
      const set = row => {
        if (row && validBatchCombos(row.combos,state.phase)) records.set(row.venue + ':' + row.race, row.combos);
      };
      try {
        const cached = JSON.parse(localStorage.getItem(batchStorageKey(state.day,state.phase)) || '[]');
        if (Array.isArray(cached)) cached.forEach(set);
      } catch {}
      if (state.phase === 'pre') {
        // Query this date and phase once, rather than sending a prediction request for every saved race.
        if (cloudHistoryEnabled) {
          const saved = await cloudRead('day=' + encodeURIComponent(state.day) + '&phase=pre');
          saved.filter(row => row.day === state.day && row.phase === 'pre').forEach(set);
        }
        try {
          const local = await readPredictions(Number.MAX_SAFE_INTEGER);
          local.filter(row => row.day === state.day && row.phase === 'pre' &&
            (!cloudHistoryEnabled || records.has(row.venue + ':' + row.race))).forEach(set);
        } catch {}
      }
      for (const row of state.rows) {
        const combos = records.get(row.venue + ':' + row.race);
        if (combos && row.status !== 'ready') {
          row.status = 'ready';
          row.combos = combos;
          drawBatchRow(row,state.phase);
        }
      }
      saveBatchReady(state);
    }

    function batchPointCount(phase) {
      const selected = Number(preBatchCount.value);
      return phase === 'pre' ? ([4, 6, 8, 10, 12].includes(selected) ? selected : 10) : 6;
    }

    let importedMap = new Map();
    let importedMapDay = null;

    async function loadImported(dayKey) {
      if (importedMapDay!==dayKey) {importedMap=importedDayCache.get(dayKey)||new Map();importedMapDay=dayKey;}
      const iso = dayKey.slice(0, 4) + '-' + dayKey.slice(4, 6) + '-' + dayKey.slice(6, 8);
      try {
        const res = await fetch('/api/imported?date=' + iso, { cache: 'no-store' });
        if (!res.ok) return;
        const data = await res.json();
        const map = new Map();
        for (const r of data.omega?.races || []) {
          const k = r.jcd + '-' + r.raceNo;
          map.set(k, { ...(map.get(k) || {}), omega: r });
        }
        for (const r of data.miyuki?.races || []) {
          const k = r.jcd + '-' + r.raceNo;
          map.set(k, { ...(map.get(k) || {}), miyuki: r });
        }
        if (data.date!==iso) return;
        importedDayCache.set(dayKey,map);
        if (importedMapDay!==dayKey) return;
        importedMap = map;
        if (batch?.day===dayKey) batch.rows.forEach(row => drawCombined(row));
      } catch {}
    }

    function drawCombined(row) {
      if (!row.comboLine) return;
      row.comboLine.replaceChildren();
      if (batch?.phase !== 'pre' || row.status !== 'ready' || importedMapDay !== batch.day) return;
      const entry = importedMap.get(row.venue + '-' + row.race);
      if (!entry?.omega && !entry?.miyuki) return;
      const merged = mergeTripleSets(row.combos.slice(0,batchPointCount("pre")).map(c => c.key), entry.miyuki?.tickets || [],
        [...(entry.omega?.main || []), ...(entry.omega?.osae || [])]);
      fillTripleBox(row.comboLine, merged, !entry.omega,{day:batch.day,venue:row.venue,race:row.race});
    }

    function drawBatchRow(row, phase) {
      row.line.textContent = row.race+'R：';
      if(row.status==='ready') {
        const identity={day:batch.day,venue:row.venue,race:row.race};
        row.combos.slice(0,batchPointCount(phase)).forEach((c,i)=>{
          if(i)row.line.appendChild(document.createTextNode('、'));
          const chip=document.createElement('span');
          chip.className='batch-ticket';
          chip.textContent=c.key+' ('+c.prob+'%)';
          tagTicket(chip,identity,c.key);
          row.line.appendChild(chip);
        });
        paintWinningTickets(row.line);
      } else row.line.textContent+=row.reason;
      drawCombined(row);
      if(phase==='pre')drawBatchOverlap(row);
    }

    function prepareBatch(schedule, phase) {
      allResults.replaceChildren();
      const rows = [];
      const groups = [];
      for (const venue of schedule.venues) {
        const group = document.createElement('details');
        group.className = 'border border-sky-100 rounded-lg p-2 text-xs';
        const title = document.createElement('summary');
        title.textContent = venue.name;
        group.appendChild(title);
        for (let race = 1; race <= 12; race++) {
          const line = document.createElement('div');
          line.className = 'py-1 border-t border-slate-100';
          line.textContent = race + 'R：確認待ち';
          group.appendChild(line);
          const comboLine = document.createElement('div');
          comboLine.className = 'py-1 pl-2 text-[11px] text-slate-700';
          group.appendChild(comboLine);
          let overlapLine=null;
          if(phase==='pre'){
            overlapLine=document.createElement('div');
            overlapLine.className='pl-2 text-[11px] font-bold text-slate-600';
            overlapLine.textContent='展示前 総合期待度 未確認（参考・Cloud10点固定）';
            group.appendChild(overlapLine);
          }
          rows.push({ venue: venue.code, race, status: 'pending', line, comboLine, overlapLine });
        }
        allResults.appendChild(group);
        groups.push(group);
      }
      return { day: schedule.day, phase, rows, groups };
    }

    async function readJsonResponse(res) {
      const text = await res.text();
      try {
        return JSON.parse(text);
      } catch {
        throw new Error('サーバーから応答がありませんでした');
      }
    }

    function nextJstDay() {
      const today = jstDate();
      const date = new Date(Date.UTC(Number(today.slice(0,4)),Number(today.slice(4,6))-1,Number(today.slice(6,8))+1));
      return date.toISOString().slice(0,10).replaceAll('-','');
    }

    async function runBatch(retryOnly = false, phase = "post", targetDay = null) {
      if (batchRunning) return;
      batchRunning = true;
      allBtn.disabled = preBatchBtn.disabled = nextPreBtn.disabled = retryBtn.disabled = true;
      retryBtn.classList.add('hidden');
      try {
        if (!retryOnly) {
          const day = targetDay || jstDate();
          const key = batchKey(day,phase);
          const previous = batchCache.get(key);
          if (previous) {
            batch = previous;
            allResults.replaceChildren(...batch.groups);
            batch.rows.forEach(row => { if(row.status === 'ready') drawBatchRow(row,batch.phase); });
          } else {
            allStatus.textContent = '公式の開催一覧を確認中…';
            const res = await fetch('/api/today' + (targetDay ? '?day='+encodeURIComponent(targetDay) : ''), { cache: 'no-store' });
            const data = await readJsonResponse(res);
            if (!res.ok) throw new Error(data.error);
            if (data.day !== day) throw new Error('日付が変わりました。再度押してください。');
            batch = prepareBatch(data, phase);
            batchCache.set(key,batch);
          }
        }
        if (!batch) return;
        if (batch.day !== jstDate() && !(batch.phase==='pre' && batch.day===nextJstDay())) {
          throw new Error('日付が変わりました。本日または明日の一括ボタンを押してください。');
        }
        // Keep the completed rows visible, including after switching phase or reloading.
        allStatus.textContent = '保存済み予想を確認中…';
        if (!batch.restored) {
          await restoreBatchReady(batch);
          batch.restored = true;
        }
        await loadImported(batch.day);
        const queue = batch.rows.filter(row => row.status !== 'ready');
        const count = () => batch.rows.filter(row => row.status === 'ready').length;
        for (const [i, row] of queue.entries()) {
          allStatus.textContent = batch.day + (batch.phase === 'pre' ? ' 展示前：' : '：') + '未取得分 ' + (i + 1) + '/' + queue.length + '件を確認中（予想 ' + count() + '/' + batch.rows.length + '件）';
          try {
            const res = await fetch('/api/today/predict', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ day: batch.day, venue: row.venue, race: row.race,
                ...(batch.phase === 'pre' ? { phase: 'pre' } : {}) })
            });
            const data = await readJsonResponse(res);
            if (res.status === 409) throw Object.assign(new Error(data.error), { dayChanged: true });
            if (!res.ok) throw new Error(data.error || '取得できませんでした');
            if (data.status === 'ready' && !validBatchCombos(data.combos,batch.phase)) throw new Error('予想データ不足');
            row.status = data.status;
            row.combos = data.status === 'ready' ? data.combos : [];
            row.reason = data.reason;
            if (data.status==='ready' && batch.phase==='pre') {
              if (!data.record || (cloudHistoryEnabled && !data.saved)) throw new Error('クラウド保存未確認');
              const record = data.record;
              try {
                const existing = await getFirstPrediction(record.key);
                if (!existing) await addFirstPrediction(record);
                else if (existing.combos?.length===12 &&
                         JSON.stringify(existing.combos.map(c=>c.key))!==JSON.stringify(record.combos.map(c=>c.key))) {
                  row.combos = existing.combos; // existing browser initial picks remain authoritative here
                }
              } catch {} // durable server record is already confirmed
            }
            drawBatchRow(row, batch.phase);
            if (row.status === 'ready') saveBatchReady(batch);
          } catch (err) {
            if (err.dayChanged) throw err;
            row.status = 'error';
            row.line.textContent = row.race + 'R：未取得（' + (err.message || '通信エラー') + '）';
          }
        }
        const waiting = batch.rows.filter(row => row.status === 'waiting').length;
        const errors = batch.rows.filter(row => row.status === 'error').length;
        allStatus.textContent = batch.day + (batch.phase === 'pre' ? ' 展示前：予想 ' : '：予想 ') + count() + '/' + batch.rows.length + (batch.phase==='pre' && cloudHistoryEnabled ? '件保存済み' : '件') + '、データ不足 ' + waiting + '件、取得失敗 ' + errors + '件';
      } catch (err) {
        allStatus.textContent = err.message || '開催一覧を取得できませんでした。';
      } finally {
        batchRunning = false;
        allBtn.disabled = preBatchBtn.disabled = nextPreBtn.disabled = retryBtn.disabled = false;
        if (batch?.rows.some(row => row.status !== 'ready')) retryBtn.classList.remove('hidden');
        if (batch?.day===jstDate()) void loadRaceHitBadges(batch.day,true);
      }
    }

    allBtn.addEventListener('click', () => runBatch());
    preBatchBtn.addEventListener('click', () => runBatch(false, 'pre'));
    nextPreBtn.addEventListener('click', () => runBatch(false, 'pre', nextJstDay()));
    preBatchCount.addEventListener('change', () => {
      if (batch?.phase === 'pre') {
        batch.rows.filter(row => row.status === 'ready').forEach(row => drawBatchRow(row, 'pre'));
      }
    });
    retryBtn.addEventListener('click', () => runBatch(true));

    renderVenueGrid();
    void loadVenueDay();
    setTimeout(refreshVenueHitCounts,1000);
    setInterval(() => {
      refreshVenueHitCounts();
      const day=jstDate();
      if (omuraChangedDay(day,'24') && (venueListVisible() || (selectedVenue?.code==='24' && (selectedDate||day)===day))) {
        void getVenueDeadlines(day,'24').then(info=>{
          if (venueListVisible()) paintVenueDeadline('24',info);
          else if (selectedVenue?.code==='24' && (selectedDate||day)===day) paintRaceSchedule();
        });
      }
      if (!venueListVisible() || venueDay?.day !== day) return;
      for (const code of venueDay.codes) paintVenueDeadline(code,getScheduledTimes(venueDay.day,code));
    }, 30000);
    void loadImported(jstDate());
    void syncExistingHistory();
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)
