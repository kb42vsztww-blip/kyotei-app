import math
import re
import time
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup
from flask import Flask, jsonify, render_template_string, request

app = Flask(__name__)

# Simple in-memory cache to avoid hammering target sites (5 minutes TTL)
_FETCH_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 300
REQUEST_TIMEOUT = 10

GRADE_BONUS = {"A1": 1.0, "A2": 0.72, "B1": 0.42, "B2": 0.15}
DEFAULT_WEIGHTS = {"course": 30, "winRate": 25, "motor": 18, "exTime": 15, "st": 12}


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
    boats: List[Dict[str, Any]], env: Dict[str, Any], weights: Dict[str, Any]
) -> Dict[str, Any]:
    w = {k: float(weights.get(k, DEFAULT_WEIGHTS[k]) or 0) for k in DEFAULT_WEIGHTS}
    total_w = max(1.0, sum(w.values()))

    ex_times = [float(b.get("exTime", 6.8) or 6.8) for b in boats]
    min_ex = min(ex_times) if ex_times else 6.75
    max_ex = max(ex_times) if ex_times else 6.85
    ex_range = max(0.05, max_ex - min_ex)

    scored = []
    for b in boats:
        bid = int(b["id"])
        win_rate = float(b.get("winRate", 5.0) or 5.0)
        motor = float(b.get("motor", 35.0) or 35.0)
        ex_time = float(b.get("exTime", 6.8) or 6.8)
        st = float(b.get("st", 0.17) or 0.17)
        grade = str(b.get("grade", "B1")).upper()
        is_f = bool(b.get("f", False))

        course_score = get_course_base(bid, env)
        win_norm = max(0.0, min(1.0, (win_rate - 3.0) / 5.5))
        grade_norm = GRADE_BONUS.get(grade, 0.42)
        win_combined = win_norm * 0.78 + grade_norm * 0.22
        motor_norm = max(0.0, min(1.0, (motor - 20.0) / 38.0))
        ex_norm = max(0.0, min(1.0, (max_ex - ex_time) / ex_range))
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
        if ex_time == min_ex:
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

    # Trifecta combos (Plackett-Luce approximation)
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
    """Heuristic parser for pasted or fetched race-card text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    boats: List[Dict[str, Any]] = []

    for i in range(1, 7):
        boats.append(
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
        )

    # Try line-by-line extraction looking for boat numbers 1..6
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
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/predict", methods=["POST"])
def api_predict():
    payload = request.get_json(silent=True) or {}
    boats = payload.get("boats", [])
    env = payload.get("env", {})
    weights = payload.get("weights", DEFAULT_WEIGHTS)
    if len(boats) != 6:
        return jsonify({"error": "6艇分のデータが必要です"}), 400
    return jsonify(score_boats(boats, env, weights))


@app.route("/api/fetch", methods=["POST"])
def api_fetch():
    """
    指定URLから出走表テキストを取得して数値を抽出します。
    ※ 対象サイトの利用規約・robots.txtをご確認のうえ、過度なアクセスは避けてください。
    ※ サイト側の構造変更やアクセス制限がある場合は、手入力またはテキスト貼付をご利用ください。
    """
    payload = request.get_json(silent=True) or {}
    url = str(payload.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        return jsonify({"error": "有効な http(s) URL を入力してください"}), 400

    now = time.time()
    cached = _FETCH_CACHE.get(url)
    if cached and now - cached["ts"] < CACHE_TTL_SECONDS:
        return jsonify({**cached["data"], "cached": True})

    headers = {
        "User-Agent": "KyoteiYosouLab/1.0 (+personal-use; respect-rate-limit)"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
    except requests.RequestException as exc:
        return (
            jsonify(
                {
                    "error": f"ページを取得できませんでした（サイト側の制限またはURL誤りの可能性があります）: {exc}"
                }
            ),
            502,
        )

    soup = BeautifulSoup(resp.text, "html.parser")
    # Remove scripts/styles before text extraction
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text("\n")
    boats = parse_boats_from_text(text)

    title = soup.title.string.strip() if soup.title and soup.title.string else "取得レース"
    data = {
        "raceName": title[:40],
        "boats": boats,
        "note": "自動抽出の結果です。対象サイトの表構造により数値がずれる場合があるため、確認・微調整してください。",
    }
    _FETCH_CACHE[url] = {"ts": now, "data": data}
    return jsonify({**data, "cached": False})


@app.route("/api/parse", methods=["POST"])
def api_parse():
    payload = request.get_json(silent=True) or {}
    text = str(payload.get("text", "")).strip()
    if not text:
        return jsonify({"error": "テキストが空です"}), 400
    boats = parse_boats_from_text(text)
    return jsonify({"boats": boats})


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False)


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
    body { font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Noto Sans JP", sans-serif; background: #f1f5f9; color: #0f172a; }
    .boat-1 { background: #fff; color: #0f172a; border: 2px solid #cbd5e1; }
    .boat-2 { background: #1e293b; color: #fff; border: 2px solid #0f172a; }
    .boat-3 { background: #dc2626; color: #fff; border: 2px solid #b91c1c; }
    .boat-4 { background: #2563eb; color: #fff; border: 2px solid #1d4ed8; }
    .boat-5 { background: #facc15; color: #0f172a; border: 2px solid #eab308; }
    .boat-6 { background: #16a34a; color: #fff; border: 2px solid #15803d; }
  </style>
</head>
<body class="min-h-screen pb-16">
  <header class="bg-gradient-to-r from-sky-900 to-cyan-900 text-white px-4 py-3 sticky top-0 z-20 shadow">
    <div class="max-w-xl mx-auto flex items-center justify-between">
      <div>
        <h1 class="text-base font-extrabold">競艇予想ラボ Cloud</h1>
        <p class="text-[11px] text-cyan-200">iPhone対応・URL自動取得＆スコア分析</p>
      </div>
      <span class="text-[10px] font-bold px-2 py-1 rounded-full bg-white/15">Flask API</span>
    </div>
  </header>

  <main class="max-w-xl mx-auto px-4 pt-4 space-y-4">
    <!-- URL Fetch Card -->
    <section class="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm space-y-2.5">
      <h2 class="text-sm font-extrabold">1. レースURLから自動取得</h2>
      <p class="text-[11px] text-slate-500">
        レースページのURLを貼り付けて取得できます（※サイト側の利用規約・構造変更にご注意ください）。
      </p>
      <div class="flex gap-2">
        <input id="raceUrlInput" type="url" placeholder="https://..." class="flex-1 rounded-xl border border-slate-300 px-3 py-2 text-xs bg-slate-50 focus:outline-none focus:ring-2 focus:ring-sky-500" />
        <button id="fetchBtn" class="px-4 py-2 rounded-xl bg-sky-600 text-white text-xs font-bold whitespace-nowrap active:scale-95 transition">
          自動取得
        </button>
      </div>
      <div id="fetchStatus" class="text-[11px] text-slate-500 hidden"></div>
    </section>

    <!-- Text Paste Fallback Card -->
    <section class="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm space-y-2">
      <h2 class="text-sm font-extrabold">またはテキスト貼付で自動入力</h2>
      <textarea id="pasteText" rows="3" placeholder="出走表をコピーして貼り付け..." class="w-full rounded-xl border border-slate-300 p-2.5 text-xs bg-slate-50 focus:outline-none focus:ring-2 focus:ring-sky-500"></textarea>
      <button id="parseBtn" class="w-full py-2 rounded-xl bg-slate-900 text-white text-xs font-bold active:scale-95 transition">
        貼り付けた内容から数値を抽出
      </button>
    </section>

    <!-- Condition & Run -->
    <section class="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm space-y-3">
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-extrabold">2. 出走表＆水面条件</h2>
        <button id="predictBtn" class="px-4 py-1.5 rounded-lg bg-emerald-600 text-white text-xs font-bold">
          予想を更新
        </button>
      </div>
      <div class="grid grid-cols-3 gap-2 text-xs">
        <select id="venueType" class="rounded-lg border border-slate-300 p-2 bg-slate-50">
          <option value="in_strong">イン強め</option>
          <option value="standard" selected>標準</option>
          <option value="rough">荒れやすい</option>
        </select>
        <select id="windDir" class="rounded-lg border border-slate-300 p-2 bg-slate-50">
          <option value="calm">無風</option>
          <option value="tail">追い風</option>
          <option value="head">向かい風</option>
          <option value="cross">横風</option>
        </select>
        <input id="windSpeed" type="number" min="0" max="10" value="2" class="rounded-lg border border-slate-300 p-2 bg-slate-50 text-right" placeholder="風速m" />
      </div>
      <div id="boatInputs" class="space-y-2"></div>
    </section>

    <!-- Prediction Output -->
    <section class="bg-white rounded-2xl border border-slate-200 p-4 shadow-sm space-y-3">
      <div class="flex items-center justify-between">
        <h2 class="text-sm font-extrabold">3. 予想結果</h2>
        <span id="styleBadge" class="text-xs font-bold px-2.5 py-1 rounded-full bg-slate-900 text-white">--</span>
      </div>
      <div id="rankingOutput" class="space-y-2"></div>
      <div class="pt-2 border-t border-slate-100">
        <div class="text-[11px] font-bold text-slate-500 mb-1.5">おすすめ3連単（上位6点）</div>
        <div id="combosOutput" class="grid grid-cols-2 gap-2"></div>
      </div>
    </section>
  </main>

  <script>
    let boats = [
      { id: 1, label: '1号艇', grade: 'A1', winRate: 7.20, motor: 45.0, st: 0.13, exTime: 6.71, f: false },
      { id: 2, label: '2号艇', grade: 'A2', winRate: 5.90, motor: 38.0, st: 0.15, exTime: 6.76, f: false },
      { id: 3, label: '3号艇', grade: 'A2', winRate: 6.10, motor: 36.0, st: 0.16, exTime: 6.75, f: false },
      { id: 4, label: '4号艇', grade: 'B1', winRate: 5.20, motor: 33.0, st: 0.17, exTime: 6.79, f: false },
      { id: 5, label: '5号艇', grade: 'B1', winRate: 4.90, motor: 34.0, st: 0.18, exTime: 6.80, f: false },
      { id: 6, label: '6号艇', grade: 'B2', winRate: 4.00, motor: 30.0, st: 0.20, exTime: 6.84, f: false }
    ];

    function renderBoatInputs() {
      const wrap = document.getElementById('boatInputs');
      wrap.innerHTML = boats.map(b => `
        <div class="grid grid-cols-12 gap-1.5 items-center text-xs bg-slate-50 p-2 rounded-xl border border-slate-100">
          <div class="col-span-2 flex items-center gap-1">
            <span class="w-6 h-6 rounded flex items-center justify-center font-extrabold boat-${b.id}">${b.id}</span>
            <select data-id="${b.id}" data-f="grade" class="bi border border-slate-200 rounded px-1 py-1 text-[10px] font-bold bg-white">
              ${['A1','A2','B1','B2'].map(g => `<option ${b.grade===g?'selected':''}>${g}</option>`).join('')}
            </select>
          </div>
          <input data-id="${b.id}" data-f="winRate" type="number" step="0.01" value="${b.winRate}" class="bi col-span-2 border border-slate-200 rounded px-1.5 py-1 text-right bg-white" title="勝率" />
          <input data-id="${b.id}" data-f="motor" type="number" step="0.1" value="${b.motor}" class="bi col-span-2 border border-slate-200 rounded px-1.5 py-1 text-right bg-white" title="モーター%" />
          <input data-id="${b.id}" data-f="st" type="number" step="0.01" value="${b.st}" class="bi col-span-2 border border-slate-200 rounded px-1.5 py-1 text-right bg-white" title="ST" />
          <input data-id="${b.id}" data-f="exTime" type="number" step="0.01" value="${b.exTime}" class="bi col-span-3 border border-slate-200 rounded px-1.5 py-1 text-right bg-white" title="展示" />
          <label class="col-span-1 text-center text-[10px] font-bold">
            <input data-id="${b.id}" data-f="f" type="checkbox" ${b.f?'checked':''} class="bi accent-rose-600" />F
          </label>
        </div>
      `).join('');
      wrap.querySelectorAll('.bi').forEach(el => {
        el.addEventListener('change', e => {
          const b = boats.find(x => x.id === Number(e.target.dataset.id));
          const f = e.target.dataset.f;
          if (!b) return;
          if (e.target.type === 'checkbox') b[f] = e.target.checked;
          else if (e.target.type === 'number') b[f] = Number(e.target.value) || 0;
          else b[f] = e.target.value;
        });
      });
    }

    async function runPredict() {
      const env = {
        venueType: document.getElementById('venueType').value,
        windDir: document.getElementById('windDir').value,
        windSpeed: Number(document.getElementById('windSpeed').value) || 0,
        waveHeight: 1
      };
      const res = await fetch('/api/predict', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ boats, env })
      });
      const data = await res.json();
      if (data.error) return;
      document.getElementById('styleBadge').textContent = data.likelyStyle;
      document.getElementById('rankingOutput').innerHTML = data.ranked.map(b => `
        <div class="flex items-center justify-between p-2 rounded-xl border border-slate-100 bg-slate-50">
          <div class="flex items-center gap-2">
            <span class="w-5 text-center font-extrabold text-sky-700">${b.mark || '-'}</span>
            <span class="w-7 h-7 rounded-lg flex items-center justify-center font-extrabold boat-${b.id}">${b.id}</span>
            <div class="text-xs">
              <div class="font-bold">${b.grade} / ${b.tags.join('・')}</div>
              <div class="text-[10px] text-slate-500">勝率${b.winRate} 機${b.motor}% ST${b.st} 展示${b.exTime}</div>
            </div>
          </div>
          <div class="text-right">
            <div class="font-extrabold text-sm">${b.score}点</div>
            <div class="text-[10px] text-sky-700 font-semibold">${b.winProb}%</div>
          </div>
        </div>
      `).join('');
      document.getElementById('combosOutput').innerHTML = data.combos.slice(0, 6).map(c => `
        <div class="flex items-center justify-between px-3 py-2 rounded-lg border border-slate-200 bg-white text-xs font-bold">
          <span>${c.key}</span>
          <span class="text-sky-700">${c.prob}%</span>
        </div>
      `).join('');
    }

    document.getElementById('fetchBtn').addEventListener('click', async () => {
      const url = document.getElementById('raceUrlInput').value.trim();
      const status = document.getElementById('fetchStatus');
      status.classList.remove('hidden');
      status.textContent = '取得中...';
      try {
        const res = await fetch('/api/fetch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url })
        });
        const data = await res.json();
        if (!res.ok) {
          status.textContent = data.error || '取得に失敗しました';
          return;
        }
        boats = data.boats;
        renderBoatInputs();
        await runPredict();
        status.textContent = `${data.raceName} を反映しました。数値にズレがないか確認してください。`;
      } catch (err) {
        status.textContent = '通信エラーが発生しました';
      }
    });

    document.getElementById('parseBtn').addEventListener('click', async () => {
      const text = document.getElementById('pasteText').value.trim();
      if (!text) return;
      const res = await fetch('/api/parse', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text })
      });
      const data = await res.json();
      if (res.ok && data.boats) {
        boats = data.boats;
        renderBoatInputs();
        await runPredict();
      }
    });

    document.getElementById('predictBtn').addEventListener('click', runPredict);

    renderBoatInputs();
    runPredict();
  </script>
</body>
</html>
"""
