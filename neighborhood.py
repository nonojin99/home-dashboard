"""단지 주변 생활 정보 수집 → Supabase complex_nbhd.

- 학교: 학교알리미 학교기본정보(apiType=0)의 좌표로 단지별 가장 가까운 초·중·고와 직선거리
- 상권: 소상공인 상가(상권)정보 반경 500m 상가를 업종별로 센다 (단지당 30일마다 갱신, 하루 최대 STORE_PER_RUN개)
단지 좌표는 지도에서 카카오로 한 번 찾아 저장해 둔 complex_geo를 쓴다.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import build
import ingest

DK = os.environ.get("DATA_GO_KR_API_KEY", "")
SK = os.environ.get("SCHOOLINFO_API_KEY", "")
TOKEN = os.environ.get("TRADE_INGEST_TOKEN", "")
STORE_PER_RUN = int(os.environ.get("STORE_PER_RUN", "250"))
STORE_SECONDS = int(os.environ.get("STORE_SECONDS", "480"))  # 상가 수집은 최대 8분: 페이지 배포가 늦어지지 않게
RADIUS = 500
SI_URL = "https://www.schoolinfo.go.kr/openApi.do"
SEMAS_URL = "https://apis.data.go.kr/B553077/api/open/sdsc2/storeListInRadius"
KIND = {"02": "초", "03": "중", "04": "고"}


def get_json(url, params, tries=3):
    q = urllib.parse.urlencode(params)
    for i in range(tries):
        try:
            with urllib.request.urlopen(f"{url}?{q}", timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def rpc(name, body):
    req = urllib.request.Request(f"{ingest.SB_URL}/rest/v1/rpc/{name}", data=json.dumps(body).encode(),
                                 headers={"apikey": ingest.SB_KEY, "Authorization": f"Bearer {ingest.SB_KEY}",
                                          "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8") or "null")


def dist_m(a_lat, a_lng, b_lat, b_lng):
    r = 6371000
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def fetch_schools():
    """대시보드 지역(시·구 코드)의 초·중·고. 학교알리미는 옛 시 코드(예: 화성 41590)를 쓰는 경우가 있어 후보를 차례로 시도."""
    codes = sorted({c for a in build.AREAS for c in build.as_codes(a[2])})
    tried, schools = set(), {}
    for code in codes:
        cands = [code, code[:4] + "0"] + (["41590"] if code.startswith("4159") else [])
        for sgg in cands:
            if sgg in tried:
                break
            got = 0
            for kind in KIND:
                try:
                    d = get_json(SI_URL, {"apiKey": SK, "apiType": "0", "sidoCode": sgg[:2], "sggCode": sgg, "schulKndCode": kind})
                except Exception as e:
                    print(f"  학교 {sgg} {kind} 실패: {e}")
                    continue
                for s in d.get("list") or []:
                    if s.get("CLOSE_YN") == "Y" or not s.get("LTTUD") or not s.get("LGTUD"):
                        continue
                    schools[s["SCHUL_CODE"]] = {"name": s["SCHUL_NM"], "kind": KIND[kind], "lat": float(s["LTTUD"]),
                                                "lng": float(s["LGTUD"]), "fond": s.get("FOND_SC_CODE", "")}
                    got += 1
            tried.add(sgg)
            print(f"학교 {code} → sggCode {sgg}: {got}곳")
            if got:
                break
    return list(schools.values())


def nearest_schools(lat, lng, schools):
    out = {}
    for k in KIND.values():
        best = sorted(((dist_m(lat, lng, s["lat"], s["lng"]), s) for s in schools if s["kind"] == k), key=lambda x: x[0])[:2]
        out[k] = [{"name": s["name"], "m": round(d), "fond": s["fond"]} for d, s in best]
    out["초500"] = sum(1 for s in schools if s["kind"] == "초" and dist_m(lat, lng, s["lat"], s["lng"]) <= 500)
    return out


def classify(items):
    c = {"학원": 0, "병의원": 0, "소아과": 0, "약국": 0, "마트·편의점": 0, "카페": 0, "음식점": 0, "전체": 0}
    for it in items:
        l, m, s = it.get("indsLclsNm", ""), it.get("indsMclsNm", ""), it.get("indsSclsNm", "")
        c["전체"] += 1
        if "학원" in m or "학원" in s or l == "교육":
            c["학원"] += 1
        if "의원" in m or "병원" in m or "의원" in s or "병원" in s:
            c["병의원"] += 1
        if "소아" in s:
            c["소아과"] += 1
        if "약국" in s:
            c["약국"] += 1
        if "슈퍼" in s or "마트" in s or "편의점" in s:
            c["마트·편의점"] += 1
        if "카페" in s or "커피" in s:
            c["카페"] += 1
        if l == "음식":
            c["음식점"] += 1
    return c


def fetch_stores(lat, lng):
    items, page = [], 1
    while page <= 5:
        d = get_json(SEMAS_URL, {"serviceKey": DK, "pageNo": page, "numOfRows": 1000, "radius": RADIUS, "cx": lng, "cy": lat, "type": "json"})
        h = d.get("header", {})
        if h.get("resultCode") not in ("00", None):
            if h.get("resultCode") == "03":  # 데이터 없음
                break
            raise RuntimeError(f"상가정보 오류 {h.get('resultCode')} {h.get('resultMsg')}")
        body = d.get("body") or {}
        got = body.get("items") or []
        items += got
        if len(items) >= int(body.get("totalCount") or 0) or not got:
            break
        page += 1
    return classify(items)


def main():
    if not (SK and TOKEN):
        print("SCHOOLINFO_API_KEY / TRADE_INGEST_TOKEN 이 없어 건너뜁니다.")
        return 0
    targets = rpc("nbhd_targets", {}) or []
    print(f"좌표가 있는 단지 {len(targets)}곳")
    schools = fetch_schools()
    print(f"학교 {len(schools)}곳 (초 {sum(s['kind']=='초' for s in schools)})")
    # 페이지의 '배정 초등학교' 선택 목록용 (build.py가 DATA.schools로 싣는다)
    from pathlib import Path
    Path("schools.json").write_text(json.dumps([{"name": s["name"], "lat": round(s["lat"], 6), "lng": round(s["lng"], 6)}
                                                for s in schools if s["kind"] == "초"], ensure_ascii=False), encoding="utf-8")
    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    stale = [t for t in targets if not t.get("stores_at") or datetime.fromisoformat(t["stores_at"].replace("Z", "+00:00")) < cutoff]
    store_keys = {t["key"] for t in stale[:STORE_PER_RUN]} if DK else set()
    rows, fails, done = [], 0, 0
    started = time.time()
    for t in targets:
        r = {"key": t["key"], "schools": nearest_schools(t["lat"], t["lng"], schools) if schools else None}
        if t["key"] in store_keys and time.time() - started > STORE_SECONDS:
            store_keys = set()
            print(f"상가 수집 시간 {STORE_SECONDS}초를 넘겨 나머지는 다음 회차로 미룹니다")
        if t["key"] in store_keys:
            try:
                r["stores"] = fetch_stores(t["lat"], t["lng"])
                done += 1
            except Exception as e:
                fails += 1
                print(f"  상가 {t['key']} 실패: {e}")
                if fails >= 10:
                    print("상가정보 실패가 많아 이번 회차 상가 수집을 멈춥니다")
                    store_keys = set()
        rows.append(r)
    n = 0
    for i in range(0, len(rows), 100):
        n += rpc("nbhd_put", {"p_token": TOKEN, "p_rows": rows[i:i + 100]}) or 0
    print(f"저장 {n}곳 · 상가 갱신 {done}곳 (남은 미수집 {max(0, len(stale) - done)}곳)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
