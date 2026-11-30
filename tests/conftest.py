from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCHING_DB_PATH", str(tmp_path / "matching.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def client_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("MATCHING_DB_PATH", str(tmp_path / "matching.db"))
    clients = []

    def make():
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    def stop(c):
        if c in clients:
            clients.remove(c)
        c.__exit__(None, None, None)

    make.stop = stop
    yield make
    for c in reversed(clients):
        c.__exit__(None, None, None)


def add_sponsor(client, name, quota, projects):
    r = client.post(
        "/sponsors",
        json={"name": name, "quota_cents": quota, "projects": projects},
    )
    assert r.status_code == 201, r.text
    return r.json()


def add_donation(client, project, amount, donor="捐款人"):
    r = client.post(
        "/donations",
        json={"donor_name": donor, "project": project, "amount_cents": amount},
    )
    assert r.status_code == 201, r.text
    return r.json()


def trial(client):
    r = client.post("/trials")
    assert r.status_code == 201, r.text
    return r.json()


def trial_entry(t, donation_id):
    return next(d for d in t["donations"] if d["donation_id"] == donation_id)


def issue(client, trial_id, donation_id):
    return client.post(
        "/vouchers",
        json={"trial_id": trial_id, "donation_id": donation_id},
    )
