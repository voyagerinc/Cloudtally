"""Server errors, kept so they can be found and fixed: every unhandled error gets a short reference, shown to
the user with the message, and is written with its full details to logs/errors.log (one JSON record per line,
never committed or packaged). Admin > Error log lists them."""
import json
import threading
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from app.core.config import settings

KEEP = 500                     # records read back for the Error log tab
MAX_BYTES = 5_000_000          # the file is rolled over to errors.log.1 past this size
_lock = threading.Lock()


def log_path() -> Path:
    if settings.error_log:
        return Path(settings.error_log)
    return Path(__file__).resolve().parents[2] / "logs" / "errors.log"


def record(request, exc: BaseException) -> str:
    """Writes the error and returns its reference."""
    ref = uuid.uuid4().hex[:8].upper()
    user = getattr(getattr(request, "state", None), "user", None)
    query = dict(request.query_params) if request is not None else {}
    rec = {
        "ref": ref, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": request.method if request is not None else None,
        "path": request.url.path if request is not None else None,
        "query": {k: v for k, v in query.items() if k.lower() not in ("token", "password", "api_key", "key")},
        "user": getattr(user, "username", None),
        "error": type(exc).__name__, "message": str(exc)[:2000],
        "trace": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-20000:],
    }
    path = log_path()
    with _lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > MAX_BYTES:
                path.replace(path.with_name(path.name + ".1"))
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass                # logging must never turn one error into another
    return ref


def recent(limit: int = 200) -> list[dict]:
    """The latest errors, newest first."""
    path = log_path()
    out: deque = deque(maxlen=min(limit, KEEP))
    with _lock:
        try:
            with path.open(encoding="utf-8") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            return []
    return list(reversed(out))


def clear() -> int:
    path = log_path()
    n = len(recent(KEEP))
    with _lock:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return n
