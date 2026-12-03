"""지역별 요약 신호·금리 문구·신고가 대비 하락 단지. 사이트 탭과 메일이 함께 쓴다."""
import json
import math
import sys
import urllib.request
from pathlib import Path

PER_DAY = 120  # ingest.py BACKFILL_PER_RUN 과 같아야 한다
SB_URL = "https://fpjgjwazqpfiffnsgume.supabase.co"
SB_KEY = open(Path(__file__).with_name("ingest.py")).read().split('SB_KEY = "')[1].split('"')[0]


def pct(a, b):
    return None if a is None or not b else round((a - b) / b * 100, 1)


def signal(price3m, trades_vs_avg):
    if price3m is None or trades_vs_avg is None:
        return "자료 부족"
    p = 1 if price3m > 1 else -1 if price3m < -1 else 0
    t = 1 if trades_vs_avg > 10 else -1 if trades_vs_avg < -10 else 0
    if p < 0 and t < 0:
        return "하락 압력"
    if p > 0 and t > 0:
        return "과열 신호"
    if p > 0 and t <= 0:
        return "상승 피로"
    if p < 0 and t > 0:
        return "저가 매수세"
    return "중립"


def area_rows(data):
    rows = []
    for a in data["areas"]:
        m = a["months"]  # 0=이번 달(부분), 1=지난달, 2.. 이전
        if len(m) < 5:
            continue
        last, prev, three = m[1], m[2], m[4]
        avg = sum(x["trades"] for x in m[2:]) / len(m[2:])
        rows.append(
            {
                "name": a["name"], "group": a["group"],
                "sale": last["sale"], "mom": pct(last["sale"], prev["sale"]), "m3": pct(last["sale"], three["sale"]),
                "trades": last["trades"], "tvs": pct(last["trades"], avg), "ratio": last["ratio"],
                "signal": signal(pct(last["sale"], three["sale"]), pct(last["trades"], avg)),
            }
        )
    return rows


def rate_line(rates):
    if not rates:
        return "금리 자료 없음"
    out = []
    for key, label in (("base", "기준금리"), ("mortgage", "주담대 금리")):
        s = rates.get(key) or []
        if len(s) >= 2:
            out.append(f"{label} {s[-1][1]:.2f}% ({s[-1][0]}, 전월 대비 {s[-1][1] - s[-2][1]:+.2f}%p)")
    return " · ".join(out) or "금리 자료 없음"


def sb_get(path, body=None):
    req = urllib.request.Request(
        f"{SB_URL}/rest/v1/{path}", data=json.dumps(body).encode() if body else None,
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def history(data, now):
    """거래 이력 적재 진행 상황: (가장 오래된 적재 월, 진행률 %, 남은 일수). 실패하면 None들."""
    try:
        req = urllib.request.Request(
            f"{SB_URL}/rest/v1/apt_ingest_log?select=ym&ver=gte.2&order=ym.asc&limit=1",
            headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Prefer": "count=exact"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            first = json.load(r)
            done = int(r.headers.get("Content-Range", "*/0").split("/")[-1])
        ncodes = len({c for a in data["areas"] for c in a["codes"]})
        expected = ncodes * ((now.year - 2019) * 12 + now.month)
        remain = max(0, expected - done)
        return (first[0]["ym"] if first else None), min(100, round(done * 100 / expected)), math.ceil(remain / PER_DAY)
    except Exception as e:
        print("적재 진행 조회 실패:", e, file=sys.stderr)
        return None, None, None


def drops(data, months=3, min_drop=10, limit=15):
    """84㎡·6~9억·2015년 이후에서 단지별 최근 거래가가 신고가 대비 낮은 순."""
    try:
        codes = sorted({c for a in data["areas"] for c in a["codes"]})
        return sb_get("rpc/search_trades", {"p_sgg": codes, "p_min": 60000, "p_max": 90000, "p_build_min": 2015,
                                            "p_months": months, "p_min_drop": min_drop, "p_limit": limit})
    except Exception as e:
        print("신고가 비교 조회 실패:", e, file=sys.stderr)
        return []


def timing(data):
    """매수 타이밍 한 줄 판정. 시·구 전체 지역의 가격 3개월 변화·거래량·신고가 비율·주담대 금리 추이를 점수로 합친다.
    +는 가격이 오르는 쪽(서두를 이유), −는 약세(협상 여지)."""
    whole = [a for a in data["areas"] if not a.get("dongs") and len(a["months"]) >= 5]
    reasons, score = [], 0
    p3 = [pct(a["months"][1]["sale"], a["months"][4]["sale"]) for a in whole]
    p3 = [x for x in p3 if x is not None]
    if p3:
        v = round(sum(p3) / len(p3), 1)
        d = 1 if v > 1 else -1 if v < -1 else 0
        score += d
        reasons.append(f"84㎡ 중위가 3개월 {v:+.1f}% ({'상승' if d > 0 else '하락' if d < 0 else '보합'})")
    tv = []
    for a in whole:
        m = a["months"]
        avg = sum(x["trades"] for x in m[2:]) / len(m[2:])
        if avg:
            tv.append(pct(m[1]["trades"], avg))
    if tv:
        v = round(sum(tv) / len(tv), 1)
        d = 1 if v > 15 else -1 if v < -15 else 0
        score += d
        reasons.append(f"거래량 평소 대비 {v:+.0f}% ({'증가' if d > 0 else '감소' if d < 0 else '평소 수준'})")
    try:
        codes = sorted({c for a in data["areas"] for c in a["codes"]})
        cx = sb_get("rpc/map_complexes", {"p_sgg": codes, "p_dongs": None, "p_area_min": 83, "p_area_max": 86, "p_months": 1, "p_limit": 2000}) or []
        if len(cx) >= 20:
            v = round(sum(1 for c in cx if (c.get("drop_pct") or 0) <= 0) / len(cx) * 100)
            d = 1 if v >= 30 else -1 if v <= 12 else 0
            score += d
            reasons.append(f"최근 1개월 거래 단지 중 신고가 {v}% ({'많음' if d > 0 else '적음' if d < 0 else '보통'})")
    except Exception as e:
        print(f"신고가 비율 조회 실패: {e}")
    s = (data.get("rates") or {}).get("mortgage") or []
    if len(s) >= 4:
        v = round(s[-1][1] - s[-4][1], 2)
        d = 1 if v <= -0.1 else -1 if v >= 0.1 else 0
        score += d
        reasons.append(f"주담대 금리 3개월 {v:+.2f}%p ({'하락 → 매수세 자극' if d > 0 else '상승 → 매수세 위축' if d < 0 else '보합'})")
    if not reasons:
        return None
    if score >= 2:
        verdict, tip = "상승 국면", "가격이 오르는 쪽입니다. 조건에 맞는 매물은 오래 기다리지 말고 빨리 판단하는 편이 유리합니다."
    elif score <= -2:
        verdict, tip = "약세 국면", "서두를 이유가 적습니다. 호가 협상 여지가 크니 급매·가격 인하 매물 위주로 보세요."
    else:
        verdict, tip = "보합 국면", "방향이 뚜렷하지 않습니다. 기대가보다 싼 거래·급매 위주로 골라 보세요."
    return {"score": score, "verdict": verdict, "tip": tip, "reasons": reasons}


def make(data, now):
    since, progress, eta = history(data, now)
    return {"rows": area_rows(data), "rateLine": rate_line(data.get("rates")), "drops": drops(data), "fresh": drops(data, 1, 10, 15),
            "since": since, "progress": progress, "etaDays": eta, "timing": timing(data)}
