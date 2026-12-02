"""/optimize를 실제 OSRM 거리표로 검증 (#4). OSRM(127.0.0.1:5000)을 띄운 뒤 레포 루트에서  python -m server.bench_optimize

BE가 할 일을 흉내 냄: 후보 범위(직선거리 합 ≤ 목표 ÷ 1.3) → /recommend → 상위 40곳 → OSRM table → /optimize → OSRM route
확인: 해를 찾는 비율, 응답 시간, 총 거리 ±10%, maxPlaces, excludedCombos(다시 만들기 3번), 실제 경로 거리,
      같은 길 왕복 줄이기(예전 · #31 겹침 비교 · #33 우회 경유지: 첫 코스의 겹침 비율과 점수 합 손실)
--exact: 3·5km는 모든 조합·순서를 계산(완전 탐색)해 점수 합이 최적인지도 확인
--no-same: 같은 장소 규칙(#45)을 끄고 비교 (같은 장소 쌍이 들어간 코스를 셈, 켜면 0건이어야 함)
"""
import itertools, sys
import csv, json, math, time, urllib.request
from pathlib import Path

from fastapi.testclient import TestClient

from server import optimize
from server.app import app

OSRM = optimize.OSRM               # OSRM_URL 환경 변수 (기본 127.0.0.1:5000)
same_of = optimize.same_place_pairs   # --no-same으로 솔버 쪽을 꺼도 확인은 진짜 규칙으로
dup_courses = []
TOP = 40
STARTS = {"시청": (37.5663, 126.9779), "홍대입구": (37.5572, 126.9245), "강남역": (37.4979, 127.0276),
          "잠실": (37.5133, 127.1002), "여의도": (37.5284, 126.9328), "서울숲": (37.5444, 127.0374),
          "경복궁": (37.5796, 126.9770), "노원": (37.6555, 127.0614)}
TARGETS = [3, 5, 10]
PREFS = [["NIGHT_VIEW"], ["ATTRACTION"], ["NATURE"], ["NIGHT_VIEW", "NATURE"]]
places = {r["place_id"]: r for r in csv.DictReader(open(Path(__file__).resolve().parent.parent / "data" / "places.csv", encoding="utf-8-sig"))}
pool = [p for p in places.values() if p["category"] != "기타"]         # '기타'는 코스 후보 제외 (DB 스키마)


def max_places(km):                    # 개선안 6장 제안값
    return 2 if km <= 3 else 3 if km <= 7 else 4 if km <= 14 else 5


def hav(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    return 2 * 6371 * math.asin(math.sqrt(math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))


def osrm(kind, pts, q=""):
    url = f"{OSRM}/{kind}/v1/foot/" + ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in pts) + q
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.load(r)


def one_way_end(s, km):
    """출발지에서 동쪽으로 목표 거리의 1/3 떨어진 도착지 (최소 입력 거리 = 최단 × 1.1 이하가 되게)"""
    return (s[0], s[1] + km / 3 / (111.32 * math.cos(math.radians(s[0]))))


def run_case(c, s, e, km, prefs, night):
    D = hav(s, e)
    cand = []
    for p in pool:
        x = (float(p["lat"]), float(p["lng"]))
        d = hav(s, x) + hav(x, e)
        if d <= km / 1.3:
            cand.append((p["place_id"], (d - D) / km, x))
    if not cand:
        return None
    r = c.post("/recommend", json={"preferences": prefs, "isNight": night,
                                   "candidates": [{"placeId": p, "detourRatio": dr} for p, dr, _ in cand]}).json()
    top = sorted(zip(cand, (x["score"] for x in r["scores"])), key=lambda t: -t[1])[:TOP]
    ids, scores, pts = [t[0][0] for t in top], [t[1] for t in top], [t[0][2] for t in top]
    m = osrm("table", [s, *pts, e], "?annotations=distance")["distances"]
    m = [[round(v) for v in row] for row in m]
    body = {"targetKm": km, "maxPlaces": max_places(km), "timeLimitMs": 500, "placeIds": ids, "scores": scores,
            "distanceMatrixM": m, "excludedCombos": [], "nodeCoords": [s, *pts, e]}
    old = c.post("/optimize", json={**body, "nodeCoords": None}).json()          # 비교용: 겹침을 보지 않던 예전 방식
    real_wp = optimize.make_waypoints
    optimize.make_waypoints = lambda coords, km: []                               # 비교용: 경유지 없이 겹침만 (#31)
    try:
        mid = c.post("/optimize", json=body).json()
    finally:
        optimize.make_waypoints = real_wp
    rounds = []
    for _ in range(4):                  # 처음 + 다시 만들기 3번
        t = time.perf_counter()
        res = c.post("/optimize", json=body).json()
        ms = (time.perf_counter() - t) * 1000
        rounds.append((res, ms))
        if not res["found"]:
            break
        body["excludedCombos"] = body["excludedCombos"] + [res["orderedPlaceIds"]]
    return ids, scores, m, body, rounds, len(cand), old, mid


def check(km, ids, m, body, rounds, s, e):
    """솔버와 별개로 거리표에서 다시 계산해 제약을 확인. 첫 코스는 OSRM route로 실제 거리도 확인"""
    idx = {p: i + 1 for i, p in enumerate(ids)}
    seen, route_km = [], None
    for k, (res, _) in enumerate(rounds):
        if not res["found"]:
            continue
        stops = res["stops"]
        assert [x["placeId"] for x in stops if x["type"] == "PLACE"] == res["orderedPlaceIds"], res
        assert sum(x["type"] == "WAYPOINT" for x in stops) <= optimize.WP_MAX, res
        if all(x["type"] == "PLACE" for x in stops):        # 경유지가 없으면 거리표로 다시 계산 (경유지 거리는 AI 서버가 OSRM에서 받음)
            seq = [0, *[idx[p] for p in res["orderedPlaceIds"]], len(ids) + 1]
            assert abs(sum(m[a][b] for a, b in zip(seq, seq[1:])) / 1000 - res["totalKm"]) < 0.01, res
        assert km * 0.9 <= res["totalKm"] <= km * 1.1, (km, res["totalKm"])
        assert 1 <= len(res["orderedPlaceIds"]) <= body["maxPlaces"]
        same = same_of(ids, m, {p: places[p]["title"] for p in ids})   # 같은 장소 두 곳이 같이 나오면 안 됨 (#45)
        hit = [pr for pr in same if set(pr) <= set(res["orderedPlaceIds"])]
        assert not hit or "--no-same" in sys.argv, (hit, res)
        dup_courses.append(bool(hit))
        for prev in seen:                                   # 이미 보여준 조합의 장소가 모두 다시 들어가면 안 됨
            assert not set(prev) <= set(res["orderedPlaceIds"]), (prev, res)
        seen.append(res["orderedPlaceIds"])
        if k == 0:
            pts = [s, *[(float(places[x["placeId"]]["lat"]), float(places[x["placeId"]]["lng"])) if x["type"] == "PLACE"
                        else (x["lat"], x["lng"]) for x in stops], e]
            route_km = osrm("route", pts, "?overview=false")["routes"][0]["distance"] / 1000
    return route_km


def exact_best(km, mp, scores, m):
    """모든 조합·순서 중 ±10% 안에서 점수 합 최대 (없으면 -1). 3·5km(장소 2~3곳)만 현실적인 시간"""
    n, lo, hi, best = len(scores), km * 900, km * 1100, -1.0
    for k in range(1, mp + 1):
        for combo in itertools.combinations(range(1, n + 1), k):
            sc = sum(max(0, scores[i - 1]) for i in combo)
            if sc > best and any(lo <= sum(m[a][b] for a, b in zip(seq, seq[1:])) <= hi
                                 for seq in ((0, *p, n + 1) for p in itertools.permutations(combo))):
                best = sc
    return best


if __name__ == "__main__":
    exact = "--exact" in sys.argv
    if "--slow-osrm" in sys.argv:       # SSH 터널 등 먼 OSRM: 시간 상한을 늘려 품질(겹침·점수)만 비교. 응답 시간은 EC2 안에서 따로 잼
        optimize.OSRM_TIMEOUT_S, optimize.OSRM_BUDGET_S = 10, 30
    if "--no-same" in sys.argv:
        optimize.same_place_pairs = lambda *a: []
    opt_same = opt_total = 0
    rows, n, loop = [], 0, []
    t0 = time.perf_counter()
    with TestClient(app) as c:
        for name, s in STARTS.items():
            for km in TARGETS:
                for kind in ("LOOP", "ONE_WAY"):
                    e = s if kind == "LOOP" else one_way_end(s, km)
                    prefs, night = PREFS[n % len(PREFS)], n % 2 == 1
                    n += 1
                    print(f"[{n}/48] {name} {kind} {km}km ... ", end="", flush=True)
                    out = run_case(c, s, e, km, prefs, night)
                    print(f"{time.perf_counter() - t0:.0f}s", flush=True)
                    if out is None:
                        rows.append((name, kind, km, 0, None, [], None))
                        continue
                    ids, scores, m, body, rounds, ncand, old, mid = out
                    route_km = check(km, ids, m, body, rounds, s, e)
                    new = rounds[0][0]
                    if old["found"] and new["found"] and new["overlapRatio"] is not None and mid["overlapRatio"] is not None:
                        pt = lambda p: (float(places[p]["lat"]), float(places[p]["lng"]))
                        gain = lambda o: sum(scores[ids.index(p)] for p in o)
                        loop.append((optimize.osrm_overlap([s, *map(pt, old["orderedPlaceIds"]), e]), mid["overlapRatio"],
                                     new["overlapRatio"], 1 - gain(new["orderedPlaceIds"]) / gain(old["orderedPlaceIds"]),
                                     rounds[0][1], sum(x["type"] == "WAYPOINT" for x in new["stops"]) > 0))
                    if exact and km <= 5:              # 솔버 최적성은 겹침을 보지 않는 예전 방식(old)으로 확인
                        best = exact_best(km, body["maxPlaces"], scores, m)
                        got = sum(max(0, scores[ids.index(p)]) for p in old["orderedPlaceIds"]) if old["found"] else -1
                        opt_total += 1
                        opt_same += abs(best - got) < 1e-9
                        if abs(best - got) >= 1e-9:
                            print(f"  최적 아님: {name} {kind} {km}km 최적 {best:.3f} / 결과 {got:.3f}")
                    rows.append((name, kind, km, ncand, rounds[0][0], rounds, route_km))

    print(f"{'출발':6s} {'종류':7s} {'목표':>4s} {'후보':>4s} {'첫 코스':>8s} {'실제경로':>8s} {'장소':>4s} {'다시 만들기':>10s} {'응답(ms)':>9s}")
    first_found = re_found = re_total = 0
    times = []
    for name, kind, km, ncand, first, rounds, route_km in rows:
        if first is None:
            print(f"{name:6s} {kind:7s} {km:4d} {ncand:4d}  후보 없음")
            continue
        first_found += first["found"]
        re = [r for r, _ in rounds[1:]]
        re_found += sum(r["found"] for r in re)
        re_total += 3 if first["found"] else 0
        times += [ms for _, ms in rounds]
        print(f"{name:6s} {kind:7s} {km:4d} {ncand:4d} {(str(first['totalKm']) + 'km') if first['found'] else '못 찾음':>8s} "
              f"{(f'{route_km:.2f}km') if route_km else '-':>8s} {len(first['orderedPlaceIds']):4d} "
              f"{sum(r['found'] for r in re)}/{len(re) if first['found'] else 0:>8} {max(ms for _, ms in rounds):9.0f}")
    times.sort()
    print(f"\n첫 코스 해를 찾은 비율: {first_found}/{len(rows)}  |  다시 만들기: {re_found}/{re_total}"
          f"  |  응답 중앙값 {times[len(times) // 2]:.0f}ms, 최대 {times[-1]:.0f}ms (솔버 제한 500ms)")
    if loop:
        med = lambda v: sorted(v)[len(v) // 2]
        before, middle, after, loss, ms, used = zip(*loop)
        print(f"같은 길 왕복 ({len(loop)}건, 첫 코스, 예전 → 겹침 비교(#31) → 경유지(#33)): "
              f"겹침 중앙값 {med(before):.0%} → {med(middle):.0%} → {med(after):.0%}, "
              f"30% 초과 {sum(v > 0.3 for v in before)} → {sum(v > 0.3 for v in middle)} → {sum(v > 0.3 for v in after)}건, "
              f"#31보다 나빠짐 {sum(a > b + 0.005 for a, b in zip(after, middle))}건, 경유지 쓴 코스 {sum(used)}건")
        print(f"  점수 합 손실(예전 대비) 중앙값 {med(loss):.1%}·최대 {max(loss):.1%}, 응답 중앙값 {med(ms):.0f}ms·최대 {max(ms):.0f}ms")
    print(f"같은 장소 쌍이 들어간 코스 (다시 만들기 포함): {sum(dup_courses)}/{len(dup_courses)}")
    if exact:
        print(f"3·5km 완전 탐색 최적과 같음: {opt_same}/{opt_total} (답이 없는 경우는 양쪽 다 -1로 같음)")
