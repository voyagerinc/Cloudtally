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
