"""Heavy jobs run in short-lived child processes, one at a time.

Why: the free server has 512 MB for the API, the web app and the jobs together, and a Python process does not give
memory back after a large job (heap fragmentation). Measured on the real image: the API stayed at ~250 MB after
one 4000-record download, and a model process needs ~270 MB, so the two together crossed 512 MB. When each job
runs in its own child process, the operating system gets all of that memory back as soon as the job ends, and if a
job still runs out of memory only that job fails, with a clear message, while the site stays up.

Children are forked from a small "forkserver" process that has already imported the web app's modules, so a job
starts in well under a second. scikit-learn, elapid and pygam are imported only inside model jobs.
"""
from __future__ import annotations

import asyncio
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from ..config import get_settings

# One BLAS/OpenMP thread per job: each extra thread reserves its own buffers and the host may report many CPUs.
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

OUT_OF_MEMORY = ("the analysis was stopped, most likely because it ran out of memory (the free server has "
                 "512 MB). Try a smaller area or a species with fewer records.")

_pool: ProcessPoolExecutor | None = None


def _child_init():
    os.nice(10)  # keep the web API responsive (health checks) on the free plan's small CPU share
    from ..db import engine, init_db

    engine.dispose(close=False)  # never reuse a database connection inherited from the parent
    init_db()  # idempotent; makes sure the tables exist in the database this process uses


def _get_pool() -> ProcessPoolExecutor:
    global _pool
    if _pool is None:
        ctx = multiprocessing.get_context("forkserver")
        ctx.set_forkserver_preload(["app.routers.core", "app.routers.modeling", "app.services.jobs_impl"])
        _pool = ProcessPoolExecutor(max_workers=1, mp_context=ctx, max_tasks_per_child=1, initializer=_child_init)
    return _pool


async def run(fn_name: str, *args):
    """Run app.services.jobs_impl.<fn_name>(*args) in a child process (or inline if jobs_in_subprocess=False)."""
    from . import jobs_impl

    fn = getattr(jobs_impl, fn_name)
    if not get_settings().jobs_in_subprocess:
        return await asyncio.to_thread(fn, *args)
    global _pool
    try:
        return await asyncio.get_running_loop().run_in_executor(_get_pool(), fn, *args)
    except BrokenProcessPool:
        _pool = None
        raise MemoryError(OUT_OF_MEMORY) from None
