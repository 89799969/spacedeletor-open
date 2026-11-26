"""Local workspace gateway. Optional ML and cloud clients load only on demand."""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.http_security import LoopbackHostMiddleware
from contextlib import asynccontextmanager
import asyncio

from app.local_session import ALLOWED_ORIGINS
from app.workspace.api import router, shutdown_service
from app.space.api import router as space_router, shutdown_space_service


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await asyncio.to_thread(shutdown_service)
        await asyncio.to_thread(shutdown_space_service)

app = FastAPI(title="SpaceDeletor 空间管理与清理", version="0.2.0", lifespan=lifespan)
app.include_router(router)
app.include_router(space_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(ALLOWED_ORIGINS),
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS"],
    allow_headers=["Content-Type", "X-Workspace-Session", "X-Space-Session", "Authorization"],
)
# Reject foreign authority before CORS, session issuance, or workspace access.
# Loopback clients may use fixed or dynamically assigned ports.
app.add_middleware(LoopbackHostMiddleware)


@app.get("/health")
def health():
    return {"status": "ready", "mode": "workspace", "version": "0.2.0"}
