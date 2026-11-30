"""The standalone FastAPI app over ``Gateway.ask()`` (Phase 1).

``create_app`` takes an injectable ``ask`` callable — the composition-root
pattern the pipeline already uses (``PipelineDeps``). The default wraps a real
:class:`~hdh.modules.agent.pipeline.Gateway`; tests pass a fake, so the HTTP
surface is exercised without an Anthropic key or a live model.

The response is exactly what a front door needs, and no more — the answer, the
classified intent, the grounding verdict, token usage, and the trace id the
whole run can be inspected by (``hdh trace show <id>``).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

#: An agent backend: (question, thread_id, identity[, want_spoken]) → answer dict.
#: `...` so a backend may accept the optional `want_spoken` keyword (the endpoint
#: passes it only when TTS is on, keeping the 3-arg fakes valid).
AskFn = Callable[..., dict]
#: A streaming backend: (question, thread_id, identity[, want_spoken]) → ("stage"|"answer"|"error", payload).
StreamFn = Callable[..., Iterator[tuple[str, dict]]]
#: A note-ingest backend: (mrn, filename, content_type, data, identity) → result dict.
IngestFn = Callable[[str, str, str, bytes, Any], dict]

#: Internal pipeline stage → the phrase a person reads while they wait. Anything
#: not here (e.g. "gateway" bookkeeping) passes through title-cased.
_STAGE_LABELS = {
    "guardrails": "Checking the question…",
    "intent": "Thinking…",
    "tool-executor": "Fetching data…",
    "assembler": "Assembling the answer…",
    "validator": "Checking the answer…",
}


def _label(stage: str) -> str:
    """The human-facing label for a pipeline stage."""
    return _STAGE_LABELS.get(stage, stage.replace("-", " ").replace("_", " ").capitalize())


def _sse(event: str, data: dict) -> str:
    """One Server-Sent Events frame."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _new_thread_id() -> str:
    """A fresh conversation-thread id for a run that names no thread."""
    import uuid

    return str(uuid.uuid4())


def _ask_kwargs(body: AskRequest) -> dict:
    """The optional agent-backend kwargs a request carries, included only when
    set — so a 3-arg test backend is called with three args, and the real
    gateway (which accepts the extras) gets them when present."""
    extra: dict = {}
    if body.want_spoken:
        extra["want_spoken"] = True
    if body.mrn:
        extra["mrn"] = body.mrn
    return extra


def _patient_context(mrn: str) -> str:
    """One history line seeding the agent's active-patient context — the UI's
    selected patient. It is replayed to the guard/intent/executor like any prior
    turn, so 'this patient' and `use_last_dictation(mrn)` resolve unambiguously
    without changing the pipeline."""
    return (
        f"Context: the clinician has patient MRN {mrn} open. "
        f"Resolve 'the patient'/'this patient' to MRN {mrn} unless another is named."
    )


class AskRequest(BaseModel):
    """One question for the agent, optionally within an existing thread."""

    question: str = Field(min_length=1, description="A clinical question for the agent.")
    thread_id: str | None = Field(
        default=None,
        description="The conversation thread to file this run under; a new one is started if omitted.",
    )
    want_spoken: bool = Field(
        default=False,
        description="Also return a concise, grounded `spoken` rendering to voice (set when TTS is on).",
    )
    mrn: str | None = Field(
        default=None,
        description="The UI's selected patient; seeds the agent's active-patient context for this turn.",
    )


class AskResponse(BaseModel):
    """What a front door needs: the answer and the seam around it."""

    answer: str
    status: str  # validated | unvalidated | rejected
    spoken: str | None = None  # concise grounded rendering to voice, when requested
    intent: dict[str, Any] | None = None
    verdict: dict[str, Any] | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    trace_id: str
    thread_id: str  # the thread this run was filed under


class PatientInfo(BaseModel):
    """A patient card for the UI's selected-patient context — just enough to
    confirm and display the active patient, no chart contents."""

    mrn: str
    name: str
    age: int | None = None
    sex: str | None = None


class NoteVerdict(BaseModel):
    """One reconciliation outcome from charting an uploaded note."""

    action: str  # new | confirmed | review | skipped
    kind: str
    detail: str


class UploadResult(BaseModel):
    """What charting an uploaded note did — mirrors a dictated note's outcome."""

    mrn: str
    visit_id: int
    created_visit: bool
    needs_review: bool
    chars: int  # characters transcribed
    verdicts: list[NoteVerdict] = Field(default_factory=list)


class DictationIn(BaseModel):
    """A finished transcript to persist as the provider's current dictation.

    The media service is stateless, so the UI posts what it produced here the
    moment recording stops. ``segments`` is the media service's diarized output,
    stored opaquely (no coupling to its exact schema).
    """

    text: str = Field(min_length=1, description="The full transcript text.")
    mrn: str | None = Field(default=None, description="Patient to bind to, when a chart is open.")
    visit_id: int | None = Field(default=None, description="Encounter to bind to, if known.")
    source: str = Field(
        default="dictation", description="How it was captured: dictation | encounter | upload."
    )
    segments: list[dict[str, Any]] | None = Field(
        default=None, description="Diarized segments from the media service."
    )
    model: str | None = Field(default=None, description="The STT model that produced the transcript.")
    duration_s: float | None = Field(default=None, description="Audio duration in seconds, if known.")
    needs_review: bool = Field(default=False, description="Any low-confidence segment flagged for review.")


class SavedDictation(BaseModel):
    """The acknowledgement of a persisted dictation — no transcript body."""

    dictation_id: int
    created_at: str | None = None
    source: str
    mrn: str | None = None
    patient_id: int | None = None
    visit_id: int | None = None
    summary: str | None = None
    model: str | None = None
    duration_s: float | None = None
    needs_review: bool = False
    chars: int = 0


class DictationDetail(SavedDictation):
    """A dictation with its transcript body — what "the last dictation" resolves
    to and what the agent reads to chart from."""

    text: str = ""
    segments: list[dict[str, Any]] | None = None
    speakers: list[str] = Field(default_factory=list)


class ThreadRun(BaseModel):
    """One run (a single question/answer exchange) within a thread."""

    conversation_id: str
    started_at: str
    title: str
    turns: int


class ThreadSummary(BaseModel):
    """A conversation thread: a group of runs, for the foldable history tree."""

    thread_id: str
    title: str
    started_at: str  # of the most recent run
    runs: list[ThreadRun] = Field(default_factory=list)


class ConversationSummary(BaseModel):
    """One past conversation, for the history sidebar."""

    conversation_id: str
    started_at: str
    title: str
    turns: int
    input_tokens: int = 0
    output_tokens: int = 0


class TranscriptTurn(BaseModel):
    """One question/answer in a conversation transcript."""

    turn_index: int
    question: str
    answer: str | None = None
    status: str
    input_tokens: int = 0
    output_tokens: int = 0


class Conversation(BaseModel):
    """A conversation's full transcript."""

    conversation_id: str
    started_at: str
    model: str | None = None
    turns: list[TranscriptTurn] = Field(default_factory=list)


#: The trace-store ``source`` the API tags its runs with — what distinguishes a
#: UI conversation from a CLI or eval run, and what the history endpoints show.
UI_SOURCE = "ui"


def _status_of(state: dict) -> str:
    """The turn's outcome, in the trace store's own vocabulary."""
    if state.get("rejected"):
        return "rejected"
    if state.get("failed"):
        return "unvalidated"
    return "validated"


def _normalize(state: dict, run_id: str, thread_id: str) -> dict:
    """The pipeline state, reduced to the seam a front door consumes."""
    from hdh.modules.agent.pipeline import Gateway

    return {
        "answer": Gateway.answer_of(state),
        "status": _status_of(state),
        "spoken": state.get("spoken") or None,
        "intent": state.get("intent"),
        "verdict": state.get("verdict"),
        "usage": state.get("usage") or {},
        "trace_id": run_id[:8],
        "thread_id": thread_id,
    }


def _gateway_ask(*, db_path: str, model: str | None) -> AskFn:
    """The default ``ask``: one traced run per question through the real agent.

    A fresh session and gateway per request keeps the app stateless; multi-turn
    conversations (one run, many turns) arrive with the history phase. The DB
    is resolved the same way the CLI resolves it — ``HDH_DB_URL`` first, then
    the SQLite file — so the API and the terminal see one chart.
    """

    def ask(
        question: str,
        thread_id: str | None = None,
        identity=None,
        want_spoken: bool = False,
        mrn: str | None = None,
    ) -> dict:
        from hdh.core.models import get_engine, get_session
        from hdh.modules.agent.pipeline import Gateway

        # This app IS the composition root for its HTTP surface; the session is
        # request-scoped and cannot be injected from outside (mirrors
        # fhir_api.create_app).
        session = get_session(get_engine(db_path))  # quality: allow(dependency-injection)
        try:
            gateway = Gateway(session, model=model, source="ui", identity=identity, thread_id=thread_id)
            if mrn:
                gateway.history.append(_patient_context(mrn))  # the UI's selected patient
            state = gateway.ask(question, want_spoken=want_spoken)
            return _normalize(state, gateway.run_id, thread_id or gateway.run_id)
        finally:
            session.close()

    return ask


def _gateway_stream(*, db_path: str, model: str | None) -> StreamFn:
    """The default streaming backend: run the gateway on a worker thread and
    relay its stage callbacks live, then the validated answer.

    The pipeline is synchronous (``graph.invoke``), so the work runs on a
    thread whose ``trace`` callback pushes stage events onto a queue; this
    generator drains the queue as they arrive and yields the final answer once
    the thread finishes. Stages stream live; the *answer* is only emitted after
    the response validator has passed — the grounding guarantee, unchanged.
    """

    def stream(
        question: str,
        thread_id: str | None = None,
        identity=None,
        want_spoken: bool = False,
        mrn: str | None = None,
    ) -> Iterator[tuple[str, dict]]:
        import queue
        import threading

        events: queue.Queue = queue.Queue()
        done = object()
        outcome: dict[str, dict] = {}

        def trace(stage: str, message: str) -> None:
            events.put(("stage", {"stage": stage, "label": _label(stage), "detail": message}))

        def work() -> None:
            from hdh.core.models import get_engine, get_session
            from hdh.modules.agent.pipeline import Gateway

            # request-scoped session, on this worker thread; see _gateway_ask.
            session = get_session(get_engine(db_path))  # quality: allow(dependency-injection)
            try:
                gateway = Gateway(
                    session, model=model, source="ui", identity=identity, trace=trace, thread_id=thread_id
                )
                if mrn:
                    gateway.history.append(_patient_context(mrn))  # the UI's selected patient
                outcome["answer"] = _normalize(
                    gateway.ask(question, want_spoken=want_spoken),
                    gateway.run_id,
                    thread_id or gateway.run_id,
                )
            except Exception as error:  # noqa: BLE001 - surfaced to the client as an error event
                outcome["error"] = {"detail": f"{type(error).__name__}: {error}"}
            finally:
                session.close()
                events.put(done)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        while True:
            item = events.get()
            if item is done:
                break
            yield item
        worker.join()
        yield ("error", outcome["error"]) if "error" in outcome else ("answer", outcome["answer"])

    return stream


def _default_store():
    """The trace store the CLI writes to — the conversation-history backbone."""
    from hdh.modules.agent.pipeline.gateway import default_trace_url
    from hdh.modules.agent.pipeline.tracing import TraceStore

    return TraceStore(default_trace_url())


def _default_patients(db_path: str):
    """The default patient-lookup backend: resolve a patient by MRN for the UI's
    selected-patient context. Read-only, request-scoped session per call (mirrors
    _gateway_ask); returns a compact card or None when the MRN names no patient."""

    def lookup(mrn: str, identity=None) -> dict | None:
        from hdh.core.models import Patient, get_engine, get_session

        session = get_session(get_engine(db_path))  # quality: allow(dependency-injection)
        try:
            patient = session.query(Patient).filter(Patient.mrn == mrn).first()
            if patient is None:
                return None
            return {
                "mrn": patient.mrn,
                "name": patient.display_name,
                "age": patient.age,
                "sex": patient.sex.value if patient.sex else None,
            }
        finally:
            session.close()

    return lookup


def _default_appointment_actions(db_path: str):
    """The default backend behind the public ``/appointments/action/{token}``
    link: open a request-scoped session and apply the signed action to the named
    appointment. Returns an ``ActionResult`` the endpoint renders; a fake is
    injected in tests so the HTML surface is exercised with no chart."""
    from hdh.modules.scheduling.actions import apply_token_action

    def apply(token: str):
        from hdh.core.models import get_engine, get_session

        session = get_session(get_engine(db_path))  # quality: allow(dependency-injection)
        try:
            return apply_token_action(session, token)
        finally:
            session.close()

    return apply


def _default_inbound(db_path: str):
    """The default backend behind the public ``POST /appointments/inbound``
    webhook: open a request-scoped session and hand one SNS payload to the
    inbound handler, which parses the delivered email and applies the patient's
    reply (cancel / reschedule / review) through the audited path. The S3 fetch
    seam is wired to the real client; a fake backend is injected in tests so the
    HTTP surface is exercised with no AWS and no chart."""
    from hdh.modules.scheduling.inbound import handle_inbound, s3_fetch_raw

    def handle(payload: dict) -> dict:
        from hdh.core.models import get_engine, get_session

        session = get_session(get_engine(db_path))  # quality: allow(dependency-injection)
        try:
            outcome = handle_inbound(session, payload, fetch_raw=s3_fetch_raw)
            return {"ok": outcome.ok, "action": outcome.action, "appointment_id": outcome.appointment_id}
        finally:
            session.close()

    return handle


def _action_page(result) -> str:
    """A tiny self-contained confirmation page for a link action — no SPA, no
    styling framework, readable on a phone from an email client."""
    import html as _html

    tone = "#0a7d33" if result.ok else "#a1242b"
    detail = f"<p>{_html.escape(result.detail)}</p>" if result.detail else ""
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{_html.escape(result.headline)}</title>"
        "<style>body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:0;"
        "background:#f5f6f8;color:#1b1f24}main{max-width:32rem;margin:4rem auto;padding:2rem;"
        "background:#fff;border-radius:12px;box-shadow:0 1px 4px rgba(0,0,0,.08)}"
        f"h1{{font-size:1.4rem;color:{tone};margin:0 0 .75rem}}p{{line-height:1.5}}</style></head>"
        f"<body><main><h1>{_html.escape(result.headline)}</h1>{detail}"
        "<p style='color:#6b7280;font-size:.85rem'>HdH Family Medicine</p></main></body></html>"
    )


def _default_dictations(db_path: str, model: str | None):
    """The default dictation backend: persists transcripts into the hdh DB and
    generates a summary (design media-io-service.md §3). Lives in comprehension
    (the owning module); imported lazily so the agent_api has no hard dependency
    on it at import time, exactly as ``note_ingest`` is."""
    from hdh.modules.comprehension.dictations import dictation_backend

    return dictation_backend(db_path=db_path, model=model)


def _conversation_summaries(store, limit: int) -> list[dict]:
    """The UI's past conversations, newest first. Over-fetches then filters to
    ``source == 'ui'`` so CLI and eval runs never show in the UI's history."""
    rows = [r for r in store.recent_runs(limit=max(limit * 4, limit)) if r.get("source") == UI_SOURCE]
    return [
        {
            "conversation_id": r["run_id"],
            "started_at": r["started_at"],
            "title": (r.get("title") or "").strip() or "(no question)",
            "turns": r["turns"],
            "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"],
        }
        for r in rows[:limit]
    ]


def _thread_tree(store, limit: int) -> list[dict]:
    """The UI's history as a thread tree: threads newest-first, each with its
    runs newest-first. A run with no thread_id (from before threads existed) is
    its own single-run thread, so old history still appears."""
    rows = [r for r in store.recent_runs(limit=max(limit * 8, limit)) if r.get("source") == UI_SOURCE]
    threads: dict[str, dict] = {}
    for r in rows:  # recent_runs is newest-first
        tid = r.get("thread_id") or r["run_id"]
        run = {
            "conversation_id": r["run_id"],
            "started_at": r["started_at"],
            "title": (r.get("title") or "").strip() or "(no question)",
            "turns": r["turns"],
        }
        thread = threads.get(tid)
        if thread is None:
            # first (newest) run of the thread seen → it titles and dates it
            threads[tid] = {
                "thread_id": tid,
                "title": run["title"],
                "started_at": run["started_at"],
                "runs": [run],
            }
        else:
            thread["runs"].append(run)
    return list(threads.values())[:limit]


def _transcript(store, conversation_id: str) -> dict | None:
    """One conversation's transcript, or None if it is not a UI conversation."""
    detail = store.run_detail(conversation_id)
    if detail is None or detail.get("source") != UI_SOURCE:
        return None
    return {
        "conversation_id": detail["run_id"],
        "started_at": detail["started_at"],
        "model": detail.get("model"),
        "turns": [
            {
                "turn_index": t["turn_index"],
                "question": t["question"],
                "answer": t["answer"],
                "status": t["status"],
                "input_tokens": t["input_tokens"],
                "output_tokens": t["output_tokens"],
            }
            for t in detail["turns"]
        ],
    }


def _spa_dir(web_dist: str | None):
    """The built SPA directory to serve, or None if there is nothing to serve.

    An explicit path wins; otherwise the repo's ``web/dist`` (present once
    ``npm run build`` has run). Absent — an unbuilt checkout, or a pip install
    without the frontend — the API simply serves no SPA, which is fine: the
    JSON/SSE endpoints stand on their own.
    """
    from pathlib import Path

    candidate = Path(web_dist) if web_dist else Path(__file__).resolve().parents[4] / "web" / "dist"
    return candidate if (candidate / "index.html").is_file() else None


def create_app(  # quality: allow(no-god-class) — composition-root injectables + config, each distinct
    ask: AskFn | None = None,
    *,
    stream: StreamFn | None = None,
    store: Any = None,
    ingest: IngestFn | None = None,
    dictations: Any = None,
    patients: Any = None,
    appointment_actions: Any = None,
    appointment_inbound: Any = None,
    authenticator: Any = None,
    db_path: str = "family_medicine.db",
    model: str | None = None,
    web_dist: str | None = None,
):
    """Build the agent HTTP app.

    ``ask`` / ``stream`` override the agent backend (tests inject fakes); by
    default both are real gateways bound to ``db_path`` / ``HDH_DB_URL``.
    ``authenticator`` verifies a request's token into an Identity; the default
    verifies a provider-realm Keycloak token via JWKS. Every data endpoint
    requires a valid token (401 otherwise); ``/health`` and the SPA are open.
    ``dictations`` is the saved-transcript backend behind ``/dictations`` (a
    fake in tests; the default persists into the hdh DB and summarizes).
    ``web_dist`` points at the built React SPA to serve at ``/``.
    """
    from hdh.modules.agent_api.auth import AuthError, keycloak_authenticator
    from hdh.modules.agent_api.notes import NoteError, note_ingest
    from hdh.modules.comprehension.dictations import DictationError, DictationInput

    run_ask: AskFn = ask or _gateway_ask(db_path=db_path, model=model)
    run_stream: StreamFn = stream or _gateway_stream(db_path=db_path, model=model)
    run_ingest: IngestFn = ingest or note_ingest(db_path=db_path, model=model)
    dictation_store = dictations or _default_dictations(db_path, model)
    patient_lookup = patients or _default_patients(db_path)
    apply_action = appointment_actions or _default_appointment_actions(db_path)
    handle_inbound_reply = appointment_inbound or _default_inbound(db_path)
    history = store or _default_store()
    authenticate = authenticator or keycloak_authenticator()

    app = FastAPI(
        title="HDH Agent API",
        version="0.1.0",
        summary="The hdh agent, over HTTP — one agent, three front doors (#88).",
    )

    def require_identity(authorization: str | None = Header(default=None)):
        """Every data endpoint's gate: a valid provider-realm token → Identity,
        or 401. This is where provider/patient realm separation is enforced."""
        try:
            return authenticate(authorization)
        except AuthError as err:
            raise HTTPException(status_code=401, detail=str(err)) from None

    @app.get("/health")
    def health() -> dict:
        """Liveness — open (no token): a proxy probes it, and the SPA must load
        before anyone can sign in."""
        return {"status": "ok", "service": "hdh-agent-api", "version": app.version}

    @app.get("/me")
    def me(identity=Depends(require_identity)) -> dict:
        """Who is signed in — the verified provider-realm identity."""
        return {
            "subject": identity.subject,
            "username": identity.username,
            "roles": sorted(identity.roles),
        }

    @app.get("/patients/{mrn}", response_model=PatientInfo)
    def get_patient(mrn: str, identity=Depends(require_identity)) -> Any:
        """Resolve the UI's selected patient by MRN — a small card to confirm and
        display the active patient. 404 when the MRN names no patient."""
        card = patient_lookup(mrn, identity=identity)
        if card is None:
            raise HTTPException(status_code=404, detail=f"no patient with MRN {mrn}")
        return card

    @app.post("/ask", response_model=AskResponse)
    def ask_endpoint(body: AskRequest, identity=Depends(require_identity)) -> dict:
        """Ask the agent one question; get a grounded, validated answer.

        Runs the full pipeline — the same one the CLI runs — so the answer is
        topic-gated, grounded in tool evidence, and checked by the response
        validator before it is returned. Attributed to the signed-in provider.
        """
        question = body.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="question must not be empty")
        thread_id = body.thread_id or _new_thread_id()
        # Pass optional kwargs only when set, so an injected 3-arg test backend
        # (the established fake shape) keeps working unchanged.
        return run_ask(question, thread_id, identity, **_ask_kwargs(body))

    @app.post("/ask/stream")
    def ask_stream(body: AskRequest, identity=Depends(require_identity)) -> Any:
        """Ask the agent, streamed. Server-Sent Events: ``stage`` frames as the
        agent works (thinking, fetching data, assembling, checking), then one
        ``answer`` frame with the validated result — or an ``error`` frame.

        The answer is emitted only after the response validator passes; the
        stages are the live progress, not ungrounded draft text.
        """
        question = body.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="question must not be empty")
        thread_id = body.thread_id or _new_thread_id()
        extra = _ask_kwargs(body)

        def frames() -> Iterator[str]:
            for event, data in run_stream(question, thread_id, identity, **extra):
                yield _sse(event, data)

        return StreamingResponse(frames(), media_type="text/event-stream")

    @app.post("/notes/upload", response_model=UploadResult)
    def upload_note(
        mrn: str = Form(...),
        file: UploadFile = File(...),
        identity=Depends(require_identity),
    ) -> Any:
        """Upload a note (handwritten/scanned/text) onto a patient's chart.

        It is transcribed to text and run through the SAME comprehension path a
        dictated note takes — charted as history, with reconciliation verdicts;
        an ambiguous value reaches review, not a guess. Never a lab-result feed
        or an order. Attributed to the signed-in provider.
        """
        data = file.file.read()
        if not data:
            raise HTTPException(status_code=422, detail="empty file")
        try:
            return run_ingest(
                mrn, file.filename or "note", file.content_type or "application/octet-stream", data, identity
            )
        except NoteError as err:
            raise HTTPException(status_code=422, detail=str(err)) from None

    @app.get("/threads", response_model=list[ThreadSummary])
    def threads(limit: int = 30, identity=Depends(require_identity)) -> Any:
        """The caller's conversation threads, newest first — each a group of
        runs for the foldable history tree. Scoped to this UI's runs (trace
        source ``ui``); CLI and eval runs are not shown."""
        return _thread_tree(history, max(1, min(limit, 100)))

    @app.get("/conversations", response_model=list[ConversationSummary])
    def conversations(limit: int = 20, identity=Depends(require_identity)) -> Any:
        """Flat list of the caller's runs, newest first (kept for programmatic
        callers; the UI uses the threaded /threads tree)."""
        return _conversation_summaries(history, max(1, min(limit, 100)))

    @app.get("/conversations/{conversation_id}", response_model=Conversation)
    def conversation(conversation_id: str, identity=Depends(require_identity)) -> Any:
        """One conversation's transcript: each turn's question, answer and status."""
        transcript = _transcript(history, conversation_id)
        if transcript is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        return transcript

    @app.post("/dictations", response_model=SavedDictation)
    def save_dictation_endpoint(body: DictationIn, identity=Depends(require_identity)) -> Any:
        """Persist a finished transcript as the provider's current dictation.

        The media service is stateless; the UI posts here the moment recording
        stops (design media-io-service.md §3). The transcript is stored as PHI,
        a summary is generated, and it becomes "the last dictation" the agent
        resolves for "update the chart now". This writes NOTHING to the chart —
        charting is a later, reviewed agent turn.
        """
        try:
            return dictation_store.save(
                DictationInput(
                    text=body.text,
                    mrn=body.mrn,
                    visit_id=body.visit_id,
                    source=body.source,
                    segments=body.segments,
                    stt_model=body.model,
                    duration_s=body.duration_s,
                    needs_review=body.needs_review,
                ),
                identity=identity,
            )
        except DictationError as err:
            raise HTTPException(status_code=422, detail=str(err)) from None

    @app.get("/dictations/current", response_model=DictationDetail)
    def current_dictation(mrn: str | None = None, identity=Depends(require_identity)) -> Any:
        """The signed-in provider's most recent dictation — "the last
        conversation". Narrowed to ``mrn`` when a chart is open. 404 if none."""
        latest = dictation_store.current(identity=identity, mrn=mrn)
        if latest is None:
            raise HTTPException(status_code=404, detail="no dictation for this provider")
        return latest

    @app.get("/dictations/{dictation_id}", response_model=DictationDetail)
    def get_dictation_endpoint(dictation_id: int, identity=Depends(require_identity)) -> Any:
        """One dictation's full transcript. Scoped to the signed-in provider:
        another provider's dictation is a 404, not a leak."""
        found = dictation_store.get(dictation_id, identity=identity)
        if found is None:
            raise HTTPException(status_code=404, detail="no such dictation")
        return found

    @app.get("/appointments/action/{token}")
    def appointment_action(token: str) -> Any:
        """Apply a signed Cancel / Reschedule / Confirm link from a reminder
        email. **Public** (no token): the patient is not a signed-in provider;
        authority comes from the HMAC-signed link itself, which names the one
        appointment and action and expires. Declared before the SPA mount so the
        static handler never swallows it. Returns a small HTML confirmation page.
        """
        from fastapi.responses import HTMLResponse

        result = apply_action(token)
        return HTMLResponse(_action_page(result), status_code=200 if result.ok else 400)

    @app.post("/appointments/inbound")
    async def appointment_inbound_webhook(request: Request) -> Any:
        """Receive a patient's appointment-email reply via SES→SNS. **Public**
        (no provider token): SNS cannot carry one; authenticity is the signed
        reply token inside the delivered email. SNS posts JSON with a
        ``text/plain`` content-type, so the body is read and decoded here rather
        than through request-model binding. Always answers 200 so SNS does not
        retry a message we have already consumed (a bad payload is reported in
        the body, not by a 4xx). Declared before the SPA mount so the static
        handler never swallows it."""
        raw = await request.body()
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return {"ok": False, "action": "invalid", "detail": "unparseable body"}
        if not isinstance(payload, dict):
            return {"ok": False, "action": "invalid", "detail": "expected a JSON object"}
        return handle_inbound_reply(payload)

    # The React SPA, served by this same runtime — mounted LAST so it catches
    # only what the API routes above did not (design: one runtime, one origin).
    spa = _spa_dir(web_dist)
    if spa is not None:
        from fastapi.staticfiles import StaticFiles

        app.mount("/", StaticFiles(directory=str(spa), html=True), name="spa")

    return app
