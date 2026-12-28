"""
AVRY-Backend Service
Authentication, Authorization, and Tier Management
Port: 8081
"""

import asyncio
import os
import sys
from pathlib import Path

# Add the parent directory to the path so we can import 'app'
current_dir = Path(__file__).parent.parent
sys.path.insert(0, str(current_dir))

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from datetime import datetime

from app.config import settings
from app.database.db_service import DatabaseService
from app.llm.ollama_client import OllamaClient

# PostgreSQL pool for auth
try:
    from app.database import pg_service as pg
    _PG_MODULE = True
except ImportError:
    _PG_MODULE = False

# Register routes
try:
    from app.routes.auth import router as auth_router
    print("[✓] Auth routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import auth routes: {e}")
    auth_router = None

try:
    from app.routes.impersonation import router as impersonation_router
    print("[✓] Impersonation routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import impersonation routes: {e}")
    impersonation_router = None

try:
    from app.routes.logs import router as logs_router
    print("[✓] Logs routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import logs routes: {e}")
    logs_router = None

try:
    from app.routes.admin_users import router as admin_users_router
    print("[✓] Admin users routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import admin users routes: {e}")
    admin_users_router = None

try:
    from app.routes.telegram import router as telegram_router
    print("[✓] Telegram routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import telegram routes: {e}")
    telegram_router = None

try:
    from app.routes.whatsapp import router as whatsapp_router
    print("[✓] WhatsApp routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import whatsapp routes: {e}")
    whatsapp_router = None

try:
    from app.routes.slack import router as slack_router
    print("[✓] Slack routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import slack routes: {e}")
    slack_router = None

try:
    from app.routes.agent_tool_scope import router as agent_tool_scope_router
    print("[✓] Agent tool scope routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import agent tool scope routes: {e}")
    agent_tool_scope_router = None

try:
    from app.routes.agent_actions import router as agent_actions_router
    print("[✓] Agent actions routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import agent actions routes: {e}")
    agent_actions_router = None

try:
    from app.routes.sandbox import router as sandbox_router
    print("[✓] Sandbox routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import sandbox routes: {e}")
    sandbox_router = None

try:
    from app.routes.console_conversations import router as console_conversations_router
    print("[✓] Console conversations routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import console conversations routes: {e}")
    console_conversations_router = None

try:
    from app.routes.agent_runs import router as agent_runs_router
    print("[✓] Agent runs routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import agent runs routes: {e}")
    agent_runs_router = None

try:
    from app.routes.trap_hits import router as trap_hits_router
    print("[✓] Trap hits routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import trap hits routes: {e}")
    trap_hits_router = None

try:
    from app.routes.agent_profiles import router as agent_profiles_router
    print("[✓] Agent profiles routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import agent profiles routes: {e}")
    agent_profiles_router = None

try:
    from app.routes.active_agents import router as active_agents_router
    print("[✓] Active agents routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import active agents routes: {e}")
    active_agents_router = None

try:
    from app.routes.workspace_invites import router as workspace_invites_router
    print("[✓] Workspace invite routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import workspace invite routes: {e}")
    workspace_invites_router = None

try:
    from app.routes.teams import router as teams_router
    print("[✓] Teams routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import teams routes: {e}")
    teams_router = None

try:
    from app.routes.agent_roster import router as agent_roster_router
    print("[✓] Agent roster routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import agent roster routes: {e}")
    agent_roster_router = None

try:
    from app.routes.suite_agents import router as suite_agents_router
    print("[✓] Suite agents routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import suite agents routes: {e}")
    suite_agents_router = None

try:
    from app.routes.credits import router as credits_router
    print("[✓] Credits routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import credits routes: {e}")
    credits_router = None

try:
    from app.routes.assessment_leads import router as assessment_leads_router
    print("[✓] Assessment leads routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import assessment leads routes: {e}")
    assessment_leads_router = None

try:
    from app.routes.mcp_image_downloads import router as mcp_image_downloads_router
    print("[✓] MCP image download routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import MCP image download routes: {e}")
    mcp_image_downloads_router = None

try:
    from app.routes.push_devices import router as push_devices_router
    print("[✓] Push device routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import push device routes: {e}")
    push_devices_router = None

try:
    from app.routes.byok_keys import router as byok_keys_router
    print("[✓] BYOK key routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import BYOK key routes: {e}")
    byok_keys_router = None

try:
    from app.routes.transcribe import router as transcribe_router
    print("[✓] Transcribe routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import transcribe routes: {e}")
    transcribe_router = None

try:
    from app.routes.suite_exports import router as suite_exports_router
    print("[✓] Suite export routes registered")
except Exception as e:
    print(f"[!] Warning: Could not import suite export routes: {e}")
    suite_exports_router = None

# Import event system (Phase 2)
try:
    from app.events.consumer import start_consumer_background
    from app.events import publisher as event_publisher
    print("[✓] Event system imported")
except Exception as e:
    print(f"[!] Warning: Could not import event system: {e}")
    event_publisher = None
    start_consumer_background = None

# Initialize services
db_service = DatabaseService(base_path="data")
try:
    llm_client = OllamaClient(base_url=settings.ollama_base_url)
except Exception as e:
    print(f"[WARNING] LLM client initialization failed: {e}")
    llm_client = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan events - startup and shutdown"""
    print(f"[{datetime.now().isoformat()}] [STARTUP] AVRY-Backend service starting on port 8081...")

    # Init PostgreSQL pool for auth
    if _PG_MODULE:
        await pg.init_pool()

    # Start event consumer (Phase 2)
    consumer_thread = None
    if start_consumer_background:
        try:
            consumer_thread = start_consumer_background()
            print("[✓] Event consumer started in background")
        except Exception as e:
            print(f"[!] Warning: Could not start event consumer: {e}")

    # Push when an agent is waiting for an approval (off unless PUSH_APPROVAL_SWEEPER_ENABLED=true
    # and APNs is configured; see app/services/push_approvals.py).
    push_sweeper = None
    try:
        from app.services.push_approvals import run_poller as _push_approvals_poller
        push_sweeper = asyncio.create_task(_push_approvals_poller())
    except Exception as e:
        print(f"[!] Warning: Could not start push approval sweeper: {e}")

    yield

    print(f"[{datetime.now().isoformat()}] [SHUTDOWN] AVRY-Backend service shutting down...")

    if push_sweeper:
        push_sweeper.cancel()

    # Close PostgreSQL pool
    if _PG_MODULE:
        await pg.close_pool()

    if consumer_thread:
        try:
            print("[*] Stopping event consumer...")
        except Exception as e:
            print(f"[!] Warning stopping consumer: {e}")

app = FastAPI(
    title="AVRY Backend Service",
    version="1.0.0",
    description="Authentication, Authorization, and Tier Management",
    lifespan=lifespan
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Impersonation middleware — detects and validates impersonation tokens on every request
try:
    from app.middleware.impersonation_middleware import ImpersonationMiddleware
    app.add_middleware(ImpersonationMiddleware)
    print("[✓] Impersonation middleware registered")
except Exception as e:
    print(f"[!] Warning: Could not register impersonation middleware: {e}")

# ===== HELPER FUNCTIONS =====
def generate_id(prefix: str = "") -> str:
    """Generate ID locally"""
    import uuid
    base_id = uuid.uuid4().hex[:16]
    if prefix:
        return f"{prefix}_{base_id}"
    return base_id

# /api/v1/tier/state/{user_id} was removed (2026-11-12): it answered any
# user's tier and credits by id with no auth, read the legacy JSON users
# store (empty on prod), and had no callers. Use GET /api/v1/entitlements/access.


# Register routes (AFTER tier endpoints)
if auth_router:
    app.include_router(auth_router)

if impersonation_router:
    app.include_router(impersonation_router)

if logs_router:
    app.include_router(logs_router)

if admin_users_router:
    app.include_router(admin_users_router)

if telegram_router:
    app.include_router(telegram_router)
if whatsapp_router:
    app.include_router(whatsapp_router)
if slack_router:
    app.include_router(slack_router)
if agent_actions_router:
    app.include_router(agent_actions_router)
if agent_runs_router:
    app.include_router(agent_runs_router)
if agent_profiles_router:
    app.include_router(agent_profiles_router)
if agent_roster_router:
    app.include_router(agent_roster_router)
if suite_agents_router:
    app.include_router(suite_agents_router)
if active_agents_router:
    app.include_router(active_agents_router)
if teams_router:
    app.include_router(teams_router)
if workspace_invites_router:
    app.include_router(workspace_invites_router)
if agent_tool_scope_router:
    app.include_router(agent_tool_scope_router)
if credits_router:
    app.include_router(credits_router)
if trap_hits_router:
    app.include_router(trap_hits_router)
if assessment_leads_router:
    app.include_router(assessment_leads_router)
if mcp_image_downloads_router:
    app.include_router(mcp_image_downloads_router)
if byok_keys_router:
    app.include_router(byok_keys_router)
if push_devices_router:
    app.include_router(push_devices_router)
if transcribe_router:
    app.include_router(transcribe_router)
if sandbox_router:
    app.include_router(sandbox_router)
if console_conversations_router:
    app.include_router(console_conversations_router)
if suite_exports_router:
    app.include_router(suite_exports_router)

# ===== HEALTH CHECK =====
@app.get("/health")
async def health():
    """Health check endpoint"""
    pg_status = "connected" if (_PG_MODULE and await pg.is_available()) else "file-only"
    return {
        "status": "healthy",
        "service": "avry-backend",
        "version": "1.0.0",
        "port": 8081,
        "timestamp": datetime.utcnow().isoformat(),
        "database": pg_status,
        "llm": "available" if llm_client else "unavailable"
    }

# ===== DATABASE STATUS =====
@app.get("/api/database/status")
async def get_database_status():
    """Check database connection status"""
    try:
        users = db_service.load_all_json("users")
        return {
            "status": "connected",
            "database_type": "file-based (JSON)",
            "data_path": "data/",
            "users_count": len(users) if users else 0,
            "timestamp": datetime.utcnow().isoformat()
        }
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
            "timestamp": datetime.utcnow().isoformat()
        }

# ===== MODELS SCHEMA ENDPOINT =====
@app.get("/api/models/schemas")
async def get_models_schemas():
    """List available data models"""
    return {
        "models": [
            "user",
            "diagnostic",
            "snapshot",
            "user_tier",
            "wallet",
            "blueprint"
        ],
        "database_type": "file-based",
        "collections": ["users", "diagnostics", "snapshots", "tiers", "wallets"]
    }

# ===== STARTUP DEBUG =====
@app.get("/api/debug/info")
async def debug_info():
    """Debug information"""
    return {
        "service": "avry-backend",
        "port": 8081,
        "version": "1.0.0",
        "python_version": sys.version,
        "fastapi_version": "0.104.1",
        "database": {
            "type": "file-based (JSON)",
            "path": "data/",
            "collections": ["users", "sessions", "tiers", "limits"]
        },
        "timestamp": datetime.utcnow().isoformat()
    }

# ===== DEBUG CACHE ENDPOINTS (Phase 2) =====
@app.get("/api/debug/cache/subscription/{user_id}")
async def debug_subscription(user_id: str):
    """Debug endpoint to check if subscription events received"""
    try:
        from app.utils.cache import get_cached_subscription
        sub = get_cached_subscription(user_id)
        return {
            "user_id": user_id,
            "subscription": sub,
            "source": "rabbitmq_event_cache",
            "status": "✓ Events flowing" if sub else "ℹ Waiting for events"
        }
    except Exception as e:
        return {
            "user_id": user_id,
            "subscription": None,
            "error": str(e),
            "status": "Cache system not available"
        }

@app.get("/api/debug/cache/diagnostics/{user_id}")
async def debug_diagnostics(user_id: str):
    """Debug endpoint to check if diagnostics events received"""
    try:
        from app.utils.cache import get_cached_diagnostics
        diag = get_cached_diagnostics(user_id)
        return {
            "user_id": user_id,
            "diagnostics": diag,
            "source": "rabbitmq_event_cache",
            "status": "✓ Events flowing" if diag else "ℹ Waiting for events"
        }
    except Exception as e:
        return {
            "user_id": user_id,
            "diagnostics": None,
            "error": str(e),
            "status": "Cache system not available"
        }

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8081))
    debug = os.getenv("DEBUG", "False").lower() == "true"
    print(f"\n[*] Starting AVRY-Backend on port {port}...")
    print(f"[*] Debug mode: {debug}")
    print(f"[*] Open browser to: http://localhost:{port}/docs\n")
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        reload=False,  # Disabled to avoid reload issues
        log_level="info"
    )
