import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI

logger = logging.getLogger("aaron.perbaikan_bridge")

MOUNT_PREFIX = "/perbaikan-iot"


class PerbaikanIoTBridge:
    """Fail-soft ASGI mount & bootstrapper for embedded perbaikan-iot Single Unified API."""

    def __init__(self) -> None:
        self._enabled: bool = os.getenv("AARON_EMBED_PERBAIKAN_IOT", "true").strip().lower() not in ("0", "false", "no", "off")
        self._mounted: bool = False
        self._bootstrapped: bool = False
        self._error: str = ""
        self._source_dir: Optional[Path] = None
        self._migrations_dir: Optional[Path] = None
        self._alembic_ini: Optional[Path] = None
        self._db_name: str = os.getenv("PERBAIKAN_PG_DB", "perbaikan_iot").strip() or "perbaikan_iot"

    def _resolve_paths(self) -> Optional[Path]:
        # Layout 1: Docker image (/app/perbaikan_iot, /app/perbaikan_migrations, /app/perbaikan_alembic.ini)
        app_root = Path(__file__).resolve().parents[1]
        if (app_root / "perbaikan_iot" / "main.py").exists():
            self._source_dir = app_root
            mig = app_root / "perbaikan_migrations"
            ini = app_root / "perbaikan_alembic.ini"
            self._migrations_dir = mig if mig.exists() else None
            self._alembic_ini = ini if ini.exists() else None
            return app_root

        # Layout 2: Local monorepo checkout (<repo>/perbaikan-iot/backend/perbaikan_iot)
        repo_backend = app_root.parent / "perbaikan-iot" / "backend"
        if (repo_backend / "perbaikan_iot" / "main.py").exists():
            self._source_dir = repo_backend
            mig = repo_backend / "migrations"
            ini = repo_backend / "alembic.ini"
            self._migrations_dir = mig if mig.exists() else None
            self._alembic_ini = ini if ini.exists() else None
            return repo_backend

        return None

    def is_mounted(self) -> bool:
        return self._mounted

    def db_name(self) -> str:
        return self._db_name

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self._enabled,
            "mounted": self._mounted,
            "bootstrapped": self._bootstrapped,
            "mount_path": MOUNT_PREFIX if self._mounted else "",
            "db_name": self._db_name,
            "error": self._error,
        }

    def mount_into(self, parent_app: FastAPI) -> bool:
        if not self._enabled:
            self._error = "disabled_by_env"
            logger.info("Embedded perbaikan-iot API disabled (AARON_EMBED_PERBAIKAN_IOT=false).")
            return False

        src = self._resolve_paths()
        if src is None:
            self._error = "perbaikan_iot_package_not_found"
            logger.warning("Embedded perbaikan-iot package not found; running Aaron Core standalone.")
            return False

        src_str = str(src)
        if src_str not in sys.path:
            sys.path.insert(0, src_str)

        try:
            from perbaikan_iot.core.config import settings as p_settings
            from perbaikan_iot.main import app as perbaikan_app

            self._db_name = (p_settings.PG_DB or self._db_name).strip()
            parent_app.mount(MOUNT_PREFIX, perbaikan_app)
            self._mounted = True
            self._error = ""
            logger.info("Mounted perbaikan-iot Single Unified API at %s (db=%s)", MOUNT_PREFIX, self._db_name)
            return True
        except Exception as exc:
            self._mounted = False
            self._error = str(exc)[:300]
            logger.warning("Failed to mount embedded perbaikan-iot API (non-fatal): %s", exc)
            return False

    def _ensure_postgres_db(self, db_manager) -> None:
        if getattr(db_manager, "backend", "") != "postgresql":
            return
        try:
            import re as _re
            if not _re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$", self._db_name):
                return
            admin_conn = db_manager._pg_connect(dbname="postgres", autocommit=True)
            try:
                with admin_conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (self._db_name,))
                    if not cur.fetchone():
                        from .config import settings as aaron_settings
                        cur.execute(f'CREATE DATABASE "{self._db_name}" OWNER "{aaron_settings.pg_user}"')
                        logger.info("Created PostgreSQL database '%s' for embedded perbaikan-iot.", self._db_name)
            finally:
                admin_conn.close()
        except Exception as exc:
            logger.warning("Ensure PostgreSQL DB '%s' skipped (non-fatal): %s", self._db_name, exc)

    def bootstrap(self, db_manager) -> Dict[str, Any]:
        """Fail-soft DB creation, Alembic migration (or metadata fallback) & idempotent seed."""
        if not self._mounted:
            return {"ok": False, "skipped": True, "reason": self._error or "not_mounted"}

        try:
            self._ensure_postgres_db(db_manager)

            from perbaikan_iot.core.config import settings as p_settings
            from perbaikan_iot.core.database import Base, engine
            import perbaikan_iot.models  # noqa: F401 - register ORM models
            from perbaikan_iot.services.seed import run_seed

            db_url = p_settings.sqlalchemy_database_url
            migrated = False
            if self._alembic_ini and self._migrations_dir and not db_url.startswith("sqlite"):
                try:
                    from alembic import command
                    from alembic.config import Config

                    alembic_cfg = Config(str(self._alembic_ini))
                    alembic_cfg.set_main_option("script_location", str(self._migrations_dir))
                    alembic_cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
                    command.upgrade(alembic_cfg, "head")
                    migrated = True
                except Exception as mig_exc:
                    logger.warning("Alembic upgrade head failed for perbaikan-iot (%s); falling back to create_all.", mig_exc)

            if not migrated:
                Base.metadata.create_all(bind=engine)

            run_seed()
            self._bootstrapped = True
            self._error = ""
            logger.info("Embedded perbaikan-iot bootstrap complete (migrated=%s, url_scheme=%s).", migrated, db_url.split(":", 1)[0])
            return {"ok": True, "migrated": migrated, "db_name": self._db_name}
        except Exception as exc:
            self._bootstrapped = False
            self._error = str(exc)[:300]
            logger.warning("Embedded perbaikan-iot bootstrap warning (non-fatal): %s", exc)
            return {"ok": False, "error": self._error}


perbaikan_bridge = PerbaikanIoTBridge()
