import json
import logging
import re
from typing import Any, Dict, List, Optional

from .auth import VALID_ROLES, generate_api_key, hash_password
from .db_manager import AaronDBManager

logger = logging.getLogger("aaron.projects")

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
VALID_PROJECT_STATUS = ("active", "maintenance", "archived")


def _normalize_slug(raw: str) -> str:
    slug = (raw or "").strip().lower().replace(" ", "-")
    if not SLUG_RE.match(slug):
        raise ValueError("Slug harus 2-63 karakter (huruf kecil, angka, '-' atau '_').")
    return slug


def _parse_service_slugs(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            return [x.strip() for x in raw.split(",") if x.strip()]
    return []


class AaronProjectManager:
    """Manages Project Workspaces, Team Users/RBAC, Memberships, and Scoped API Keys."""

    def __init__(self, db: AaronDBManager) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------
    def _decorate_project(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(row)
        out["service_slugs"] = _parse_service_slugs(row.get("service_slugs"))
        return out

    def list_projects(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        if status and status != "all":
            rows = self.db.query_all(
                "SELECT * FROM aaron_projects WHERE status = %s ORDER BY slug ASC",
                "SELECT * FROM aaron_projects WHERE status = ? ORDER BY slug ASC",
                (status,),
            )
        else:
            rows = self.db.query_all(
                "SELECT * FROM aaron_projects ORDER BY slug ASC",
                "SELECT * FROM aaron_projects ORDER BY slug ASC",
            )
        return [self._decorate_project(r) for r in rows]

    def get_project(self, slug: str) -> Optional[Dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM aaron_projects WHERE slug = %s",
            "SELECT * FROM aaron_projects WHERE slug = ?",
            (slug,),
        )
        if not rows:
            return None
        proj = self._decorate_project(rows[0])
        proj["members"] = self.list_members(slug)
        proj["api_keys"] = self.list_api_keys(project_slug=slug)
        return proj

    def upsert_project(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        slug = _normalize_slug(str(payload.get("slug", "")))
        name = str(payload.get("name") or slug).strip()
        description = str(payload.get("description", "")).strip()
        status = str(payload.get("status", "active")).strip().lower()
        if status not in VALID_PROJECT_STATUS:
            status = "active"
        owner_username = str(payload.get("owner_username") or actor).strip()
        repo_url = str(payload.get("repo_url", "")).strip()
        docs_url = str(payload.get("docs_url", "")).strip()
        local_domain = str(payload.get("local_domain", "")).strip()
        public_domain = str(payload.get("public_domain", "")).strip()
        db_name = str(payload.get("db_name", "")).strip()
        minio_bucket = str(payload.get("minio_bucket", "")).strip()
        mqtt_prefix = str(payload.get("mqtt_prefix", "")).strip()
        runbook_md = str(payload.get("runbook_md", "")).strip()
        service_slugs = _parse_service_slugs(payload.get("service_slugs", []))
        slugs_json = json.dumps(service_slugs, ensure_ascii=False)

        self.db.execute(
            """
            INSERT INTO aaron_projects
            (slug, name, description, status, owner_username, repo_url, docs_url, local_domain, public_domain,
             db_name, minio_bucket, mqtt_prefix, runbook_md, service_slugs, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
            ON CONFLICT (slug) DO UPDATE SET
                name = EXCLUDED.name,
                description = EXCLUDED.description,
                status = EXCLUDED.status,
                owner_username = EXCLUDED.owner_username,
                repo_url = EXCLUDED.repo_url,
                docs_url = EXCLUDED.docs_url,
                local_domain = EXCLUDED.local_domain,
                public_domain = EXCLUDED.public_domain,
                db_name = EXCLUDED.db_name,
                minio_bucket = EXCLUDED.minio_bucket,
                mqtt_prefix = EXCLUDED.mqtt_prefix,
                runbook_md = EXCLUDED.runbook_md,
                service_slugs = EXCLUDED.service_slugs,
                updated_at = NOW()
            """,
            """
            INSERT INTO aaron_projects
            (slug, name, description, status, owner_username, repo_url, docs_url, local_domain, public_domain,
             db_name, minio_bucket, mqtt_prefix, runbook_md, service_slugs, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT (slug) DO UPDATE SET
                name = excluded.name,
                description = excluded.description,
                status = excluded.status,
                owner_username = excluded.owner_username,
                repo_url = excluded.repo_url,
                docs_url = excluded.docs_url,
                local_domain = excluded.local_domain,
                public_domain = excluded.public_domain,
                db_name = excluded.db_name,
                minio_bucket = excluded.minio_bucket,
                mqtt_prefix = excluded.mqtt_prefix,
                runbook_md = excluded.runbook_md,
                service_slugs = excluded.service_slugs,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                slug, name, description, status, owner_username, repo_url, docs_url,
                local_domain, public_domain, db_name, minio_bucket, mqtt_prefix,
                runbook_md, slugs_json,
            ),
        )
        # Ensure owner is registered as project member
        if owner_username:
            self.upsert_member(slug, owner_username, "owner", actor=actor, record_audit=False)

        self.db.record_event(
            "action",
            "project-manager",
            "project_upserted",
            f"Project '{name}' ({slug}) disimpan oleh {actor}",
            details={"status": status, "service_slugs": service_slugs},
            actor=actor,
            project_slug=slug,
        )
        return self.get_project(slug) or {"slug": slug, "name": name}

    def delete_project(self, slug: str, actor: str = "system") -> bool:
        if slug == "homelab-core":
            raise ValueError("Project 'homelab-core' tidak dapat dihapus.")
        self.db.execute(
            "DELETE FROM aaron_project_members WHERE project_slug = %s",
            "DELETE FROM aaron_project_members WHERE project_slug = ?",
            (slug,),
        )
        self.db.execute(
            "DELETE FROM aaron_api_keys WHERE project_slug = %s",
            "DELETE FROM aaron_api_keys WHERE project_slug = ?",
            (slug,),
        )
        self.db.execute(
            "DELETE FROM aaron_projects WHERE slug = %s",
            "DELETE FROM aaron_projects WHERE slug = ?",
            (slug,),
        )
        self.db.record_event(
            "action",
            "project-manager",
            "project_deleted",
            f"Project '{slug}' dihapus oleh {actor}",
            actor=actor,
            project_slug=slug,
        )
        return True

    def get_project_activity(self, slug: str, limit: int = 50) -> List[Dict[str, Any]]:
        return self.db.get_events(limit=limit, project_slug=slug)

    # ------------------------------------------------------------------
    # Project Memberships
    # ------------------------------------------------------------------
    def list_members(self, project_slug: str) -> List[Dict[str, Any]]:
        return self.db.query_all(
            "SELECT id, project_slug, username, role, added_at FROM aaron_project_members WHERE project_slug = %s ORDER BY username ASC",
            "SELECT id, project_slug, username, role, added_at FROM aaron_project_members WHERE project_slug = ? ORDER BY username ASC",
            (project_slug,),
        )

    def upsert_member(
        self,
        project_slug: str,
        username: str,
        role: str,
        actor: str = "system",
        record_audit: bool = True,
    ) -> Dict[str, Any]:
        uname = (username or "").strip()
        if not uname:
            raise ValueError("Username wajib diisi.")
        safe_role = (role or "viewer").strip().lower()
        if safe_role not in VALID_ROLES:
            raise ValueError(f"Role tidak valid. Pilih salah satu: {', '.join(VALID_ROLES)}.")

        self.db.execute(
            """
            INSERT INTO aaron_project_members (project_slug, username, role)
            VALUES (%s,%s,%s)
            ON CONFLICT (project_slug, username) DO UPDATE SET role = EXCLUDED.role
            """,
            """
            INSERT INTO aaron_project_members (project_slug, username, role)
            VALUES (?,?,?)
            ON CONFLICT (project_slug, username) DO UPDATE SET role = excluded.role
            """,
            (project_slug, uname, safe_role),
        )
        if record_audit:
            self.db.record_event(
                "action",
                "project-manager",
                "member_upserted",
                f"Member '{uname}' ditambahkan/diubah menjadi '{safe_role}' di project '{project_slug}'",
                details={"username": uname, "role": safe_role},
                actor=actor,
                project_slug=project_slug,
            )
        rows = self.db.query_all(
            "SELECT id, project_slug, username, role, added_at FROM aaron_project_members WHERE project_slug = %s AND username = %s",
            "SELECT id, project_slug, username, role, added_at FROM aaron_project_members WHERE project_slug = ? AND username = ?",
            (project_slug, uname),
        )
        return rows[0] if rows else {"project_slug": project_slug, "username": uname, "role": safe_role}

    def remove_member(self, project_slug: str, username: str, actor: str = "system") -> bool:
        self.db.execute(
            "DELETE FROM aaron_project_members WHERE project_slug = %s AND username = %s",
            "DELETE FROM aaron_project_members WHERE project_slug = ? AND username = ?",
            (project_slug, username),
        )
        self.db.record_event(
            "action",
            "project-manager",
            "member_removed",
            f"Member '{username}' dihapus dari project '{project_slug}'",
            details={"username": username},
            actor=actor,
            project_slug=project_slug,
        )
        return True

    # ------------------------------------------------------------------
    # Users & RBAC
    # ------------------------------------------------------------------
    def list_users(self) -> List[Dict[str, Any]]:
        return self.db.query_all(
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users ORDER BY username ASC",
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users ORDER BY username ASC",
        )

    def create_user(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        username = str(payload.get("username", "")).strip().lower()
        if not SLUG_RE.match(username):
            raise ValueError("Username harus 2-63 karakter (huruf kecil, angka, '-' atau '_').")
        password = str(payload.get("password", ""))
        if len(password) < 6:
            raise ValueError("Password minimal 6 karakter.")
        role = str(payload.get("role", "developer")).strip().lower()
        if role not in VALID_ROLES:
            raise ValueError(f"Role tidak valid. Pilih salah satu: {', '.join(VALID_ROLES)}.")
        display_name = str(payload.get("display_name") or username).strip()
        email = str(payload.get("email", "")).strip()
        pw_hash = hash_password(password)
        is_sq = self.db.backend == "sqlite"

        self.db.execute(
            """
            INSERT INTO aaron_users (username, display_name, email, password_hash, role, is_active, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,NOW())
            """,
            """
            INSERT INTO aaron_users (username, display_name, email, password_hash, role, is_active, updated_at)
            VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP)
            """,
            (username, display_name, email, pw_hash, role, 1 if is_sq else True),
        )
        self.db.record_event(
            "action",
            "auth",
            "user_created",
            f"User '{username}' ({role}) dibuat oleh {actor}",
            details={"username": username, "role": role},
            actor=actor,
        )
        rows = self.db.query_all(
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users WHERE username = %s",
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users WHERE username = ?",
            (username,),
        )
        return rows[0]

    def update_user(self, username: str, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        existing = self.db.query_all(
            "SELECT id, username, display_name, email, role, is_active FROM aaron_users WHERE username = %s",
            "SELECT id, username, display_name, email, role, is_active FROM aaron_users WHERE username = ?",
            (username,),
        )
        if not existing:
            raise ValueError(f"User '{username}' tidak ditemukan.")
        cur = existing[0]
        display_name = str(payload.get("display_name", cur.get("display_name") or username)).strip()
        email = str(payload.get("email", cur.get("email") or "")).strip()
        role = str(payload.get("role", cur.get("role") or "viewer")).strip().lower()
        if role not in VALID_ROLES:
            raise ValueError(f"Role tidak valid. Pilih salah satu: {', '.join(VALID_ROLES)}.")
        is_active = bool(payload.get("is_active", cur.get("is_active", True)))
        is_sq = self.db.backend == "sqlite"

        new_pw = payload.get("password")
        if new_pw:
            if len(str(new_pw)) < 6:
                raise ValueError("Password baru minimal 6 karakter.")
            pw_hash = hash_password(str(new_pw))
            self.db.execute(
                "UPDATE aaron_users SET display_name=%s, email=%s, role=%s, is_active=%s, password_hash=%s, updated_at=NOW() WHERE username=%s",
                "UPDATE aaron_users SET display_name=?, email=?, role=?, is_active=?, password_hash=?, updated_at=CURRENT_TIMESTAMP WHERE username=?",
                (display_name, email, role, int(is_active) if is_sq else is_active, pw_hash, username),
            )
        else:
            self.db.execute(
                "UPDATE aaron_users SET display_name=%s, email=%s, role=%s, is_active=%s, updated_at=NOW() WHERE username=%s",
                "UPDATE aaron_users SET display_name=?, email=?, role=?, is_active=?, updated_at=CURRENT_TIMESTAMP WHERE username=?",
                (display_name, email, role, int(is_active) if is_sq else is_active, username),
            )

        self.db.record_event(
            "action",
            "auth",
            "user_updated",
            f"User '{username}' diperbarui oleh {actor} (role={role}, active={is_active})",
            details={"username": username, "role": role, "is_active": is_active},
            actor=actor,
        )
        rows = self.db.query_all(
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users WHERE username = %s",
            "SELECT id, username, display_name, email, role, is_active, created_at, updated_at FROM aaron_users WHERE username = ?",
            (username,),
        )
        return rows[0]

    # ------------------------------------------------------------------
    # Scoped API Keys (SHA-256 hash only in DB)
    # ------------------------------------------------------------------
    def list_api_keys(self, project_slug: Optional[str] = None) -> List[Dict[str, Any]]:
        if project_slug:
            return self.db.query_all(
                "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, last_used_at, created_at FROM aaron_api_keys WHERE project_slug = %s ORDER BY id DESC",
                "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, last_used_at, created_at FROM aaron_api_keys WHERE project_slug = ? ORDER BY id DESC",
                (project_slug,),
            )
        return self.db.query_all(
            "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, last_used_at, created_at FROM aaron_api_keys ORDER BY id DESC",
            "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, last_used_at, created_at FROM aaron_api_keys ORDER BY id DESC",
        )

    def create_api_key(self, payload: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        name = str(payload.get("name", "")).strip()
        if len(name) < 2:
            raise ValueError("Nama API key minimal 2 karakter.")
        project_slug = str(payload.get("project_slug") or "").strip() or None
        if project_slug:
            project_slug = _normalize_slug(project_slug)
        role = str(payload.get("role", "developer")).strip().lower()
        if role not in VALID_ROLES:
            raise ValueError(f"Role tidak valid. Pilih salah satu: {', '.join(VALID_ROLES)}.")

        generated = generate_api_key(prefix="aak")
        is_sq = self.db.backend == "sqlite"
        self.db.execute(
            """
            INSERT INTO aaron_api_keys (name, key_prefix, key_hash, project_slug, role, created_by, is_active)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            """,
            """
            INSERT INTO aaron_api_keys (name, key_prefix, key_hash, project_slug, role, created_by, is_active)
            VALUES (?,?,?,?,?,?,?)
            """,
            (name, generated["key_prefix"], generated["key_hash"], project_slug, role, actor, 1 if is_sq else True),
        )
        self.db.record_event(
            "action",
            "auth",
            "api_key_created",
            f"API key '{name}' ({generated['key_prefix']}...) dibuat untuk project={project_slug or 'global'} role={role}",
            details={"name": name, "key_prefix": generated["key_prefix"], "role": role},
            actor=actor,
            project_slug=project_slug or "",
        )
        rows = self.db.query_all(
            "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, created_at FROM aaron_api_keys WHERE key_hash = %s",
            "SELECT id, name, key_prefix, project_slug, role, created_by, is_active, created_at FROM aaron_api_keys WHERE key_hash = ?",
            (generated["key_hash"],),
        )
        meta = rows[0] if rows else {"name": name, "key_prefix": generated["key_prefix"], "project_slug": project_slug, "role": role}
        return {**meta, "api_key": generated["raw_key"]}

    def revoke_api_key(self, key_id: int, actor: str = "system") -> bool:
        rows = self.db.query_all(
            "SELECT name, project_slug FROM aaron_api_keys WHERE id = %s",
            "SELECT name, project_slug FROM aaron_api_keys WHERE id = ?",
            (key_id,),
        )
        if not rows:
            raise ValueError(f"API key #{key_id} tidak ditemukan.")
        self.db.execute(
            "UPDATE aaron_api_keys SET is_active = FALSE WHERE id = %s",
            "UPDATE aaron_api_keys SET is_active = 0 WHERE id = ?",
            (key_id,),
        )
        self.db.record_event(
            "action",
            "auth",
            "api_key_revoked",
            f"API key #{key_id} ('{rows[0].get('name')}') dicabut oleh {actor}",
            actor=actor,
            project_slug=rows[0].get("project_slug") or "",
        )
        return True
