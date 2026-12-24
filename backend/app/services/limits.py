"""One heavy job at a time (free server: 512 MB for the API, the web app and the model process together).

Heavy jobs: downloading + QC of a species' records, the sampling-gap layer, and a model run. Measured on the real
image, two downloads plus a model at the same time needed >512 MB; one at a time stays under ~350 MB.
Requests wait for the slot; if it stays busy too long they get a clear 503 instead of crashing the server."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import HTTPException

_slot = asyncio.Lock()


@asynccontextmanager
async def heavy_slot(wait_s: float | None = 150):
    try:
        await asyncio.wait_for(_slot.acquire(), wait_s)
    except asyncio.TimeoutError:
        raise HTTPException(503, "The server is busy with another analysis (the free server runs one at a time). "
                                 "Try again in a minute.") from None
    try:
        yield
    finally:
        _slot.release()
