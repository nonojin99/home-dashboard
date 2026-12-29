"""관심 매물의 가격 인하/저평가 점수 알림.

필요 Secrets:
- BUYER_LISTINGS_PIN: supabase_listings.sql에 설정한 PIN
- MAIL_USER / MAIL_APP_PASSWORD / MAIL_TO: 기존 메일 설정 재사용

동일한 매물·가격·등급 조합은 listings_alerts_seen.json 캐시에 기록해 반복 발송하지 않는다.
"""
from __future__ import annotations

import html
import re
import json
import os
import sys
import urllib.request
from pathlib import Path

import build
import ingest
import mail

SEEN = Path("listings_alerts_seen.json")


def rpc(name: str, body: dict):
    req = urllib.request.Request(
        f"{ingest.SB_URL}/rest/v1/rpc/{name}",
        data=json.dumps(body).encode(),
        headers={"apikey": ingest.SB_KEY, "Authorization": f"Bearer {ingest.SB_KEY}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def gap(a, b):
    return None if not a or not b else round((a / b - 1) * 100, 1)


def complex_key(c):
    return f"{c.get('sgg_cd')}|{c.get('dong')}|{c.get('jibun')}|{c.get('apt')}"


def attach_buildings(complexes):
    keys = [complex_key(c) for c in complexes]
    if not keys:
        return complexes
    try:
        rows = rpc('building_info_lookup', {'p_keys': keys}) or []
        by = {r.get('complex_key'): r for r in rows}
        for c in complexes:
            c['building'] = by.get(complex_key(c))
            c['building_score'] = (c['building'] or {}).get('quality_score')
    except Exception as e:
        print(f"건축물대장 점수 조회 실패: {e}", file=sys.stderr)
    return complexes


def name_key(s):
    """페이지의 nameKey()와 같은 규칙: 띄어쓰기·기호·'아파트' 꼬리말·숫자 없는 괄호 무시."""
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", lambda m: m.group(0) if re.search(r"\d", m.group(0)) else "", str(s or "").lower())
    s = re.sub(r"아파트$", "", s)
    s = re.sub(r"[\s·.,\-_()\[\]]", "", s)
    return re.sub(r"아파트$", "", s)


def load_aliases():
    try:
        raw = json.loads((Path(__file__).parent / "aliases.json").read_text(encoding="utf-8")).get("aliases", {})
        return {name_key(a): name_key(b) for a, b in raw.items()}
    except Exception as e:
        print(f"aliases.json 읽기 실패: {e}", file=sys.stderr)
        return {}


ALIASES = load_aliases()


AREA_PRESETS = [(83, 86), (55, 65), (72, 78), (95, 105)]


def area_range(x):
    """페이지와 같은 규칙: 면적이 기본 구간 안이면 그 구간, 아니면 ±3㎡."""
    v = float(x.get("area") or 84)
    for lo, hi in AREA_PRESETS:
        if lo <= v <= hi:
            return lo, hi
    a = round(v)
    return a - 3, a + 3


def evaluate(x, complexes):
    k = name_key(x.get("apt"))
    k = ALIASES.get(k, k)
    dong = (x.get("dong") or "").strip()
    keyed = [(name_key(c.get("apt")), c) for c in complexes]
    rows = [c for ck, c in keyed if ck == k and (not dong or c.get("dong") == dong)] or [c for ck, c in keyed if ck == k]
    if not rows and len(k) >= 3:
        rows = [c for ck, c in keyed if (k in ck or ck in k) and (not dong or c.get("dong") == dong)]
    p = int(x.get("price") or 0)
    c = min(rows, key=lambda z: abs((z.get("last_price") or 0) - p)) if rows else None
    fair_gap = gap(p, c.get("med6")) if c else None
    last_gap = gap(p, c.get("last_price")) if c else None
    high_gap = gap(p, c.get("high")) if c else None
    price_score = 50.0
    if fair_gap is not None:
        price_score += max(-25, min(30, -fair_gap * 2.2))
    if last_gap is not None:
        price_score += max(-12, min(15, -last_gap * 1.2))
    if high_gap is not None:
        price_score += max(0, min(10, -high_gap * 0.45))
    price_score = max(0, min(100, round(price_score)))
    building_score = int(c.get('building_score')) if c and c.get('building_score') is not None else None
    score = price_score if building_score is None else round(price_score * 0.70 + building_score * 0.30)
    floor = x.get("floor")
    low_floor = (floor is not None and str(floor) != "" and int(floor) <= 3) or "저층" in (x.get("memo") or "")
    label = ("강한 후보" if score >= 80 else "매수 검토" if score >= 65 else "관찰" if score >= 50 else "비쌈") + (" · 저층" if low_floor else "")
    hist = x.get("history") or []
    first = int(hist[0].get("price") or p) if hist else p
    cut = gap(p, first)
    return {"listing": x, "complex": c, "fair_gap": fair_gap, "last_gap": last_gap, "high_gap": high_gap,
            "price_score": price_score, "building_score": building_score, "score": score, "label": label, "cut": cut}


def is_rent(x):
    """페이지의 isRentListing()과 같은 규칙: 전세·월세 매물은 매매 실거래와 비교하지 않는다."""
    t = f"{x.get('memo') or ''} {x.get('raw') or ''}"
    return bool(re.search(r"(전세|월세)\s*\d", t)) and not re.search(r"(매매\s*\d|세안고|안고|승계)", t)


def watch_fair(c):
    if not c:
        return None
    if c.get("med6") and (c.get("cnt6") or 0) >= 3:
        return int(c["med6"])
    return int(c["last_price"]) if c.get("last_price") else None


def watch_signals(c):
    """페이지의 watchSignals()와 같은 규칙. (키, 설명) 목록."""
    f = watch_fair(c)
    if not c or not f:
        return []
    out = []
    g = gap(c.get("last_price"), f)
    if g is not None and g <= -5:
        out.append(("cheap", f"적정가 {f/10000:.2f}억보다 {abs(g)}% 싼 거래 {int(c['last_price'])/10000:.2f}억"))
    if c.get("chg_prev") is not None and float(c["chg_prev"]) <= -3:
        out.append(("down", f"직전 거래보다 {abs(float(c['chg_prev']))}% 하락"))
    n, p = c.get("cnt30") or 0, c.get("cnt30_prev") or 0
    if n >= 3 and n >= 2 * max(1, p):
        out.append(("hot", f"거래 급증 (30일 {n}건, 직전 {p}건)"))
    if c.get("drop_pct") is not None and float(c["drop_pct"]) <= 0:
        out.append(("high", "신고가 경신 — 가격 상승 중"))
    return out


def main():
    pin = os.environ.get("BUYER_LISTINGS_PIN", "")
    if not pin:
        print("BUYER_LISTINGS_PIN 이 없어 관심 매물 알림을 건너뜁니다.")
        return 0
    try:
        listings = rpc("buyer_listings_list", {"p_pin": pin}) or []
        codes = sorted({c for a in build.AREAS for c in build.as_codes(a[2])})
        by_range = {}  # 매물 면적 ±3㎡ · 최근 24개월 (페이지와 같은 기준)
        for x in listings:
            r = area_range(x)
            if r not in by_range:
                by_range[r] = attach_buildings(rpc("map_complexes", {"p_sgg": codes, "p_dongs": None, "p_area_min": r[0], "p_area_max": r[1],
                                                                     "p_months": 24, "p_limit": 2000}) or [])
    except Exception as e:
        print(f"관심 매물 조회 실패: {e}", file=sys.stderr)
        return 1

    # 관심 단지: 가격 입력 없이 등록. 적정가(6개월 중위가, 거래 적으면 최근가)와 신호를 매번 다시 계산한다.
    watch_hits = []
    for x in [v for v in listings if v.get("source") == "watch"]:
        c = evaluate(x, by_range[area_range(x)])["complex"]
        for sig in watch_signals(c):
            watch_hits.append((x, c, sig))
    listings = [v for v in listings if v.get("source") != "watch"]
    rent = [v for v in listings if is_rent(v)]
    if rent:
        print(f"전세·월세 매물 {len(rent)}건은 매수 후보 비교에서 뺍니다: " + ", ".join(v.get("apt") or "" for v in rent))
    listings = [v for v in listings if not is_rent(v)]
    rows = [evaluate(x, by_range[area_range(x)]) for x in listings]
    # 의미 있는 후보만: 매수 검토 이상 또는 최초가 대비 2%+ 인하
    for r in rows:
        if r["complex"] is None:
            print(f"관심 매물 단지 매칭 실패: {r['listing'].get('apt')} — aliases.json에 실거래 단지명을 추가하세요")
    rows = [r for r in rows if r["score"] >= 65 or (r["cut"] is not None and r["cut"] <= -2)]
    rows.sort(key=lambda r: (r["score"], -(r["fair_gap"] or 999)), reverse=True)
    seen = set(json.loads(SEEN.read_text(encoding="utf-8"))) if SEEN.exists() else set()

    def k(r):
        x = r["listing"]
        return f"{x['id']}|{x['price']}|{r['label']}"

    new = [r for r in rows if k(r) not in seen]
    # 같은 거래(최근 거래일)에 대한 같은 신호는 한 번만 보낸다
    wkey = lambda x, c, sig: f"watch|{x['id']}|{sig[0]}|{c.get('last_date')}"
    watch_new = [(x, c, sig) for x, c, sig in watch_hits if wkey(x, c, sig) not in seen]
    if not new and not watch_new:
        print(f"관심 매물 알림: 새 조건 충족 없음 (현재 {len(rows)}건)")
        return 0

    th = "padding:6px 8px;border-bottom:1px solid #ddd;text-align:right;white-space:nowrap;"
    trs = []
    lines = []
    for r in new[:20]:
        x = r["listing"]
        fair = "—" if r["fair_gap"] is None else f"{r['fair_gap']:+.1f}%"
        cut = "—" if r["cut"] is None else f"{r['cut']:+.1f}%"
        link = f"<a href='{html.escape(x.get('url') or mail.SITE)}'>{html.escape(x['apt'])}</a>"
        trs.append(f"<tr><td style='{th}text-align:left'>{link}</td><td style='{th}'>{x['price']/10000:.2f}억</td>"
                   f"<td style='{th}'>{fair}</td><td style='{th}'>{cut}</td>"
                   f"<td style='{th}'>{'—' if r['building_score'] is None else str(r['building_score'])+'점'}</td>"
                   f"<td style='{th};font-weight:700'>{r['score']} · {r['label']}</td></tr>")
        lines.append(f"{x['apt']} {x['price']/10000:.2f}억 / 기대가 {fair} / 최초가 {cut} / {r['score']} {r['label']}")
    wh = ""
    if watch_new:
        wh = "<h3>관심 단지 확인 필요</h3><ul>" + "".join(
            f"<li><b>{html.escape(x['apt'])}</b> · {html.escape(sig[1])} (최근 거래 {c.get('last_date')})</li>" for x, c, sig in watch_new) + "</ul>"
        lines += [f"[관심 단지] {x['apt']} · {sig[1]} ({c.get('last_date')})" for x, c, sig in watch_new]
    table = ""
    if new:
        table = (f"<h3>관심 매물 매수 후보 {len(new)}건</h3>"
                 f"<table style='border-collapse:collapse;font-size:13px'><tr><th style='{th}text-align:left'>매물</th>"
                 f"<th style='{th}'>호가</th><th style='{th}'>기대가 대비</th><th style='{th}'>최초가 대비</th><th style='{th}'>건물</th><th style='{th}'>점수</th></tr>{''.join(trs)}</table>"
                 "<p style='font-size:12px;color:#6e6e73'>종합 매수점수는 가격 70% + 건물품질 30% 휴리스틱입니다. 동·층·향·수리·권리관계는 별도 확인이 필요합니다.</p>")
    if watch_new:
        wh += "<p style='font-size:12px;color:#6e6e73'>관심 단지 적정가 = 최근 6개월 실거래 중위가(거래 3건 미만이면 최근 실거래가). 적정가보다 5% 이상 싼 거래, 직전 대비 3% 이상 하락, 거래 급증, 신고가 경신 시 알립니다.</p>"
    body = ("<div style='font:14px/1.6 -apple-system,Apple SD Gothic Neo,sans-serif'>" + wh + table +
            f"<p><a href='{mail.SITE}'>대시보드 열기</a></p></div>")
    subject = ("[부동산] " + " · ".join(t for t in [f"관심 단지 신호 {len(watch_new)}건" if watch_new else "",
                                                 f"관심 매물 후보 {len(new)}건" if new else ""] if t))
    rc = mail.send(subject, "\n".join(lines), body)
    if rc == 0:
        SEEN.write_text(json.dumps(sorted(seen | {k(r) for r in new} | {wkey(x, c, sig) for x, c, sig in watch_new}), ensure_ascii=False), encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(main())
