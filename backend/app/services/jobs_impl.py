"""Bodies of the heavy jobs (see services/jobs.py). Each runs in its own child process and returns small,
picklable results: encoded JSON bytes for downloads, nothing for model runs (they write the database)."""
from __future__ import annotations

import asyncio


def occurrences(key: str, mode: str, countries: list[str]) -> bytes:
    from ..routers.core import occurrences_body

    return asyncio.run(occurrences_body(key, mode, countries))


def gap(bbox: list[float], res: float, mode: str) -> dict:
    from ..routers.core import gap_body

    return asyncio.run(gap_body(bbox, res, mode))


def model(run_id: int, body: dict) -> None:
    from ..routers.modeling import ModelIn, execute_model

    asyncio.run(execute_model(run_id, ModelIn(**body)))
