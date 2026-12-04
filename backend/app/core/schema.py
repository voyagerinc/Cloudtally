"""The database's schema against the program's: an update that brought new code without running its database
migrations (files copied by hand, an update stopped half-way) leaves columns and tables missing, and every
screen using them fails. At startup the app brings its database up to date itself."""
import logging
from pathlib import Path

from sqlalchemy import inspect

log = logging.getLogger("schema")
BACKEND = Path(__file__).resolve().parents[2]


def _config():
    from alembic.config import Config
    # no ini file: the migrations' env.py would otherwise reset the running app's logging from it
    cfg = Config()
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))   # whatever folder the app runs from
    return cfg


def state(engine) -> dict:
    """{"current": revision or None, "head": the program's latest, "managed": the database has a migration history}."""
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory
    head = ScriptDirectory.from_config(_config()).get_current_head()
    with engine.connect() as conn:
        managed = inspect(conn).has_table("alembic_version")
        current = MigrationContext.configure(conn).get_current_revision() if managed else None
    return {"current": current, "head": head, "managed": managed}


def ensure_up_to_date(engine) -> dict:
    """Applies the program's missing migrations. A database without a migration history (made some other way)
    is left alone. Never raises: a failure is logged and the app starts as it would have."""
    try:
        s = state(engine)
        if s["managed"] and s["current"] != s["head"]:
            from alembic import command
            log.warning("database schema %s is behind the program (%s): updating it", s["current"], s["head"])
            command.upgrade(_config(), "head")
            s = {**s, "updated_from": s["current"], "current": state(engine)["current"]}
            log.warning("database schema updated to %s", s["current"])
        return s
    except Exception:
        log.exception("could not check or update the database schema")
        return {"error": True}


MISSING = ("does not exist", "undefinedcolumn", "undefinedtable")


def looks_outdated(exc: BaseException) -> bool:
    """A database error that says a column or table is missing: the database is older than the program."""
    text = f"{type(exc).__name__} {exc} {type(getattr(exc, 'orig', None)).__name__}".lower()
    return any(k in text for k in MISSING)
