"""The child-process job path used in production (services/jobs.py)."""
import asyncio
import json

from app.config import get_settings
from app.services import jobs


def test_occurrences_job_runs_in_child_process(monkeypatch):
    monkeypatch.setattr(get_settings(), "jobs_in_subprocess", True)
    body = asyncio.run(jobs.run("occurrences", "demo:1", "demo", []))
    d = json.loads(body)
    assert d["provenance"] == "DEMO DATA" and len(d["records"]) > 10
    assert {t["test"] for t in d["qc"]["tests"]} >= {"country", "centroid", "capital", "sea", "institution"}


def test_gap_job_runs_in_child_process(monkeypatch):
    monkeypatch.setattr(get_settings(), "jobs_in_subprocess", True)
    g = asyncio.run(jobs.run("gap", [-75.4, -12.1, -75.1, -11.8], 0.02, "demo"))
    assert g["provenance"] == "DEMO DATA" and g["layer"]["width"] > 0
