"""FastAPI application entry point with lifespan management."""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.agents.agent_factory import AgentFactory
from src.agents.base_agent import AgentConfig, AgentType
from src.agents.kally_agent import KallyAgent
from src.api.endpoints import agents, health, tasks
from src.api.endpoints.cde import router as cde_router
from src.api.endpoints.crew import router as crew_router
from src.api.endpoints.empire import pages as empire_pages
from src.api.endpoints.empire import router as empire_router
from src.api.endpoints.eval import router as eval_router
from src.api.endpoints.ide import router as ide_router
from src.api.endpoints.notion import router as notion_router
from src.api.endpoints.platform import router as platform_router
from src.api.endpoints.sessions import router as sessions_router
from src.api.endpoints.webhooks import router as webhooks_router
from src.api.middleware.auth import APIKeyMiddleware
from src.api.middleware.metrics import MetricsMiddleware, metrics_response
from src.api.middleware.rate_limit import RateLimitMiddleware
from src.cde.cde_agent import CDEAgent
from src.config import get_settings
from src.execution.execution_agent import ExecutionAgent
from src.execution.execution_engine import ExecutionEngine
from src.ide.ide_agent import IDEAgent
from src.llm.provider import LLMProvider, create_llm
from src.logging_config import configure_logging
from src.platform.developer_portal import DeveloperPortal
from src.platform.tool_landscape import ToolLandscape
from src.sessions.session_manager import SessionManager
from src.tools.calculator_tool import CalculatorTool
from src.tools.database_tool import DatabaseTool
from src.tools.document_parser_tool import DocumentParserTool
from src.tools.tool_registry import ToolRegistry
from src.tools.web_search_tool import WebSearchTool
from src.webhooks.dispatcher import WebhookDispatcher

logger = logging.getLogger(__name__)


def _init_llm() -> object:
    """Create an LLM instance from environment variables; returns None in mock mode."""
    provider = os.getenv("LLM_PROVIDER", "openai").lower()
    try:
        llm_provider = LLMProvider(provider)
    except ValueError:
        llm_provider = LLMProvider.OPENAI
    llm = create_llm(
        provider=llm_provider,
        temperature=float(os.getenv("DEFAULT_TEMPERATURE", "0.7")),
    )
    if llm is None:
        logger.warning("No LLM API key found — running in mock/fallback mode")
    else:
        logger.info("LLM initialised with provider=%s", provider)
    return llm


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Initialise and tear down application-level resources."""
    cfg = get_settings()
    configure_logging(level=cfg.log_level, fmt=cfg.log_format)
    logger.info("AGI System starting up...")
    app.state.settings = cfg

    # Optional OpenTelemetry tracing
    from src.api.middleware.tracing import setup_tracing

    setup_tracing(service_name=cfg.otel_service_name)

    # Initialise LLM
    llm = _init_llm()
    app.state.llm = llm

    # Initialise execution engine and agent
    execution_engine = ExecutionEngine()
    execution_agent = ExecutionAgent(execution_engine=execution_engine)
    app.state.execution_engine = execution_engine
    app.state.execution_agent = execution_agent

    # Initialise agent factory and default agents
    factory = AgentFactory(execution_agent=execution_agent, llm=llm)
    _register_default_agents(factory, execution_agent, llm)
    app.state.agent_factory = factory

    # Initialise crew orchestrator
    from src.crew.orchestrator import CrewOrchestrator

    app.state.crew_orchestrator = CrewOrchestrator(agent_factory=factory, llm=llm)

    # Named crew templates store
    app.state.crew_templates = {}

    # Vibecoding IDE
    ide_config = AgentConfig(
        name="ide_agent",
        agent_type=AgentType.IDE,
        description="AI-powered coding assistant for the vibecoding IDE",
        capabilities=[
            "code_completion",
            "code_explanation",
            "refactoring",
            "bug_fixing",
        ],
    )
    app.state.ide_agent = IDEAgent(config=ide_config, execution_agent=execution_agent)

    # Cloud Development Environment
    cde_config = AgentConfig(
        name="cde_agent",
        agent_type=AgentType.CDE,
        description="Cloud development environment lifecycle manager",
        capabilities=["env_provisioning", "env_management"],
    )
    app.state.cde_agent = CDEAgent(config=cde_config, execution_agent=execution_agent)

    # Platform tooling landscape
    app.state.tool_landscape = ToolLandscape(load_defaults=True)

    # Internal/External developer portal
    app.state.developer_portal = DeveloperPortal(load_defaults=True)

    # Webhook dispatcher
    app.state.webhook_dispatcher = WebhookDispatcher()

    # Session manager with optional SQLite persistence
    from src.sessions.session_store import SessionStore

    session_store = SessionStore(
        db_path=cfg.task_db_path.replace("tasks.db", "sessions.db")
    )
    app.state.session_manager = SessionManager(store=session_store)
    app.state.session_store = session_store

    # Token usage tracker
    from src.llm.token_tracker import TokenTracker

    app.state.token_tracker = TokenTracker()

    # Memory layer
    from src.memory.hybrid_memory import HybridMemory
    from src.memory.memory_manager import MemoryManager

    app.state.memory_manager = MemoryManager()
    app.state.hybrid_memory = HybridMemory()

    # Eval results store
    app.state.eval_results = {}
    from src.eval.eval_store import EvalStore

    app.state.eval_store = EvalStore(
        db_path=cfg.task_db_path.replace("tasks.db", "evals.db")
    )

    # Notion integration client
    from src.integrations.notion_client import NotionClient

    app.state.notion_client = NotionClient()

    # Conversational AI
    from src.conversational.context_tracker import ContextTracker
    from src.conversational.conversation_manager import ConversationManager
    from src.conversational.intent_classifier import IntentClassifier

    app.state.conversation_manager = ConversationManager()
    app.state.intent_classifier = IntentClassifier(llm=llm)
    app.state.context_tracker = ContextTracker()

    # Enterprise governance
    from src.enterprise.audit_log import AuditLog
    from src.enterprise.rbac import RBACManager
    from src.enterprise.tenant_manager import TenantManager

    app.state.audit_log = AuditLog(
        db_path=cfg.task_db_path.replace("tasks.db", "audit.db")
    )
    app.state.rbac_manager = RBACManager()
    app.state.tenant_manager = TenantManager()

    # External integrations (configure via env vars)
    from src.integrations.github_integration import GitHubIntegration
    from src.integrations.jira_integration import JiraIntegration
    from src.integrations.slack_integration import SlackIntegration
    from src.integrations.teams_integration import TeamsIntegration

    app.state.slack_integration = SlackIntegration(
        bot_token=os.getenv("SLACK_BOT_TOKEN", ""),
        signing_secret=os.getenv("SLACK_SIGNING_SECRET", ""),
        webhook_url=os.getenv("SLACK_WEBHOOK_URL", ""),
    )
    app.state.jira_integration = JiraIntegration(
        base_url=os.getenv("JIRA_BASE_URL", ""),
        email=os.getenv("JIRA_EMAIL", ""),
        api_token=os.getenv("JIRA_API_TOKEN", ""),
    )
    app.state.github_integration = GitHubIntegration(
        token=os.getenv("GITHUB_TOKEN", "")
    )
    app.state.teams_integration = TeamsIntegration(
        webhook_url=os.getenv("TEAMS_WEBHOOK_URL", "")
    )

    # Kally AI closed-loop agent
    kally_config = AgentConfig(
        name="kally_agent",
        agent_type=AgentType.KALLY,
        description="Kally AI — closed-loop feedback and continuous improvement",
        capabilities=["signal_ingestion", "anomaly_detection", "auto_correction"],
    )
    app.state.kally_agent = KallyAgent(
        config=kally_config, execution_agent=execution_agent
    )

    # Auth: key store and JWT manager
    from src.auth.jwt_manager import JWTManager
    from src.auth.key_store import KeyStore

    key_store = KeyStore()
    app.state.key_store = key_store

    jwt_secret_env = os.getenv("JWT_SECRET")
    if not jwt_secret_env:
        logger.warning(
            "JWT_SECRET is not set — using an ephemeral random secret. "
            "All tokens will be invalidated on every restart. "
            "Set JWT_SECRET to a stable value in production."
        )
        jwt_secret = secrets.token_hex(32)
    else:
        jwt_secret = jwt_secret_env

    app.state.jwt_manager = JWTManager(
        secret=jwt_secret,
        expiry_seconds=int(os.getenv("JWT_EXPIRY_SECONDS", "3600")),
    )

    if not key_store.list_keys():
        logger.warning(
            "No API keys configured (API_KEYS / API_KEY env vars are unset). "
            "Authentication is DISABLED — all endpoints are publicly accessible. "
            "Set API_KEYS in production to enforce access control."
        )

    # Wire the tool registry into all agents
    tool_registry = ToolRegistry()
    tool_registry.register_tool(
        WebSearchTool(
            api_key=os.getenv("WEB_SEARCH_API_KEY"),
            provider=os.getenv("WEB_SEARCH_PROVIDER", "mock"),
        )
    )
    tool_registry.register_tool(CalculatorTool())
    tool_registry.register_tool(DocumentParserTool())
    tool_registry.register_tool(DatabaseTool(database_url=os.getenv("DATABASE_URL")))
    factory.set_tool_registry(tool_registry)
    factory.set_token_tracker(app.state.token_tracker)
    app.state.tool_registry = tool_registry

    # Wire the agent factory into the planning agent for delegation
    planning_agent = factory.get_agent("planning_agent")
    if planning_agent is not None:
        planning_agent.set_agent_factory(factory)

    # Task queue with optional SQLite persistence
    from src.tasks.persistence import TaskPersistence
    from src.tasks.queue import TaskQueue

    task_persistence = TaskPersistence(db_path=cfg.task_db_path)

    async def _default_task_handler(record) -> None:
        planning = factory.get_agent("planning_agent")
        if planning is not None:
            await task_queue.update_progress(
                record.task_id, 10, "Decomposing objective…"
            )
            result = await planning.process_task(
                {"objective": record.objective, "task_id": record.task_id}
            )
            await task_queue.update_progress(record.task_id, 90, "Finalising result…")
            record.result = result
        else:
            record.result = {"status": "completed", "summary": record.objective}

    task_queue = TaskQueue(persistence=task_persistence)
    await task_queue.start(_default_task_handler)
    app.state.task_queue = task_queue
    app.state.task_persistence = task_persistence

    # Workforce — initialised after task_queue so dispatch can submit real tasks
    from src.workforce.workforce_manager import WorkforceManager

    workforce_manager = WorkforceManager(agent_factory=factory, task_queue=task_queue)
    await workforce_manager.initialize_from_factory()
    app.state.workforce_manager = workforce_manager

    # Task scheduler
    from src.tasks.scheduler import TaskScheduler

    task_scheduler = TaskScheduler()
    task_scheduler.attach_queue(task_queue)
    await task_scheduler.start()
    app.state.task_scheduler = task_scheduler

    logger.info(
        "AGI System initialised — %d agents, %d tools, IDE + CDE + Kally + Platform",
        len(factory.list_agents()),
        len(tool_registry),
    )
    yield

    await task_scheduler.stop()
    await task_queue.stop()
    app.state.eval_store.close()
    task_persistence.close()
    session_store.close()
    logger.info("AGI System shutting down...")


def _register_default_agents(
    factory: AgentFactory, execution_agent: ExecutionAgent, llm: object = None
) -> None:
    default_configs = [
        AgentConfig(
            name="planning_agent",
            agent_type=AgentType.PLANNING,
            description="Decomposes objectives into executable plans",
            capabilities=["task_decomposition", "dependency_analysis"],
        ),
        AgentConfig(
            name="research_agent",
            agent_type=AgentType.RESEARCH,
            description="Multi-source information gathering",
            capabilities=["web_search", "source_assessment"],
            tools=["web_search", "document_parser"],
        ),
        AgentConfig(
            name="analysis_agent",
            agent_type=AgentType.ANALYSIS,
            description="Data processing and insight extraction",
            capabilities=["statistical_analysis", "pattern_recognition"],
            tools=["calculator", "database"],
        ),
        AgentConfig(
            name="writing_agent",
            agent_type=AgentType.WRITING,
            description="Content generation with outline→draft→edit pipeline",
            capabilities=["content_generation", "style_adaptation"],
        ),
        AgentConfig(
            name="review_agent",
            agent_type=AgentType.REVIEW,
            description="Quality assurance and fact-checking",
            capabilities=["quality_assurance", "fact_checking"],
        ),
        AgentConfig(
            name="coding_agent",
            agent_type=AgentType.CODING,
            description="Code generation, review, and explanation",
            capabilities=["code_generation", "code_review", "code_explanation"],
        ),
        AgentConfig(
            name="summarization_agent",
            agent_type=AgentType.SUMMARIZATION,
            description="Text summarization in multiple styles",
            capabilities=["summarization", "key_point_extraction"],
        ),
    ]
    for config in default_configs:
        factory.create_agent(config)


_OPENAPI_TAGS = [
    {
        "name": "empire",
        "description": "Nova Digitus Empire commercial MVP — client onboarding, plans, usage, invoice drafts, audit chain",
    },
    {
        "name": "health",
        "description": "Liveness and readiness probes for load balancers and k8s",
    },
    {
        "name": "agents",
        "description": "Register, query, and execute individual AI agents",
    },
    {
        "name": "tasks",
        "description": "Async task queue — submit, track, cancel, retry, and stream progress via SSE",
    },
    {
        "name": "crew",
        "description": "Multi-agent crew orchestration via CrewAI / LangGraph",
    },
    {
        "name": "sessions",
        "description": "Multi-turn conversation sessions with per-agent message history",
    },
    {
        "name": "auth",
        "description": "JWT token issuance and API key management (admin-only CRUD)",
    },
    {
        "name": "system",
        "description": "Non-sensitive runtime info for dashboards and monitoring",
    },
    {
        "name": "webhooks",
        "description": "Register HTTP callbacks for task/crew/session lifecycle events",
    },
    {
        "name": "eval",
        "description": "Agent benchmark evaluation — run standard tasks and score results",
    },
    {
        "name": "ide",
        "description": "AI-powered vibecoding IDE — completions, explanations, refactoring",
    },
    {
        "name": "cde",
        "description": "Cloud Development Environment lifecycle management",
    },
    {"name": "platform", "description": "Developer portal and tool landscape registry"},
    {
        "name": "memory",
        "description": "Short-term, long-term, episodic and hybrid vector memory management",
    },
    {
        "name": "notion",
        "description": "Notion integration — read/write pages, query databases, and use Notion as a CMS for agents",
    },
    {
        "name": "conversational",
        "description": "Session-persistent Conversational AI with intent classification and context windows",
    },
    {
        "name": "workforce",
        "description": "Autonomous Intelligent Workforce — hire/fire workers, assign objectives, auto-scale",
    },
    {
        "name": "enterprise",
        "description": "Enterprise governance — immutable audit log, multi-tenancy, and RBAC",
    },
    {
        "name": "integrations",
        "description": "Integration hub — Slack, Jira, GitHub, Teams connectors",
    },
    {
        "name": "orchestrate",
        "description": "Agentic orchestrator — plans which agents to invoke, runs them in sequence, streams progress via SSE",
    },
]


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="AGI System API",
        description=(
            "Production AGI system — multi-agent orchestration, async task queue, "
            "JWT auth, SSE streaming, ChromaDB memory, and LangGraph workflows.\n\n"
            "**Auth**: Pass `X-API-Key: sk-...` or `Authorization: Bearer <jwt>` on all requests "
            "(except `/health`, `/docs`, `/`).\n\n"
            "**Streaming**: `GET /api/v1/tasks/{id}/stream` and `WS /api/v1/agents/{name}/ws` "
            "for real-time output."
        ),
        version="1.0.0-rc.1",
        lifespan=lifespan,
        openapi_tags=_OPENAPI_TAGS,
        contact={"name": "AGI System", "url": "https://github.com/Stacey77/agi-system"},
        license_info={"name": "MIT"},
    )

    # CORS
    cfg_for_cors = get_settings()
    allowed_origins = cfg_for_cors.cors_origins_list()
    if "*" in allowed_origins and cfg_for_cors.log_level.upper() != "DEBUG":
        logger.warning(
            "CORS_ORIGINS is set to '*' (allow all origins). "
            "This is unsafe for production deployments. "
            "Set CORS_ORIGINS to a specific comma-separated list of allowed origins."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Middleware (applied in reverse — last added = outermost)
    from src.api.middleware.body_limit import BodyLimitMiddleware
    from src.api.middleware.byok import BYOKMiddleware
    from src.api.middleware.request_id import RequestIDMiddleware

    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(APIKeyMiddleware)
    app.add_middleware(BYOKMiddleware)  # extracts X-OpenAI-Key / X-Anthropic-Key
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(RequestIDMiddleware)

    # Prometheus metrics endpoint
    from fastapi import Response as FastAPIResponse

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics() -> FastAPIResponse:
        return metrics_response()

    # Routers
    app.include_router(health.router)
    app.include_router(agents.router)
    app.include_router(tasks.router)
    app.include_router(crew_router)
    app.include_router(ide_router)
    app.include_router(cde_router)
    app.include_router(platform_router)
    app.include_router(empire_router)
    app.include_router(empire_pages)
    app.include_router(webhooks_router)
    app.include_router(sessions_router)
    app.include_router(eval_router)
    app.include_router(notion_router)

    from src.api.endpoints.auth import router as auth_router

    app.include_router(auth_router)

    from src.api.endpoints.system import router as system_router

    app.include_router(system_router)

    from src.api.endpoints.scheduler import router as scheduler_router

    app.include_router(scheduler_router)

    from src.api.endpoints.usage import router as usage_router

    app.include_router(usage_router)

    from src.api.endpoints.memory import router as memory_router

    app.include_router(memory_router)

    from src.api.endpoints.conversational import router as conversational_router

    app.include_router(conversational_router)

    from src.api.endpoints.workforce import router as workforce_router

    app.include_router(workforce_router)

    from src.api.endpoints.enterprise import router as enterprise_router

    app.include_router(enterprise_router)

    from src.api.endpoints.integrations_hub import router as integrations_router

    app.include_router(integrations_router)

    from src.api.endpoints.orchestrator import router as orchestrator_router

    app.include_router(orchestrator_router)

    # Static dashboard — served at / and /static
    _static_dir = os.path.join(os.path.dirname(__file__), "static")
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(os.path.join(_static_dir, "index.html"))

    return app


app = create_app()
