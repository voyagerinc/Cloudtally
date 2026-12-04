"""Unexpected server errors: a reference for the user, the details in the error log for a super admin."""
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app.api.deps import CurrentUser
from app.core import errorlog
from app.core.config import settings
from app.core.security import hash_key
from app.main import app
from app.models import User

boom = APIRouter()


@boom.get("/api/v1/test-boom")
def _boom(user: CurrentUser, n: int = 1):
    raise ZeroDivisionError(f"division by zero (n={n})")


app.include_router(boom)


def test_an_unexpected_error_gets_a_reference_and_is_logged(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "error_log", str(tmp_path / "errors.log"))
    db.add_all([User(username="el-boss", api_key_hash=hash_key("k-el"), is_superadmin=True),
                User(username="el-clerk", api_key_hash=hash_key("k-clerk"))])
    db.commit()
    api = TestClient(app, raise_server_exceptions=False)
    boss, clerk = {"X-API-Key": "k-el"}, {"X-API-Key": "k-clerk"}

    r = api.get("/api/v1/test-boom?n=7&password=secret", headers=clerk)
    assert r.status_code == 500
    ref = r.json()["error_ref"]
    assert len(ref) == 8 and f"Error ref {ref}" in r.json()["detail"] and "Error log" in r.json()["detail"]

    assert api.get("/api/v1/admin/system/errors", headers=clerk).status_code == 403     # super admins only
    log = api.get("/api/v1/admin/system/errors", headers=boss).json()
    e = log["errors"][0]
    assert (e["ref"], e["path"], e["user"], e["error"]) == (ref, "/api/v1/test-boom", "el-clerk", "ZeroDivisionError")
    assert e["query"] == {"n": "7"} and "password" not in e["query"]                  # secrets never written
    assert "division by zero (n=7)" in e["message"] and "_boom" in e["trace"]

    api.get("/api/v1/test-boom?n=8", headers=clerk)
    assert [x["query"]["n"] for x in errorlog.recent()] == ["8", "7"]                 # newest first
    assert api.delete("/api/v1/admin/system/errors", headers=boss).json() == {"cleared": 2}
    assert api.get("/api/v1/admin/system/errors", headers=boss).json()["errors"] == []


old_db = APIRouter()


@old_db.get("/api/v1/test-old-db")
def _old_db(user: CurrentUser):
    from sqlalchemy.exc import ProgrammingError
    raise ProgrammingError("SELECT tally_connectors.auto_pull", {}, Exception('column tally_connectors.auto_pull does not exist'))


app.include_router(old_db)


def test_a_database_older_than_the_program_is_named_and_updated_at_startup(db, tmp_path, monkeypatch):
    from app.core import schema
    from app.core.db import engine
    monkeypatch.setattr(settings, "error_log", str(tmp_path / "errors.log"))
    db.add(User(username="od-user", api_key_hash=hash_key("k-od")))
    db.commit()
    r = TestClient(app, raise_server_exceptions=False).get("/api/v1/test-old-db", headers={"X-API-Key": "k-od"})
    assert r.status_code == 500 and "The database is older than this version" in r.json()["detail"]
    assert "init-db" in r.json()["detail"]
    assert not schema.looks_outdated(ZeroDivisionError("division by zero"))
    # the test database has no migration history (made from the models): the startup check leaves it alone
    s = schema.ensure_up_to_date(engine)
    assert s["managed"] is False and "updated_from" not in s and s["head"]
