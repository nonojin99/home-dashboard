"""1회용 API 응답 구조 확인 (커밋 메시지에 [probe]가 있을 때만 실행). 키 값은 출력하지 않는다."""
import json, os, urllib.parse, urllib.request

def get(url, params):
    q = urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(f"{url}?{q}", timeout=60) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except Exception as e:
        return getattr(e, "code", "ERR"), str(e)[:300]

def show(tag, st, body):
    print(f"\n=== {tag} status={st} len={len(body)}")
    try:
        d = json.loads(body)
    except Exception:
        print(body[:500]); return None
    def walk(o, path="", depth=0):
        if depth > 4: return
        if isinstance(o, dict):
            print(f"{path} dict keys={list(o)[:40]}")
            for k, v in list(o.items())[:12]:
                if isinstance(v, (dict, list)): walk(v, f"{path}.{k}", depth + 1)
                else: print(f"{path}.{k} = {str(v)[:80]}")
        elif isinstance(o, list):
            print(f"{path} list len={len(o)}")
            if o: walk(o[0], f"{path}[0]", depth + 1)
    walk(d)
    return d

dk = os.environ.get("DATA_GO_KR_API_KEY", "")
sk = os.environ.get("SCHOOLINFO_API_KEY", "")
print("keys present:", bool(dk), bool(sk))

# 1) 상가(상권)정보: 동탄2 베라체 좌표 반경 500m
for op in ("storeListInRadius",):
    st, b = get(f"https://apis.data.go.kr/B553077/api/open/sdsc2/{op}",
                {"serviceKey": dk, "pageNo": 1, "numOfRows": 5, "radius": 500, "cx": 127.124266, "cy": 37.191449, "type": "json"})
    show(f"SEMAS {op}", st, b)
st, b = get("https://apis.data.go.kr/B553077/api/open/sdsc2/largeUpjongList", {"serviceKey": dk, "type": "json"})
show("SEMAS largeUpjongList", st, b)
st, b = get("https://apis.data.go.kr/B553077/api/open/sdsc2/middleUpjongList", {"serviceKey": dk, "type": "json"})
show("SEMAS middleUpjongList", st, b)

# 2) 학교알리미: 학교기본정보(apiType=0) 시도코드 형식 확인
SI = "https://www.schoolinfo.go.kr/openApi.do"
ok = None
for sido in ("41", "J10", "41000", "4100000000"):
    st, b = get(SI, {"apiKey": sk, "apiType": "0", "sidoCode": sido, "schulKndCode": "02"})
    d = show(f"SCHOOL apiType=0 sidoCode={sido}", st, b)
    if isinstance(d, dict) and d.get("list"):
        ok = (sido, d["list"][0])
        break
if ok:
    sido, first = ok
    print("\nfirst school full:", json.dumps(first, ensure_ascii=False)[:1500])
    sgg = first.get("ADRCD_CD", "")[:5] or first.get("SGG_CODE", "")
    # 3) 다른 apiType 코드가 무엇을 주는지 (같은 시군구, 초등)
    for t in range(1, 70):
        st, b = get(SI, {"apiKey": sk, "apiType": str(t), "sidoCode": sido, "sggCode": first.get("ADRCD_CD", "")[:5] if first.get("ADRCD_CD") else "", "schulKndCode": "02"})
        try:
            d = json.loads(b)
        except Exception:
            print(f"apiType {t}: non-json {b[:80]}"); continue
        lst = d.get("list") or []
        keys = list(lst[0].keys())[:30] if lst else []
        print(f"apiType {t}: code={d.get('resultCode')} n={len(lst)} keys={keys}")
