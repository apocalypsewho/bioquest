import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .db import init_db
from .routers import core, field, modeling
from .services.storage import check_in_background

# App messages (e.g. the photo-storage check) next to uvicorn's in the server log (Render → Logs).
_log = logging.getLogger("bioquest")
if not _log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s - %(message)s"))
    _log.addHandler(_handler)
    _log.setLevel(logging.INFO)
    _log.propagate = False

app = FastAPI(title="BIOQUEST API", version="0.1.0",
              description="Discover what hasn't been mapped yet. Biodiversity exploration backend.")
settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.frontend_origin.split(",") if o.strip()]
    + ["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(core.router)
app.include_router(modeling.router)
app.include_router(field.router)


@app.on_event("startup")
def _startup():
    init_db()
    if os.environ.get("RENDER") and get_settings().database_url.startswith("sqlite"):
        _log.warning(
            "Database is SQLite on Render's temporary disk: accounts and records are erased whenever "
            "the service sleeps or restarts. Set BIOQUEST_DATABASE_URL to a permanent Postgres URL."
        )
    check_in_background()  # proves photo storage works (bucket, keys, permissions) and logs the result
