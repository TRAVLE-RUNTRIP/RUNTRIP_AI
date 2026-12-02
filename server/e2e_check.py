"""실제 BE → AI 전체 흐름 자동 점검 (통합 테스트 전후). FE가 부르는 순서대로 BE API를 호출해 확인합니다.
사용 (레포 루트):  E2E_EMAIL=... E2E_PASSWORD=... python -m server.e2e_check   (팀 테스트 계정, 코드에 적지 않음)
BE 주소는 E2E_BASE (기본 https://api.project03.cloud). 운영 DB에 저장 안 된 임시 코스가 약 15개 생기고 Gemini가 약 15번 호출됨 (저장은 마지막에 취소)
확인: 로그인, 순환 10·편도 2 코스(거리 ±10%·장소 수·안전 구간), 추천 이유, 다시 만들기 3번, 저장 흐름, 오류 5종, 응답 시간
2026-12-01 결과: 코스 12/12, 문제 0, 서버 안 시간(BE 로그) 중앙 약 0.86초 · 최대 1.5초"""
import json, math, os, time, urllib.request, http.cookiejar

B = os.environ.get("E2E_BASE", "https://api.project03.cloud")
WALK = ("계단이 있어요", "인도가 없는 차도예요", "비포장 길이에요")


def opener():
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


op = opener()


def call(method, path, body=None, o=None):
    req = urllib.request.Request(B + path, json.dumps(body).encode() if body is not None else None, {"Content-Type": "application/json"}, method=method)
    t = time.perf_counter()
    try:
        with (o or op).open(req, timeout=40) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}, (time.perf_counter() - t) * 1000
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else {}, (time.perf_counter() - t) * 1000


def max_places(km):
    return 2 if km <= 3 else 3 if km <= 7 else 4 if km <= 14 else 5


rows, problems, created = [], [], []
s, b, _ = call("POST", "/api/auth/login", {"email": os.environ["E2E_EMAIL"], "password": os.environ["E2E_PASSWORD"]})
assert s == 200, (s, b)
s, b, _ = call("GET", "/api/users/me")
print("로그인·내 정보:", s, b["data"]["nickname"])

P = {"시청": (37.5663, 126.9779), "여의도": (37.5284, 126.9328), "명동(남산)": (37.5609, 126.9860), "뚝섬": (37.5310, 127.0670),
     "강남역": (37.4979, 127.0276), "잠실": (37.5133, 127.1002), "노원": (37.6555, 127.0614), "홍대입구": (37.5572, 126.9245)}
LOOPS = [("시청", 3, ["NIGHT_VIEW"]), ("시청", 5, ["NIGHT_VIEW"]), ("시청", 10, ["NIGHT_VIEW", "ATTRACTION"]), ("여의도", 5, ["NATURE"]),
         ("명동(남산)", 5, ["NATURE"]), ("뚝섬", 5, ["NATURE"]), ("강남역", 5, ["ATTRACTION"]), ("잠실", 10, ["ATTRACTION", "NATURE"]),
         ("노원", 3, ["NIGHT_VIEW"]), ("홍대입구", 7, ["NIGHT_VIEW", "ATTRACTION", "NATURE"])]
ONEWAYS = [("시청", "여의도", ["NIGHT_VIEW"]), ("홍대입구", "여의도", ["NATURE"])]


def create(name, body, km):
    s, b, ms = call("POST", "/api/courses", body)
    d = b.get("data") or {}
    if s != 201:
        problems.append(f"{name}: 생성 {s} {b.get('error')}")
        rows.append((name, km, s, ms, None, None, None, None, None))
        return None
    created.append(d["courseId"])
    n = len(d["places"]); sf = d["safety"] or {}
    if not km * 0.9 - 0.01 <= d["distanceKm"] <= km * 1.1 + 0.01:
        problems.append(f"{name}: 거리 {d['distanceKm']}km가 목표 {km}km ±10% 밖")
    if not 1 <= n <= max_places(km):
        problems.append(f"{name}: 장소 {n}곳 (최대 {max_places(km)})")
    if [p["order"] for p in d["places"]] != list(range(1, n + 1)):
        problems.append(f"{name}: 장소 order {[p['order'] for p in d['places']]}")
    if not d["safety"]:
        problems.append(f"{name}: safety null")
    else:
        seg = sf["segments"]
        if seg and (seg[0]["fromIndex"] != 0 or seg[-1]["toIndex"] != len(d["path"]) - 1):
            problems.append(f"{name}: 안전 구간이 경로선 처음~끝과 안 맞음 ({seg[0]['fromIndex']}~{seg[-1]['toIndex']}, path {len(d['path'])})")
    walk = [w for w in sf.get("warnings", []) if w.endswith(WALK)]
    grades = sorted({x["grade"] for x in sf.get("segments", [])})
    rows.append((name, km, s, ms, d["distanceKm"], n, f"{sf.get('score')} {sf.get('level')}", len(walk), grades))
    return d


def reasons(cid, name):
    t0 = time.time()
    for _ in range(20):
        s, b, _ = call("GET", f"/api/courses/{cid}/reasons")
        d = b.get("data") or {}
        if s == 200 and d.get("status") not in ("PENDING", None):
            return d, time.time() - t0
        time.sleep(1)
    problems.append(f"{name}: 추천 이유가 20초 안에 안 끝남 ({s} {b})")
    return None, time.time() - t0


# 1) 순환 코스
first = {}
for name, km, prefs in LOOPS:
    d = create(f"{name} 순환 {km}km", {"start": {"lat": P[name][0], "lng": P[name][1]}, "targetKm": km, "preferences": prefs}, km)
    if d:
        first[(name, km)] = d

# 2) 편도: 최소 입력 거리 확인 후 그보다 2km 길게
for a, z, prefs in ONEWAYS:
    s, b, _ = call("POST", "/api/courses/min-distance", {"start": {"lat": P[a][0], "lng": P[a][1]}, "end": {"lat": P[z][0], "lng": P[z][1]}})
    mn = (b.get("data") or {})
    mk = mn.get("minKm") or mn.get("minInputKm") or next((v for v in mn.values() if isinstance(v, (int, float))), None)
    print(f"최소 입력 거리 {a}→{z}: {s} {mn}")
    if mk is None:
        problems.append(f"편도 {a}→{z}: 최소 거리 응답 {s} {b}"); continue
    km = math.ceil(mk) + 2
    create(f"{a}→{z} 편도 {km}km", {"start": {"lat": P[a][0], "lng": P[a][1]}, "end": {"lat": P[z][0], "lng": P[z][1]}, "targetKm": km, "preferences": prefs}, km)

# 3) 추천 이유 (코스 3개)
for (name, km), d in list(first.items())[:3]:
    r, sec = reasons(d["courseId"], f"{name} {km}km")
    if r:
        items = r.get("reasons", [])
        print(f"추천 이유 {name} {km}km: {r.get('status')} {sec:.1f}초, {len(items)}곳, 출처 {sorted({str(i.get('source')) for i in items})}")
        for i in items[:2]:
            print("    -", i.get("name") or i.get("placeId"), ":", i.get("reason"))
        if len(items) != len(d["places"]):
            problems.append(f"{name} {km}km: 추천 이유 {len(items)}곳 ≠ 장소 {len(d['places'])}곳")

# 4) 다시 만들기 3번 (시청 5km)
base = first.get(("시청", 5))
if base:
    ex = [[p["placeId"] for p in base["places"]]]
    for k in range(3):
        s, b, ms = call("POST", "/api/courses", {"start": {"lat": 37.5663, "lng": 126.9779}, "targetKm": 5, "preferences": ["NIGHT_VIEW"], "excludedCombos": ex})
        d = b.get("data") or {}
        if s == 201:
            created.append(d["courseId"]); ids = [p["placeId"] for p in d["places"]]
            if any(set(e) <= set(ids) for e in ex):
                problems.append(f"다시 만들기 {k + 1}: 이미 보여준 조합이 다시 나옴 {ids}")
            print(f"다시 만들기 {k + 1}: {s} {ms:.0f}ms {d['name']} {d['distanceKm']}km")
            ex.append(ids)
        else:
            print(f"다시 만들기 {k + 1}: {s} {b.get('error')} {ms:.0f}ms")

# 5) 저장 → 목록 → 상세 → 저장 취소
if base:
    cid = base["courseId"]
    s1 = call("PUT", f"/api/courses/{cid}/saved")[0]
    s2, b2, _ = call("GET", "/api/courses/saved")
    lst = b2.get("data") or {}
    ids = [c.get("courseId") for c in (lst.get("courses") if isinstance(lst, dict) else lst) or []]
    s3, b3, _ = call("GET", f"/api/courses/{cid}")
    s4 = call("DELETE", f"/api/courses/{cid}/saved")[0]
    s5, b5, _ = call("GET", "/api/courses/saved")
    lst5 = b5.get("data") or {}
    ids5 = [c.get("courseId") for c in (lst5.get("courses") if isinstance(lst5, dict) else lst5) or []]
    det = b3.get("data") or {}
    print(f"저장 {s1} · 목록에 있음 {cid in ids} · 상세 {s3} (saved={det.get('saved')}, safety {'있음' if det.get('safety') else '없음'}) · 저장 취소 {s4} · 취소 후 목록에 없음 {cid not in ids5}")
    if not (s1 in (200, 204) and cid in ids and s3 == 200 and s4 in (200, 204) and cid not in ids5):
        problems.append("저장 흐름 이상")

# 6) 오류 경우
errs = [("서울 밖 출발지(부산)", {"start": {"lat": 35.158, "lng": 129.16}, "targetKm": 5, "preferences": ["NATURE"]}, "OUT_OF_SEOUL"),
        ("편도 거리가 최소보다 짧음", {"start": {"lat": 37.5663, "lng": 126.9779}, "end": {"lat": 37.5133, "lng": 127.1002}, "targetKm": 2, "preferences": ["NATURE"]}, "DISTANCE_TOO_SHORT"),
        ("취향 없음", {"start": {"lat": 37.5663, "lng": 126.9779}, "targetKm": 5, "preferences": []}, "VALIDATION_ERROR"),
        ("거리 30km", {"start": {"lat": 37.5663, "lng": 126.9779}, "targetKm": 30, "preferences": ["NATURE"]}, "VALIDATION_ERROR")]
for name, body, want in errs:
    s, b, ms = call("POST", "/api/courses", body)
    code = (b.get("error") or {}).get("code")
    print(f"오류 · {name}: {s} {code} ({ms:.0f}ms)")
    if code != want:
        problems.append(f"오류 {name}: {s} {code} (기대 {want})")
s, b, _ = call("POST", "/api/courses", {"start": {"lat": 37.5663, "lng": 126.9779}, "targetKm": 5, "preferences": ["NATURE"]}, o=opener())
print("오류 · 로그인 없이 코스 생성:", s, (b.get("error") or {}).get("code"))
if s != 401:
    problems.append(f"로그인 없이 코스 생성: {s}")

print("\n코스                 목표  상태  응답ms  실제km  장소  안전 지수      보행경고  구간 등급")
for r in rows:
    name, km, s, ms, dk, n, sf, wn, g = r
    print(f"{name:18} {km:4}  {s}  {ms:6.0f}  {dk!s:6}  {n!s:4}  {sf!s:13}  {wn!s:4}  {g}")
ok = [r[3] for r in rows if r[2] == 201]
print(f"\n코스 생성 {len(ok)}/{len(rows)}, 응답 중앙 {sorted(ok)[len(ok) // 2]:.0f}ms · 최대 {max(ok):.0f}ms · 2초 초과 {sum(m > 2000 for m in ok)}건")
print(f"문제 {len(problems)}건")
for p in problems:
    print("  -", p)
print("만든 코스 ID:", created)
