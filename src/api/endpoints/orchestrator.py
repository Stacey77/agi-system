"""Agentic orchestrator — plans which agents to invoke, runs them in sequence, streams progress via SSE."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

router = APIRouter(prefix="/api/v1/orchestrate", tags=["orchestrate"])

# Keyword → agent heuristic for mock-mode planning
_AGENT_KEYWORDS: dict[str, list[str]] = {
    "research_agent": [
        "research",
        "find",
        "look up",
        "search",
        "gather",
        "investigate",
        "what is",
        "who is",
        "latest",
        "news",
    ],
    "planning_agent": [
        "plan",
        "strategy",
        "roadmap",
        "steps",
        "breakdown",
        "decompose",
        "how to",
        "schedule",
    ],
    "analysis_agent": [
        "analyze",
        "analyse",
        "analysis",
        "data",
        "insights",
        "patterns",
        "compare",
        "evaluate",
        "metrics",
    ],
    "writing_agent": [
        "write",
        "draft",
        "compose",
        "summarize",
        "summary",
        "report",
        "article",
        "email",
        "content",
    ],
    "coding_agent": [
        "code",
        "implement",
        "function",
        "script",
        "program",
        "debug",
        "review code",
        "refactor",
        "build",
    ],
    "review_agent": ["review", "check", "validate", "verify", "quality", "proofread"],
}


def _plan_agents(task: str) -> list[str]:
    task_lower = task.lower()
    selected: list[str] = []
    for agent, keywords in _AGENT_KEYWORDS.items():
        if any(kw in task_lower for kw in keywords):
            selected.append(agent)
    if not selected:
        selected = ["planning_agent", "research_agent", "writing_agent"]
    return selected[:4]  # cap at 4 agents per orchestration run


def _extract_output(result: object) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("response", "result", "output", "content", "summary", "text"):
            val = result.get(key)
            if isinstance(val, str) and val:
                return val
        return json.dumps(result, indent=2)
    return str(result)


class OrchestrateRequest(BaseModel):
    task: str
    context: str = ""
    agents: list[str] | None = None


class StepResult(BaseModel):
    agent: str
    status: str
    output: str = ""


class OrchestrateResponse(BaseModel):
    orchestration_id: str
    plan: list[str]
    steps: list[StepResult]
    result: str


@router.post("", response_model=OrchestrateResponse)
async def orchestrate(
    body: OrchestrateRequest, request: Request
) -> OrchestrateResponse:
    factory = getattr(request.app.state, "agent_factory", None)
    plan = body.agents or _plan_agents(body.task)
    steps: list[StepResult] = []
    context = body.context
    last_output = ""

    for agent_name in plan:
        agent = factory.get_agent(agent_name) if factory else None
        if agent is None:
            steps.append(
                StepResult(
                    agent=agent_name, status="skipped", output="Agent not registered"
                )
            )
            continue
        try:
            payload = {
                "objective": body.task,
                "context": context,
                "prior_output": last_output,
            }
            result = await agent.process_task(payload)
            output = _extract_output(result)
            steps.append(
                StepResult(agent=agent_name, status="completed", output=output)
            )
            context = output
            last_output = output
        except Exception as exc:  # noqa: BLE001
            steps.append(StepResult(agent=agent_name, status="failed", output=str(exc)))

    return OrchestrateResponse(
        orchestration_id=str(uuid.uuid4())[:8],
        plan=plan,
        steps=steps,
        result=last_output or "Orchestration completed.",
    )


@router.post("/stream")
async def orchestrate_stream(
    body: OrchestrateRequest, request: Request
) -> StreamingResponse:
    factory = getattr(request.app.state, "agent_factory", None)
    plan = body.agents or _plan_agents(body.task)

    async def _events() -> AsyncGenerator[str, None]:
        yield f"data: {json.dumps({'type': 'plan', 'agents': plan})}\n\n"
        context = body.context
        last_output = ""

        for agent_name in plan:
            yield f"data: {json.dumps({'type': 'step_start', 'agent': agent_name})}\n\n"
            agent = factory.get_agent(agent_name) if factory else None
            if agent is None:
                yield f"data: {json.dumps({'type': 'step_done', 'agent': agent_name, 'status': 'skipped', 'output': 'Agent not registered'})}\n\n"
                continue
            try:
                payload = {
                    "objective": body.task,
                    "context": context,
                    "prior_output": last_output,
                }
                result = await agent.process_task(payload)
                output = _extract_output(result)
                last_output = output
                context = output
                yield f"data: {json.dumps({'type': 'step_done', 'agent': agent_name, 'status': 'completed', 'output': output})}\n\n"
            except Exception as exc:  # noqa: BLE001
                yield f"data: {json.dumps({'type': 'step_done', 'agent': agent_name, 'status': 'failed', 'output': str(exc)})}\n\n"

        yield f"data: {json.dumps({'type': 'done', 'result': last_output or 'Orchestration complete.'})}\n\n"

    return StreamingResponse(
        _events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
