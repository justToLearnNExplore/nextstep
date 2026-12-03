"""NextStep backend (Cloud Run). Orchestrates the ADK agents and Gemini Computer Use, and serves
the family timeline."""

import asyncio
import logging
import time
from collections.abc import Awaitable
from typing import TypeVar

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Any
from starlette.types import ASGIApp, Receive, Scope, Send

from . import agent_loop, family
from .agents.assistants import GroceryList, Missed, read_grocery_list, summarise_missed
from .agents.explainer import explain_screen
from .agents.medicine_reader import read_medicine
from .agents.planner import plan_task
from .agents.scam_shield import check_message, check_screen
from .auth import current_user
from .config import settings
from .i18n import phrase
from .resilience import AIUnavailable
from .stt import transcribe
from .protocol import (
    ClientEvent,
    ConsentRequest,
    InstructRequest,
    ExplainRequest,
    FeedEvent,
    FeedResponse,
    InviteResponse,
    JoinRequest,
    JoinResponse,
    MedicineInfo,
    MedicineRequest,
    ProfileResponse,
    ProfileUpdate,
    ScamCheckRequest,
    ScamCheckResponse,
    ScreenScamRequest,
    ScreenExplanation,
    StartTaskRequest,
    StartTaskResponse,
    StepRequest,
    StepResponse,
    SttRequest,
    SttResponse,
)
from .store import Profile, TaskRecord, make_store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("nextstep")

app = FastAPI(title="NextStep", version="0.2.0")
store = make_store()


class StripApiPrefix:
    """Firebase Hosting forwards /api/** to this service unchanged; serve those as /**."""

    def __init__(self, inner: ASGIApp) -> None:
        self.inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/"):
            scope = dict(scope, path=scope["path"][4:], raw_path=scope["path"][4:].encode())
        await self.inner(scope, receive, send)


app.add_middleware(StripApiPrefix)

T = TypeVar("T")


@app.exception_handler(AIUnavailable)
async def ai_unavailable(_: Request, e: AIUnavailable) -> JSONResponse:
    """The phone turns these into a calm, spoken message instead of "something went wrong"."""
    log.warning("ai_unavailable kind=%s", e.kind)
    return JSONResponse(
        status_code=503,
        content={"detail": {"code": f"ai_{e.kind}", "retry_after": e.retry_after_s}},
        headers={"Retry-After": str(e.retry_after_s)},
    )


async def within(budget_s: float, work: Awaitable[T]) -> T:
    """Answer the phone before it gives up; a slow model becomes a "busy" response."""
    try:
        return await asyncio.wait_for(work, timeout=budget_s)
    except TimeoutError as e:
        raise AIUnavailable("busy", 30) from e


def senior(uid: str = Depends(current_user)) -> str:
    """Current senior; keeps "last active" fresh for the family view (at most once a minute)."""
    p = store.get_profile(uid)
    now = time.time()
    if p is None:
        store.put_profile(Profile(uid=uid))
    elif now - p.last_seen > 60:
        p.last_seen = now
        store.put_profile(p)
    return uid


def _task(task_id: str, user: str) -> TaskRecord:
    task = store.get(task_id)
    if task is None or task.user_id != user:
        raise HTTPException(404, "Task not found")
    return task


@app.get("/health")
@app.get("/healthz")  # local only: Cloud Run's front end reserves paths ending in "z"
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---- profile -----------------------------------------------------------------------------


@app.put("/v1/me", response_model=ProfileResponse)
def update_me(req: ProfileUpdate, uid: str = Depends(senior)) -> ProfileResponse:
    p = store.get_profile(uid) or Profile(uid=uid)
    p.display_name, p.language = req.display_name.strip(), req.language
    store.put_profile(p)
    return get_me(uid)


@app.get("/v1/me", response_model=ProfileResponse)
def get_me(uid: str = Depends(senior)) -> ProfileResponse:
    p = store.get_profile(uid) or Profile(uid=uid)
    viewers = [v.name or "Family member" for v in store.list_viewers(uid) if not v.revoked]
    return ProfileResponse(display_name=p.display_name, language=p.language, viewers=viewers)


# ---- tasks -------------------------------------------------------------------------------


@app.post("/v1/tasks", response_model=StartTaskResponse)
async def start_task(req: StartTaskRequest, user: str = Depends(senior)) -> StartTaskResponse:
    plan = await within(settings.agent_budget_s, plan_task(req.goal, req.language, req.screen, country=req.country))
    task = TaskRecord(user_id=user, goal=req.goal, language=req.language, plan=plan)
    skill = agent_loop.attach_skill(store, task)
    task.add_log("plan", summary=plan.summary, steps=plan.steps, refused=plan.refused,
                 skill_key=plan.skill_key, saved_routine=bool(skill))
    store.put(task)
    return StartTaskResponse(task_id=task.id, plan=plan, uses_saved_routine=bool(skill))


@app.post("/v1/tasks/{task_id}/consent")
def consent(task_id: str, req: ConsentRequest, user: str = Depends(senior)) -> dict[str, str]:
    task = _task(task_id, user)
    if task.plan.refused:
        raise HTTPException(409, "Refused tasks cannot be approved")
    task.consented = req.approved
    task.status = "running" if req.approved else "declined"
    task.add_log("consent", approved=req.approved)
    family.on_consent(store, task, req.approved)
    store.put(task)
    return {"status": task.status}


@app.post("/v1/tasks/{task_id}/step", response_model=StepResponse)
async def step(task_id: str, req: StepRequest, user: str = Depends(senior)) -> StepResponse:
    task = _task(task_id, user)
    if task.status != "running" or not task.consented:
        raise HTTPException(409, f"Task is {task.status}")

    results = [r.model_dump() for r in req.results]
    for r in results:
        task.add_log("result", name=r["name"], call_id=r["call_id"], result=r["result"])
    agent_loop.absorb_results(task, results)  # history + learning trace (reads pending)
    family.on_results(store, task, results)  # timeline: yes / no / private (consumes pending)

    if task.user_said_no:
        # The user said No to the booking / order / message itself: stop here, don't ask again.
        task.status = "stopped"
        res = StepResponse(done=True, message=phrase(task.language, "declined_stop"))
    elif task.turns + task.skill_steps + task.rule_steps >= settings.max_turns:
        task.status = "failed"
        res = StepResponse(done=True, message="")
    else:
        res = await within(settings.step_budget_s, agent_loop.decide(store, task, req.screen))
    for a in res.actions:
        task.add_log("action", name=a.name, intent=a.intent, gate=a.gate.value, reason=a.reason, source=res.source)
    if res.done:
        if res.source == "skill":
            task.status = "done"  # the whole recipe ran
        success = task.status == "done"
        if task.status != "stopped":  # a No is the user's choice, not the routine failing
            agent_loop.finish(store, task, success)
        task.add_log("done", message=res.message, ai_calls=task.ai_calls, skill_steps=task.skill_steps,
                     rule_steps=task.rule_steps, input_tokens=task.input_tokens, output_tokens=task.output_tokens)
        family.on_finished(store, task, " ".join(x for x in (res.message, agent_loop.efficiency_note(task)) if x))
    store.put(task)
    return res


@app.post("/v1/tasks/{task_id}/instruct")
def instruct(task_id: str, req: InstructRequest, user: str = Depends(senior)) -> dict[str, str]:
    """The user said something mid-task ("also add bread", "pay by UPI"): steer the operator."""
    task = _task(task_id, user)
    text = req.text.strip()
    task.instructions.append(text)
    task.history.append(f'User asked: "{text[:100]}"')
    task.skill_id = None  # the saved routine no longer matches the changed task
    task.last_failed = False
    task.add_log("instruct", text=text)
    family.record(store, user, "instruction", "routine", f'{family._name(store, user)} asked: "{text[:80]}"', task.goal, task.id)
    store.put(task)
    return {"status": "ok"}


@app.post("/v1/tasks/{task_id}/stop")
def stop(task_id: str, user: str = Depends(senior)) -> dict[str, str]:
    task = _task(task_id, user)
    if task.status == "running":
        family.on_stopped(store, task)
    task.status = "stopped"
    task.add_log("stop")
    store.put(task)
    return {"status": "stopped"}


@app.get("/v1/tasks/{task_id}")
def get_task(task_id: str, user: str = Depends(senior)) -> TaskRecord:
    return _task(task_id, user)


# ---- helpers on the phone ----------------------------------------------------------------


@app.post("/v1/screen/explain", response_model=ScreenExplanation)
async def explain(req: ExplainRequest, user: str = Depends(senior)) -> ScreenExplanation:
    res = await within(settings.agent_budget_s, explain_screen(req.language, req.screen))
    family.on_explain(store, user, res)
    return res


@app.post("/v1/scam/check", response_model=ScamCheckResponse)
async def scam_check(req: ScamCheckRequest, user: str = Depends(senior)) -> ScamCheckResponse:
    res = await check_message(req)
    log.info("scam_check user=%s risk=%s reasons=%s", user, res.risk, res.reasons)
    family.on_scam(store, user, res)
    return res


@app.post("/v1/scam/screen", response_model=ScamCheckResponse)
async def scam_screen(req: ScreenScamRequest, user: str = Depends(senior)) -> ScamCheckResponse:
    """'Check for scam' from the bubble menu: analyses the messages on the current screen."""
    res = await within(settings.agent_budget_s, check_screen(req.language, req.screen))
    log.info("scam_screen user=%s app=%s risk=%s", user, req.screen.package, res.risk)
    family.on_scam(store, user, res)
    return res


@app.post("/v1/medicine/read", response_model=MedicineInfo)
async def medicine_read(req: MedicineRequest, user: str = Depends(senior)) -> MedicineInfo:
    # The photo is processed in memory only; it is never stored server-side.
    info = await within(settings.agent_budget_s, read_medicine(req))
    family.on_medicine(store, user, info)
    return info


@app.post("/v1/stt", response_model=SttResponse)
async def stt(req: SttRequest, user: str = Depends(senior)) -> SttResponse:
    """Transcribes a short voice clip; audio is not stored."""
    if len(req.audio_b64) > 2_000_000:  # ~45 s of 16 kHz audio: far beyond a spoken request
        raise HTTPException(413, "Audio too long")
    text = await transcribe(req.audio_b64, req.language, req.sample_rate)
    log.info("stt lang=%s chars=%d diag=%s", req.language, len(text), req.diag)
    return SttResponse(text=text)


class GroceryPhotoRequest(BaseModel):
    language: str = "en-IN"
    image_b64: str


class MissedRequest(BaseModel):
    language: str = "en-IN"
    calls: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []


@app.post("/v1/grocery/list", response_model=GroceryList)
async def grocery_list(req: GroceryPhotoRequest, user: str = Depends(senior)) -> GroceryList:
    """Photo of a handwritten list -> items. The photo is not stored."""
    return await within(settings.agent_budget_s, read_grocery_list(req.image_b64, req.language))


@app.post("/v1/phone/missed", response_model=Missed)
async def phone_missed(req: MissedRequest, user: str = Depends(senior)) -> Missed:
    """'What did I miss in the last hour?' Calls/messages are summarised in memory, never stored."""
    return await within(settings.agent_budget_s, summarise_missed(req.language, req.calls, req.messages))


@app.post("/v1/events")
def client_event(req: ClientEvent, user: str = Depends(senior)) -> dict[str, str]:
    """Outcomes only the phone knows (e.g. the medicine photo was sent after a yes)."""
    if req.kind not in family.CLIENT_EVENTS:
        raise HTTPException(400, "Unknown event kind")
    family.on_client_event(store, user, req.kind, req.data)
    return {"status": "ok"}


# ---- family sharing (no sign-up) ---------------------------------------------------------


@app.post("/v1/family/invite", response_model=InviteResponse)
def invite(uid: str = Depends(senior)) -> InviteResponse:
    inv = family.create_invite(store, uid)
    return InviteResponse(code=inv.code, join_url=f"{settings.dashboard_url}/join?code={inv.code}", expires_at=inv.expires_at)


@app.post("/v1/family/revoke")
def revoke(uid: str = Depends(senior)) -> dict[str, int]:
    return {"revoked": family.revoke_all(store, uid)}


@app.post("/v1/family/join", response_model=JoinResponse)
def join(req: JoinRequest) -> JoinResponse:
    redeemed = family.redeem_invite(store, req.code, req.viewer_name)
    if redeemed is None:
        raise HTTPException(404, "This link has expired or was already used. Ask for a new one.")
    token, viewer = redeemed
    p = store.get_profile(viewer.uid)
    return JoinResponse(viewer_token=token, senior_name=p.display_name if p else "")


@app.get("/v1/family/feed", response_model=FeedResponse)
def feed(limit: int = 100, x_viewer_token: str | None = Header(default=None)) -> FeedResponse:
    viewer = family.viewer_for(store, x_viewer_token or "")
    if viewer is None:
        raise HTTPException(401, "Sharing was stopped or this device is not linked.")
    p = store.get_profile(viewer.uid) or Profile(uid=viewer.uid)
    events = store.list_events(viewer.uid, max(1, min(limit, 300)))
    return FeedResponse(
        senior_name=p.display_name,
        language=p.language,
        last_seen=p.last_seen,
        events=[FeedEvent(**e.model_dump(exclude={"task_id"})) for e in events],
    )
