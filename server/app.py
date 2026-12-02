"""RUN+Trip AI 서버 (API 명세 B파트). 실행: uvicorn server.app:app --port 8000  (레포 루트에서)"""
import logging
import math
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.exceptions import HTTPException

from server.optimize import solve
from server.reasons import GeminiError, make_reasons
from server.safety_course import grade, load_index
from server.scoring import Scorer, UnknownPlace

log = logging.getLogger("runtrip.ai")
if os.environ.get("LOG_LEVEL"):           # uvicorn은 자기 로거만 설정해서 INFO가 안 보임. Compose는 INFO (요청별 /optimize 한 줄), 점검·벤치는 기본(조용)
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
    log.addHandler(_h)
    log.setLevel(os.environ["LOG_LEVEL"])
    log.propagate = False
state = {}


@asynccontextmanager
async def lifespan(app):
    state["scorer"] = Scorer()          # 서버 시작 시 서빙 파일을 한 번만 읽음
    state["safety"] = load_index()      # 서울 도로·보안등 (약 3초)
    yield


API_KEY = os.environ.get("AI_API_KEY", "")     # 있으면 X-API-Key 헤더가 같아야 함 (8000을 외부에 열었을 때 /reasons의 Gemini 요금 보호)
OPEN_PATHS = {"/health"}                        # /docs·/openapi.json은 원래 이 검사를 거치지 않음
key_header = APIKeyHeader(name="X-API-Key", auto_error=False)   # /docs의 Authorize 버튼으로 키를 넣어 시험


class Unauthorized(Exception):
    pass


def check_key(request: Request, key: str | None = Depends(key_header)):
    if API_KEY and request.url.path not in OPEN_PATHS and not secrets.compare_digest(key or "", API_KEY):
        raise Unauthorized


app = FastAPI(title="RUN+Trip AI", lifespan=lifespan, dependencies=[Depends(check_key)])
if not API_KEY:
    log.warning("AI_API_KEY가 없어 API 키 검사를 하지 않아요 (외부에 포트를 열었다면 꼭 설정)")


def error(status, code, message):
    return JSONResponse(status_code=status, content={"code": code, "message": message})


@app.exception_handler(RequestValidationError)
async def on_validation(request: Request, exc: RequestValidationError):
    first = exc.errors()[0]
    field = ".".join(map(str, first["loc"][1:]))          # 요청 전체 검사(model_validator) 오류는 필드가 없음
    msg = first["msg"].removeprefix("Value error, ")
    return error(400, "VALIDATION_ERROR", f"{field}: {msg}" if field else msg)


@app.exception_handler(Unauthorized)
async def on_unauthorized(request: Request, exc: Unauthorized):
    return error(401, "UNAUTHORIZED", "API 키가 없거나 맞지 않아요 (X-API-Key 헤더)")


@app.exception_handler(HTTPException)
async def on_http(request: Request, exc: HTTPException):
    if exc.status_code == 404:
        return error(404, "RESOURCE_NOT_FOUND", "없는 API 주소예요")
    if exc.status_code == 405:
        return error(405, "METHOD_NOT_ALLOWED", "지원하지 않는 메서드예요")
    return error(exc.status_code, "SERVER_ERROR", str(exc.detail))


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception):
    log.exception("처리하지 못한 오류")
    return error(500, "SERVER_ERROR", "AI 서버 오류예요")


class Candidate(BaseModel):
    placeId: str
    detourRatio: float = Field(ge=0)

    @field_validator("detourRatio")
    @classmethod
    def finite(cls, v):
        if not math.isfinite(v):
            raise ValueError("유한한 값이어야 해요")
        return v


class PrefRequest(BaseModel):
    preferences: list[Literal["NIGHT_VIEW", "ATTRACTION", "NATURE"]] = Field(min_length=1, max_length=3)
    isNight: bool

    @field_validator("preferences")
    @classmethod
    def unique(cls, v):
        if len(set(v)) != len(v):
            raise ValueError("같은 취향이 중복됐어요")
        return v


class RecommendRequest(PrefRequest):
    candidates: list[Candidate] = Field(max_length=2000)   # 장소는 1,480곳뿐이라 정상 요청은 넘지 않음 (API 명세 B1)


class PlaceScore(BaseModel):
    placeId: str
    score: float


class RecommendResponse(BaseModel):
    scores: list[PlaceScore]


class OptimizeRequest(BaseModel):
    targetKm: float = Field(gt=0, le=50)
    maxPlaces: int = Field(ge=1, le=10)
    timeLimitMs: int = Field(ge=1, le=5000)
    placeIds: list[str] = Field(min_length=1, max_length=50)   # BE는 점수 상위 40곳을 보냄 (명세 B2). 후보 수를 바꾸면(#9) 같이 조정
    scores: list[float]
    distanceMatrixM: list[list[int]]
    excludedCombos: list[list[str]] = []
    nodeCoords: list[tuple[float, float]] | None = None   # 거리표와 같은 순서의 [lat, lng]. 있으면 같은 길 왕복이 적은 코스를 고름

    @model_validator(mode="after")
    def shapes(self):
        n = len(self.placeIds)
        if self.nodeCoords is not None and (len(self.nodeCoords) != n + 2 or not all(
                math.isfinite(a) and math.isfinite(b) and -90 <= a <= 90 and -180 <= b <= 180 for a, b in self.nodeCoords)):
            raise ValueError(f"nodeCoords는 {n + 2}개의 [위도, 경도]여야 해요 (출발지 + 장소 {n}곳 + 도착지)")
        if len(set(self.placeIds)) != n:
            raise ValueError("placeIds에 같은 장소가 중복됐어요")
        if len(self.scores) != n or not all(math.isfinite(s) for s in self.scores):
            raise ValueError("scores는 placeIds와 개수가 같은 유한한 값이어야 해요")
        if len(self.distanceMatrixM) != n + 2 or any(len(r) != n + 2 for r in self.distanceMatrixM):
            raise ValueError(f"distanceMatrixM은 {n + 2}×{n + 2}이어야 해요 (출발지 + 장소 {n}곳 + 도착지)")
        if any(v < 0 for r in self.distanceMatrixM for v in r):
            raise ValueError("distanceMatrixM에 음수가 있어요")
        return self


class Stop(BaseModel):
    type: Literal["PLACE", "WAYPOINT"]
    placeId: str | None = None           # PLACE
    lat: float | None = None             # WAYPOINT: 길 위 좌표 (점수 0, 장소 목록에는 안 보임)
    lng: float | None = None


class OptimizeResponse(BaseModel):
    found: bool
    orderedPlaceIds: list[str]           # 장소만 (경유지 제외)
    totalKm: float | None                # 경유지 포함 거리
    overlapRatio: float | None = None    # 같은 길을 두 번 이상 지나는 거리 비율 (nodeCoords가 없거나 OSRM 실패면 null)
    stops: list[Stop] = []               # 방문 순서 (장소·우회 경유지). BE는 이 순서로 OSRM route를 부름


class ReasonPlace(BaseModel):
    placeId: str
    name: str = Field(min_length=1)
    overview: str | None = None          # 개요가 없는 장소도 근거만으로 설명
    evidence: list[str] = Field(min_length=1, max_length=10)


class ReasonsRequest(PrefRequest):
    places: list[ReasonPlace] = Field(min_length=1, max_length=10)   # 코스 장소는 maxPlaces(최대 10) 이하

    @field_validator("places")
    @classmethod
    def unique_places(cls, v):
        if len({p.placeId for p in v}) != len(v):
            raise ValueError("같은 장소가 중복됐어요")
        return v


class Reason(BaseModel):
    placeId: str
    reason: str | None
    usedEvidence: list[str]


class ReasonsResponse(BaseModel):
    reasons: list[Reason]


class SafetyRequest(BaseModel):
    path: list[tuple[float, float]] = Field(min_length=2, max_length=20000)   # [lat, lng]. OSRM 16km 경로가 약 400점
    isNight: bool

    @field_validator("path")
    @classmethod
    def coords(cls, v):
        if not all(math.isfinite(a) and math.isfinite(b) and -90 <= a <= 90 and -180 <= b <= 180 for a, b in v):
            raise ValueError("[위도, 경도] 범위의 유한한 값이어야 해요")
        if len(set(v)) < 2:
            raise ValueError("서로 다른 점이 2개 이상이어야 해요")
        return v


class SafetySegment(BaseModel):
    fromIndex: int
    toIndex: int
    grade: str


class SafetyResponse(BaseModel):
    score: int | None
    level: str | None
    coverage: float
    estimated: float
    hasLowSegment: bool
    segments: list[SafetySegment]
    warnings: list[str]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/recommend", response_model=RecommendResponse)
def recommend(req: RecommendRequest):
    """B1. 후보 장소 점수 0~1 (MLP, 모델이 없으면 규칙 기준선). 점수가 높을수록 추천"""
    ids = [c.placeId for c in req.candidates]
    try:
        s = state["scorer"].score(req.preferences, req.isNight, ids, [c.detourRatio for c in req.candidates])
    except UnknownPlace as e:
        return error(422, "UNKNOWN_PLACE", f"AI 서버에 없는 장소예요 (places.csv 버전 확인): {', '.join(e.ids[:5])}")
    return {"scores": [{"placeId": p, "score": float(v)} for p, v in zip(ids, s, strict=True)]}


@app.post("/optimize", response_model=OptimizeResponse)
def optimize(req: OptimizeRequest):
    """B2. 목표 거리 ±10% 안에서 점수 합이 최대인 장소 조합·순서 (OR-Tools). 못 찾으면 found = false"""
    t = time.perf_counter()
    found, order, total_m, ov, stops = solve(req.targetKm, req.maxPlaces, req.timeLimitMs, req.placeIds, req.scores,
                                             req.distanceMatrixM, req.excludedCombos, req.nodeCoords, state["scorer"].names)
    # BE가 nodeCoords를 보내는지(왕복 줄이기·경유지가 켜졌는지)와 품질·시간을 로그로 확인 (통합 테스트)
    log.info("optimize %.0fms target=%.1fkm places=%d excluded=%d nodeCoords=%s found=%s stops=%d waypoints=%d overlap=%s",
             (time.perf_counter() - t) * 1000, req.targetKm, len(req.placeIds), len(req.excludedCombos), req.nodeCoords is not None,
             found, len(stops), sum(s["type"] == "WAYPOINT" for s in stops), "-" if ov is None else f"{ov:.2f}")
    return {"found": found, "orderedPlaceIds": order, "totalKm": round(total_m / 1000, 2) if found else None,
            "overlapRatio": None if ov is None else round(ov, 2), "stops": stops}


@app.post("/reasons", response_model=ReasonsResponse)
def reasons(req: ReasonsRequest):
    """B3. 장소별 추천 이유 (Gemini + 근거 검증). 검증 실패 장소는 reason = null → Spring이 개요로 대체"""
    try:
        return {"reasons": make_reasons(req.preferences, req.isNight, req.places)}
    except GeminiError as e:
        log.warning("추천 이유 생성 실패: %s", e)
        return error(502, "REASON_FAILED", "추천 이유를 만들지 못했어요")


@app.post("/safety", response_model=SafetyResponse)
def safety(req: SafetyRequest):
    """B4. 경로 조명 환경 점수 (경로는 바꾸지 않음). 보안등 자료 밖은 '자료없음', 자료 밖이 절반 넘으면 level '자료부족'"""
    return grade(state["safety"], req.path, req.isNight)
