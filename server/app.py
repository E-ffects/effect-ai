"""Reference AI server (FastAPI) for docs/api_spec.md 3. Spring is the only caller (Spring_API_v4 5).

This is a thin, working wrapper around the rma_agent functions so Spring can switch from MockAiClient to real
calls (ai.mode=http). The FastAPI owner can keep it as is or move the routes into their own app: every route only
calls a rma_agent function, so the AI side can change without touching this file.

Run (port 8080, base path /ai/v1):
    RMA_SERVICE_JWT_SECRET=<same value as Spring jwt.secret> uvicorn server.app:create_app --factory --port 8080
    RMA_AUTH=off uvicorn server.app:create_app --factory --port 8080     # local only, no token check

Auth: Spring sends `Authorization: Bearer <service token>` signed with its jwt.secret (HMAC, the secret's UTF-8
bytes, as jjwt Keys.hmacShaKeyFor). Required claims: role = "SYSTEM", exp. `type`, when present, must be ACCESS.
GET /live, /ready, /status and /health need no token (Kubernetes probes and status checks).

Analysis jobs live in memory (spec 3-0): a restart loses them and Spring maps the 404 to ANALYSIS_LOST.
"""
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

import jwt
from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import rma_agent
from rma_agent.db import KST
from rma_agent.errors import RmaAgentError

log = logging.getLogger("rma_server")
VERSION = "0.1.0"
BASE = "/ai/v1"
TIMEOUT_S = {"B": 60, "A": 90}      # spec 4: ANALYSIS_TIMEOUT (B 30 -> 60 on 2026-12-01; Spring waits 75 s)
POLL_AFTER_MS = 1000
MAX_JOBS = 2000                     # finished jobs kept in memory; Spring stores results after polling
ALGORITHMS = ["HS256", "HS384", "HS512"]


class ApiError(Exception):
    def __init__(self, status, code, detail, **extra):
        super().__init__(detail)
        self.status, self.body = status, {"detail": detail, "code": code, **extra}


def _now():
    return datetime.now(KST).isoformat(timespec="seconds")


# ---------- requests (spec 3-1, 3-2, 3-5, 3-7)
class ClassifyRequest(BaseModel):
    raw_text: str
    rma_id: str | None = None
    detection_stage: str | None = None
    reported_part_no: str | None = None
    part_no: str | None = None          # same as reported_part_no
    customer_id: str | None = None
    as_of: str | None = None


class AnalysisOptions(BaseModel):
    top_k: int = 3
    include_drafts: bool = True
    mode: str = "B"


class AnalysisRequest(BaseModel):
    rma_id: str
    as_of: str | None = None
    options: AnalysisOptions = Field(default_factory=AnalysisOptions)


class TriageRequest(BaseModel):
    rma_id: str
    as_of: str | None = None


class FollowUpRequest(BaseModel):
    rma_id: str
    cause_code: str                     # QA가 승인·확인한 원인 (Spring이 보낸다)
    as_of: str | None = None


class ChatScope(BaseModel):
    type: str
    id: str | None = None   # GENERAL has no id


class ChatTurn(BaseModel):
    role: str
    text: str | None = None


class ChatRequest(BaseModel):
    """Spring AiClient.ChatRequest (snake_case). context: the screen's data, already filtered by role."""
    message: str
    audience: str
    scope: ChatScope
    thread_id: str | None = None
    history: list[ChatTurn] = Field(default_factory=list)
    context: dict | None = None
    page: str | None = None    # the screen's path (GENERAL scope: where a screen command is applied)
    today: str | None = None   # the screen's today, YYYY-MM-DD (relative periods: "지난달", "최근 2주")


class RefreshRequest(BaseModel):
    rma_id: str | None = None
    analysis_id: str | None = None
    decision: str | None = None
    decided_at: str | None = None


# ---------- analysis jobs
class Jobs:
    """In-memory analysis jobs. One job per (rma_id, as_of, mode) runs at a time."""

    def __init__(self, runner, workers=4):
        self.runner = runner
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="analysis")
        self.lock = threading.Lock()
        self.jobs = {}

    def submit(self, rma_id, as_of, mode, top_k, include_drafts):
        with self.lock:
            for job in self.jobs.values():
                if (job["rma_id"], job["as_of"], job["mode"]) == (rma_id, as_of, mode) and \
                        self._state(job) in ("QUEUED", "RUNNING"):
                    return dict(job), False
            stamp = datetime.now(KST)
            job = {"analysis_id": f"ana-{stamp:%Y%m%d}-{rma_id.split('-')[-1]}-{uuid.uuid4().hex[:6]}",
                   "rma_id": rma_id, "as_of": as_of, "mode": mode, "status": "QUEUED", "created_at": _now(),
                   "started": None, "completed_at": None, "progress": None, "output": None, "error": None,
                   "request_id": REQUEST_ID.get()}   # the worker thread logs under the request that started it
            self.jobs[job["analysis_id"]] = job
            self._trim()
            snapshot = dict(job)  # the worker may start before the response is written
        self.pool.submit(self._run, job, top_k, include_drafts)
        return snapshot, True

    def _trim(self):
        done = [k for k, j in self.jobs.items() if j["status"] not in ("QUEUED", "RUNNING")]
        for key in done[:max(0, len(self.jobs) - MAX_JOBS)]:
            del self.jobs[key]

    def _run(self, job, top_k, include_drafts):
        token = REQUEST_ID.set(job.get("request_id", ""))
        try:
            self._run_job(job, top_k, include_drafts)
        finally:
            REQUEST_ID.reset(token)

    def _run_job(self, job, top_k, include_drafts):
        job["status"], job["started"] = "RUNNING", time.monotonic()

        def progress(agent, done, total):
            job["progress"] = {"current_agent": agent, "steps_done": done, "steps_total": total}

        try:
            out = self.runner(job["rma_id"], as_of=job["as_of"], mode=job["mode"], top_k=top_k,
                              on_progress=progress)
        except RmaAgentError as exc:
            self._finish(job, "FAILED", error=exc.body())
            return
        except Exception as exc:  # keep the server alive; Spring sees FAILED
            log.exception("analysis %s failed", job["analysis_id"])
            self._finish(job, "FAILED", error={"detail": f"분석 중 오류: {exc}", "code": "INTERNAL_ERROR"})
            return
        if not include_drafts:
            out["result"]["drafts"] = None
        self._finish(job, out["status"], output=out)

    def _finish(self, job, status, output=None, error=None):
        with self.lock:
            if job["status"] == "FAILED" and job["error"] and job["error"]["code"] == "ANALYSIS_TIMEOUT":
                return  # already reported as timed out; a late result is dropped
            job.update(status=status, output=output, error=error, completed_at=_now())

    def _state(self, job):
        """Status, turning a job that ran past its time limit into FAILED/ANALYSIS_TIMEOUT."""
        if job["status"] == "RUNNING" and job["started"] and \
                time.monotonic() - job["started"] > TIMEOUT_S.get(job["mode"], 30):
            job.update(status="FAILED", completed_at=_now(), progress=None,
                       error={"detail": f"분석 시간 초과 ({TIMEOUT_S.get(job['mode'], 30)}초)", "code": "ANALYSIS_TIMEOUT"})
        return job["status"]

    def view(self, analysis_id):
        with self.lock:
            job = self.jobs.get(analysis_id)
            if job is None:
                return None
            status = self._state(job)
            out = job["output"] or {}
            return {"analysis_id": job["analysis_id"], "rma_id": job["rma_id"], "as_of": out.get("as_of", job["as_of"]),
                    "mode": job["mode"], "status": status, "created_at": job["created_at"],
                    "completed_at": job["completed_at"],
                    "progress": job["progress"] if status in ("QUEUED", "RUNNING") else None,
                    "result": out.get("result"), "trace": out.get("trace"), "warnings": out.get("warnings", []),
                    "langsmith_run_id": out.get("langsmith_run_id"), "model_versions": out.get("model_versions"),
                    "elapsed_ms": out.get("elapsed_ms"), "error": job["error"]}


# ---------- auth
def _auth_dependency(secret):
    def check(authorization: str | None = Header(default=None)):
        if secret is None:
            return
        if not authorization or not authorization.lower().startswith("bearer "):
            raise ApiError(401, "UNAUTHORIZED", "서비스 토큰이 없습니다")
        try:
            claims = jwt.decode(authorization[7:].strip(), secret, algorithms=ALGORITHMS,
                                options={"require": ["exp"]})
        except jwt.ExpiredSignatureError:
            raise ApiError(401, "UNAUTHORIZED", "서비스 토큰이 만료되었습니다")
        except jwt.InvalidTokenError:
            raise ApiError(401, "UNAUTHORIZED", "서비스 토큰을 확인할 수 없습니다")
        if claims.get("role") != "SYSTEM" or claims.get("type", "ACCESS") != "ACCESS":
            raise ApiError(403, "FORBIDDEN", "SYSTEM 역할의 서비스 토큰만 호출할 수 있습니다")
    return check


def _secret_from_env():
    from rma_agent.agents.llm import _load_dotenv
    _load_dotenv()  # effect-ai/.env, same as the LLM settings
    if os.environ.get("RMA_AUTH", "").lower() == "off":
        log.warning("RMA_AUTH=off: service token is not checked (local use only)")
        return None
    secret = os.environ.get("RMA_SERVICE_JWT_SECRET")
    if not secret:
        raise RuntimeError("RMA_SERVICE_JWT_SECRET (Spring jwt.secret) is not set. Set it, or RMA_AUTH=off for local runs.")
    return secret


# ---------- request id
# One request is found under the same id in the frontend, Spring and AI logs. Spring sends X-Request-ID (taken from
# the ingress or made by Spring); a call without one gets a new id. The id is returned in the response header.
REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID = ContextVar("request_id", default="")
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")   # goes into log lines as is: no newlines or quotes


def accept_or_create_request_id(incoming):
    if incoming and _VALID_REQUEST_ID.fullmatch(incoming):
        return incoming
    return uuid.uuid4().hex


# ---------- logging
class KstFormatter(logging.Formatter):
    """`2026-12-02T18:58:35.918+09:00 INFO [req-id] [rma_agent.agents.llm] ...`: same clock and shape as the
    Spring logs. The request id is empty outside a request."""

    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, KST).isoformat(timespec="milliseconds")

    def format(self, record):
        record.request_id = REQUEST_ID.get()
        return super().format(record)


LOG_FORMAT = "%(asctime)s %(levelname)s [%(request_id)s] [%(name)s] %(message)s"


class EcsJsonFormatter(logging.Formatter):
    """One JSON object per line with the same fields as Spring's structured logs (Elastic Common Schema), so one
    log search covers both: @timestamp, log.level, log.logger, message, request_id, service.name, error.*"""
    LEVELS = {"WARNING": "WARN", "CRITICAL": "FATAL"}   # Spring/Logback level names

    def format(self, record):
        doc = {
            "@timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "log": {"level": self.LEVELS.get(record.levelname, record.levelname), "logger": record.name},
            "process": {"pid": record.process, "thread": {"name": record.threadName}},
            "service": {"name": "effect-ai", "version": VERSION},
            "message": record.getMessage(),
        }
        request_id = REQUEST_ID.get()
        if request_id:
            doc["request_id"] = request_id
        if record.exc_info:
            doc["error"] = {"type": record.exc_info[0].__name__, "message": str(record.exc_info[1]),
                            "stack_trace": self.formatException(record.exc_info)}
        doc["ecs"] = {"version": "8.11"}
        return json.dumps(doc, ensure_ascii=False, default=str)
QUIET_LOGGERS = ("httpx", "httpcore", "openai", "langsmith")   # one INFO line per outgoing HTTP call


class _RmaHandler(logging.StreamHandler):
    """Marker type so create_app() adds the handler once."""


def configure_logging():
    """Without this, uvicorn configures only its own loggers: rma_agent/server INFO lines are dropped and
    warnings reach stderr with no time, level or module. RMA_LOG_LEVEL (default INFO) sets the level,
    RMA_LOG_FORMAT the shape: text (default) or json (one JSON object per line, for the cluster)."""
    name = os.environ.get("RMA_LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelName(name)
    if not isinstance(level, int):
        level, bad = logging.INFO, name
    else:
        bad = None
    shape = os.environ.get("RMA_LOG_FORMAT", "text").strip().lower()
    formatter = EcsJsonFormatter() if shape == "json" else KstFormatter(LOG_FORMAT)
    root = logging.getLogger()
    if not any(isinstance(h, _RmaHandler) for h in root.handlers):
        root.addHandler(_RmaHandler())
    for handler in root.handlers:
        if isinstance(handler, _RmaHandler):
            handler.setFormatter(formatter)
    root.setLevel(level)
    for uv in ("uvicorn", "uvicorn.error", "uvicorn.access"):   # same shape for uvicorn's own lines
        for handler in logging.getLogger(uv).handlers:
            handler.setFormatter(formatter)
    # uvicorn's access line is written outside the request, so it cannot carry the request id or the duration:
    # RequestContextMiddleware writes the access line instead
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    for quiet in QUIET_LOGGERS:
        logging.getLogger(quiet).setLevel(max(level, logging.WARNING))
    if bad:
        log.warning("RMA_LOG_LEVEL=%s is not a log level; using INFO", bad)
    if shape not in ("text", "json"):
        log.warning("RMA_LOG_FORMAT=%s is not text or json; using text", shape)


# ---------- access log
access_log = logging.getLogger("rma_server.access")
HEALTH_PATHS = frozenset(f"{BASE}/{p}" for p in ("live", "ready", "status", "health"))


class RequestContextMiddleware:
    """Sets the request id for every log line of the request, returns it in X-Request-ID and writes one access
    line `POST /ai/v1/analyses 202 35ms` (path only: no query string). Successful status checks (Kubernetes probes
    every 5-10 s, Spring's GET /api/ai/health for the screen banner every 60 s) are not written; failures are."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers") or []).get(REQUEST_ID_HEADER.lower().encode(), b"")
        request_id = accept_or_create_request_id(incoming.decode("latin-1"))
        token = REQUEST_ID.set(request_id)
        status = {"code": 500}
        started = time.perf_counter()

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                message["headers"] = [*message.get("headers", []),
                                      (REQUEST_ID_HEADER.lower().encode(), request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            log.exception("unhandled error on %s", scope["path"])   # here, so the line has the request id
            raise
        finally:
            if not (status["code"] == 200 and scope["path"] in HEALTH_PATHS):
                access_log.info("%s %s %d %dms", scope["method"], scope["path"], status["code"],
                                (time.perf_counter() - started) * 1000)
            REQUEST_ID.reset(token)


# ---------- app
def create_app(secret=..., runner=None):
    """secret: Spring's jwt.secret, None to skip the token check, default from the environment.
    runner: analysis function (tests pass a fake); default rma_agent.run_analysis."""
    configure_logging()
    secret = _secret_from_env() if secret is ... else secret
    jobs = Jobs(runner or rma_agent.run_analysis)
    @asynccontextmanager
    async def lifespan(app):
        # Load the DB, case library and intake index before the first request (first classify was ~2.9 s cold).
        try:
            rma_agent.refresh_cases(reason="startup")
            from rma_agent.agents.classifier import get_classifier
            get_classifier()
            from rma_agent import rag
            rag.build_in_background()   # chat retrieval index (about 3 s from the embedding cache, 30 s without)
        except Exception:  # still start; /health shows db down and calls return SERVICE_UNAVAILABLE
            log.exception("warm-up failed")
        try:  # safety net for POST /cases/refresh: reload when the source tables changed (RMA_REFRESH_CHECK_S)
            from rma_agent.agents import runtime

            def on_change():
                rma_agent.refresh_cases(reason="periodic check: source changed")
                from rma_agent import rag
                rag.build_in_background()
            runtime.watch(on_change)
        except Exception:
            log.exception("periodic refresh check not started")
        try:
            from rma_agent import privacy
            privacy.warm_up()           # PII model for masking customer text (fails closed: LLM calls are skipped)
        except Exception:
            log.exception("PII model not loaded; customer text will not be sent to the LLM")
        yield

    app = FastAPI(title="E!ffect RMA AI", version=VERSION, lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    app.state.jobs = jobs
    auth = [Depends(_auth_dependency(secret))]

    @app.exception_handler(RmaAgentError)
    async def agent_error(request, exc):
        return JSONResponse(exc.body(), status_code=exc.http_status)

    @app.exception_handler(ApiError)
    async def api_error(request, exc):
        return JSONResponse(exc.body, status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        return JSONResponse({"detail": f"요청 형식 오류: {where} {first.get('msg', '')}".strip(), "code": "INVALID_INPUT"},
                            status_code=400)

    @app.exception_handler(Exception)
    async def internal(request, exc):   # already logged with the request id by RequestContextMiddleware
        return JSONResponse({"detail": "AI 서버 내부 오류", "code": "INTERNAL_ERROR"}, status_code=500)

    @app.post(f"{BASE}/classify", dependencies=auth)
    def classify(req: ClassifyRequest):
        out = rma_agent.classify(req.raw_text, detection_stage=req.detection_stage,
                                 part_no=req.reported_part_no or req.part_no, customer_id=req.customer_id,
                                 as_of=req.as_of)
        return {"request_id": REQUEST_ID.get(), **({"rma_id": req.rma_id} if req.rma_id else {}),
                **out}

    @app.post(f"{BASE}/triage", dependencies=auth)
    def triage(req: TriageRequest):
        return rma_agent.triage(req.rma_id, as_of=req.as_of)

    @app.post(f"{BASE}/analyses", dependencies=auth, status_code=202)
    def start_analysis(req: AnalysisRequest):
        opts = req.options
        if opts.mode not in ("A", "B"):
            raise ApiError(400, "INVALID_INPUT", f"mode는 A 또는 B입니다: {opts.mode!r}")
        if not 1 <= opts.top_k <= 10:
            raise ApiError(400, "INVALID_INPUT", f"top_k는 1~10입니다: {opts.top_k!r}")
        as_of = rma_agent.analysis_as_of(req.rma_id, req.as_of)  # 404/422 now, not as a FAILED job
        job, _ = jobs.submit(req.rma_id, as_of, opts.mode, opts.top_k, opts.include_drafts)
        return {"analysis_id": job["analysis_id"], "rma_id": job["rma_id"], "as_of": as_of, "status": job["status"],
                "created_at": job["created_at"], "poll_after_ms": POLL_AFTER_MS}

    @app.get(f"{BASE}/analyses/{{analysis_id}}", dependencies=auth)
    def get_analysis(analysis_id: str):
        view = jobs.view(analysis_id)
        if view is None:
            raise ApiError(404, "ANALYSIS_NOT_FOUND", f"분석 {analysis_id}을(를) 찾을 수 없습니다")
        return view

    @app.post(f"{BASE}/followups", dependencies=auth)
    def follow_up(req: FollowUpRequest):
        # 버튼 호출: 작업 목록 없이 바로 응답한다 (그래프는 2노드, LLM 1회)
        return rma_agent.run_follow_up(req.rma_id, req.cause_code, as_of=req.as_of)

    @app.get(f"{BASE}/claims/{{rma_id}}/similar", dependencies=auth)
    def similar(rma_id: str, as_of: str | None = None, limit: int = 5):
        return rma_agent.similar_cases(rma_id, as_of=as_of, limit=limit)

    @app.post(f"{BASE}/chat", dependencies=auth)
    def chat(req: ChatRequest):
        # Agent panel question: answered right away (one LLM call, 12 s limit; Spring waits 20 s)
        return rma_agent.chat(req.model_dump())

    @app.post(f"{BASE}/cases/refresh", dependencies=auth)
    def refresh(req: RefreshRequest | None = None):
        count = rma_agent.refresh_cases()
        from rma_agent import rag
        rag.build_in_background()
        return {"rma_id": req.rma_id if req else None, "indexed": True, "case_count": count}

    def _weights(raw):
        if raw is None:
            return None
        try:
            weights = json.loads(raw)
        except ValueError:
            raise ApiError(400, "INVALID_INPUT", f"weights는 JSON 객체입니다: {raw!r}")
        if not isinstance(weights, dict):
            raise ApiError(400, "INVALID_INPUT", f"weights는 JSON 객체입니다: {raw!r}")
        return weights

    @app.get(f"{BASE}/priority/patterns", dependencies=auth)
    def patterns(as_of: str | None = None, limit: int | None = Query(default=None, ge=1),
                 weights: str | None = None):
        return rma_agent.pattern_priority(as_of=as_of, weights=_weights(weights), limit=limit)

    @app.get(f"{BASE}/priority/responses", dependencies=auth)
    def responses(as_of: str | None = None, limit: int | None = Query(default=None, ge=1),
                  weights: str | None = None):
        return rma_agent.response_priority(as_of=as_of, weights=_weights(weights), limit=limit)

    # Kubernetes probes and status (issue #21): liveness answers without touching anything, readiness checks the DB
    # only, the detailed state (RAG, masking, models, refresh) is computed only when someone asks (/status).
    @app.get(f"{BASE}/live")
    def live():
        return {"status": "ok"}

    @app.get(f"{BASE}/health/pnp")
    def health_pnp():
        from pathlib import Path
        from rma_agent import domain_profile, policy, privacy
        from rma_agent.agents.llm import model_name
        checks = {}
        ok = True
        try:
            prof = domain_profile.get_profile()
            checks["profile"] = {
                "ok": True,
                "domain_name": prof.get("domain_name"),
                "rules_version": prof.get("rules_version"),
                "viewer": prof.get("viewer", "none"),
                "defect_majors_count": len(prof.get("defect_majors") or []),
                "protected_patterns_count": len(prof.get("protected_patterns") or []),
            }
        except Exception as exc:
            ok = False
            checks["profile"] = {"ok": False, "error": str(exc)}
        try:
            pol = policy.get_policy()
            checks["policy"] = {"ok": True, "version": pol.get("version"), "roles": sorted((pol.get("roles") or {}).keys())}
        except Exception as exc:
            ok = False
            checks["policy"] = {"ok": False, "error": str(exc)}
        checks["llm"] = {"configured": bool(model_name()), "model": model_name() or "off"}
        checks["masking"] = privacy.status()
        sop_path = Path(__file__).resolve().parents[1] / "data" / "pnp_sop_docs.json"
        checks["sop_overlay"] = {"exists": sop_path.exists()}
        return {"ok": ok, "checks": checks}

    @app.get(f"{BASE}/pnp/profile", dependencies=auth)
    def pnp_profile():
        from rma_agent import domain_profile
        prof = domain_profile.get_profile()
        return {
            "domain_name": prof.get("domain_name"),
            "rules_version": prof.get("rules_version"),
            "viewer": prof.get("viewer", "none"),
            "defect_majors": [m[0] for m in (prof.get("defect_majors") or [])],
            "stage_names": prof.get("stage_names") or {},
            "industry_names": prof.get("industry_names") or {},
        }

    @app.get(f"{BASE}/ready")
    def ready():
        from fastapi.responses import JSONResponse
        from rma_agent.agents.runtime import get_runtime
        try:
            get_runtime().conn.execute("select 1").fetchone()
            return {"status": "ok", "db": "ok"}
        except Exception:
            return JSONResponse(status_code=503, content={"status": "unavailable", "db": "down"})

    def status():
        from rma_agent.agents import graph
        from rma_agent.agents.graph import RULES_VERSION
        from rma_agent.agents.llm import model_name
        from rma_agent.agents.runtime import get_runtime
        try:
            get_runtime().conn.execute("select 1").fetchone()
            db = "ok"
        except Exception:
            db = "down"
        llm = "ok" if model_name() else "off"   # off: no model or key configured, sentences use templates
        from rma_agent import rag
        from rma_agent import privacy, ranker, similar_rank
        from rma_agent.agents import runtime
        return {"status": "ok" if db == "ok" else "degraded", "db": db, "llm": llm, "rag": rag.status(),
                "rag_store": rag.store_status(), "rag_store_fallbacks": rag.store_fallbacks(),
                "refresh": runtime.watch_status(), "cause_ranker": ranker.status(), "similar_model": similar_rank.status(),
                "masking": privacy.status(), "tracing": graph.tracing_status(), "version": VERSION, "rules": RULES_VERSION}

    app.get(f"{BASE}/status")(status)
    app.get(f"{BASE}/health")(status)   # same body, kept for Spring and the probes until they move to /live, /ready

    return app
