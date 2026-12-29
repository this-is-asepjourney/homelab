import gzip
import io
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import settings

logger = logging.getLogger("aaron.storage")

try:
    import urllib3
    from minio import Minio
except ImportError:
    Minio = None  # type: ignore
    urllib3 = None  # type: ignore


DEFAULT_BUCKETS = ["aaron-core", "backups", "images", "stock-umkm", "homelab-storage"]


class AaronStorageManager:
    """Unified Object Storage (MinIO / Silo S3) & Local Storage Gateway."""

    def __init__(self) -> None:
        self.client = None
        if Minio is not None:
            try:
                http_client = urllib3.PoolManager(timeout=urllib3.Timeout(connect=2.0, read=30.0), retries=False) if urllib3 else None
                self.client = Minio(
                    settings.minio_endpoint,
                    access_key=settings.minio_access_key,
                    secret_key=settings.minio_secret_key,
                    secure=settings.minio_secure,
                    http_client=http_client,
                )
            except Exception as exc:
                logger.warning("MinIO client init error: %s", exc)

    def ensure_buckets(self) -> List[str]:
        ensured: List[str] = []
        if self.client is None:
            return ensured
        for name in DEFAULT_BUCKETS:
            try:
                if not self.client.bucket_exists(name):
                    self.client.make_bucket(name)
                ensured.append(name)
            except Exception as exc:
                logger.debug("Bucket ensure skipped for %s: %s", name, exc)
        return ensured

    def overview(self) -> Dict[str, Any]:
        s3_info = self._s3_overview()
        local_info = self._local_overview()
        manifest = settings.read_storage_json("manifest.json", {})
        return {
            "s3": s3_info,
            "local": local_info,
            "manifest": manifest,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    def _s3_overview(self) -> Dict[str, Any]:
        if self.client is None:
            return {"status": "unavailable", "endpoint": settings.minio_endpoint, "buckets": []}
        try:
            buckets_out = []
            for b in self.client.list_buckets():
                count = 0
                total_size = 0
                try:
                    for obj in self.client.list_objects(b.name, recursive=True):
                        count += 1
                        total_size += int(obj.size or 0)
                except Exception:
                    pass
                buckets_out.append({
                    "name": b.name,
                    "created_at": b.creation_date.isoformat() if b.creation_date else None,
                    "object_count": count,
                    "size_bytes": total_size,
                })
            return {
                "status": "online",
                "endpoint": settings.minio_endpoint,
                "buckets": buckets_out,
                "total_objects": sum(b["object_count"] for b in buckets_out),
                "total_size_bytes": sum(b["size_bytes"] for b in buckets_out),
            }
        except Exception as exc:
            return {"status": "offline", "endpoint": settings.minio_endpoint, "error": str(exc), "buckets": []}

    def _local_overview(self) -> Dict[str, Any]:
        base = settings.storage_dir
        files: List[Dict[str, Any]] = []
        total_size = 0
        if base.exists():
            for p in sorted(base.rglob("*")):
                if p.is_file() and not p.name.endswith((".db-shm", ".db-wal")):
                    sz = p.stat().st_size
                    total_size += sz
                    files.append({
                        "path": str(p.relative_to(base)).replace("\\", "/"),
                        "size_bytes": sz,
                        "modified_at": datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).isoformat(),
                    })
        return {
            "base_dir": str(base),
            "file_count": len(files),
            "total_size_bytes": total_size,
            "files": files[:100],
        }

    def list_objects(self, bucket: str, prefix: str = "") -> List[Dict[str, Any]]:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        out = []
        for obj in self.client.list_objects(bucket, prefix=prefix, recursive=True):
            out.append({
                "key": obj.object_name,
                "size_bytes": int(obj.size or 0),
                "etag": obj.etag,
                "last_modified": obj.last_modified.isoformat() if obj.last_modified else None,
            })
        return out

    def upload_bytes(self, bucket: str, object_key: str, data: bytes, content_type: str = "application/octet-stream") -> Dict[str, Any]:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        if not self.client.bucket_exists(bucket):
            self.client.make_bucket(bucket)
        stream = io.BytesIO(data)
        self.client.put_object(bucket, object_key, stream, length=len(data), content_type=content_type)
        return {"bucket": bucket, "key": object_key, "size_bytes": len(data)}

    def upload_file(self, bucket: str, object_key: str, file_path: Path, content_type: str = "application/octet-stream") -> Dict[str, Any]:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        if not self.client.bucket_exists(bucket):
            self.client.make_bucket(bucket)
        self.client.fput_object(bucket, object_key, str(file_path), content_type=content_type)
        return {"bucket": bucket, "key": object_key, "size_bytes": file_path.stat().st_size}

    def presigned_download(self, bucket: str, object_key: str, expires_minutes: int = 30) -> str:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        return self.client.presigned_get_object(bucket, object_key, expires=timedelta(minutes=expires_minutes))

    def get_object_bytes(self, bucket: str, object_key: str) -> bytes:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        resp = self.client.get_object(bucket, object_key)
        try:
            return resp.read()
        finally:
            resp.close()
            resp.release_conn()

    def delete_object(self, bucket: str, object_key: str) -> Dict[str, Any]:
        if self.client is None:
            raise RuntimeError("MinIO client unavailable")
        self.client.remove_object(bucket, object_key)
        return {"ok": True, "bucket": bucket, "key": object_key}

    def prune_s3_backups(self, engine: str, db_name: str, keep: Optional[int] = None) -> int:
        """Apply retention policy to MinIO 'backups' bucket so S3 does not grow unbounded."""
        if self.client is None:
            return 0
        limit = max(1, int(keep if keep is not None else settings.backup_retention))
        prefix = f"db-dumps/{engine}/{engine}_{db_name}_"
        pruned = 0
        try:
            objs = list(self.client.list_objects("backups", prefix=prefix, recursive=True))
            objs.sort(key=lambda o: o.last_modified or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
            for old_obj in objs[limit:]:
                try:
                    self.client.remove_object("backups", old_obj.object_name)
                    pruned += 1
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("S3 backup retention skipped: %s", exc)
        return pruned

    def restore_database_dump(
        self,
        db_manager,
        engine: str,
        target_db: str,
        object_key: str,
        source: str = "local",
        dry_run: bool = True,
        actor: str = "system",
    ) -> Dict[str, Any]:
        """Verify and optionally restore a .sql / .sql.gz backup dump into PostgreSQL or MySQL."""
        import re as _re

        if engine not in ("postgresql", "mysql"):
            raise ValueError("Engine restore hanya mendukung postgresql atau mysql.")
        if not _re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{0,62}$", target_db or ""):
            raise ValueError("Nama database target tidak valid.")
        clean_key = (object_key or "").strip().lstrip("/")
        if not clean_key or ".." in clean_key:
            raise ValueError("Object key / filename backup tidak valid.")
        if not clean_key.endswith((".sql.gz", ".sql")):
            raise ValueError("Hanya file dump .sql atau .sql.gz yang dapat di-restore (snapshot JSON tidak bisa di-restore langsung).")

        raw_bytes = b""
        if source == "s3":
            raw_bytes = self.get_object_bytes("backups", clean_key)
        else:
            local_path = (settings.storage_dir / "backups" / Path(clean_key).name).resolve()
            backup_root = (settings.storage_dir / "backups").resolve()
            if not str(local_path).startswith(str(backup_root)) or not local_path.exists():
                raise ValueError(f"File backup lokal tidak ditemukan: {clean_key}")
            raw_bytes = local_path.read_bytes()

        sql_bytes = gzip.decompress(raw_bytes) if clean_key.endswith(".gz") else raw_bytes
        preview = sql_bytes[:400].decode("utf-8", errors="replace")

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "engine": engine,
                "database": target_db,
                "source": source,
                "object_key": clean_key,
                "compressed_bytes": len(raw_bytes),
                "sql_bytes": len(sql_bytes),
                "preview": preview,
            }

        if engine == "postgresql":
            psql_bin = shutil.which("psql")
            if not psql_bin:
                raise RuntimeError("Binary psql tidak tersedia di container.")
            env = {**os.environ, "PGPASSWORD": settings.pg_password}
            cmd = [psql_bin, "-h", settings.pg_host, "-p", str(settings.pg_port), "-U", settings.pg_user, "-d", target_db, "-v", "ON_ERROR_STOP=1"]
            proc = subprocess.run(cmd, input=sql_bytes, env=env, capture_output=True, timeout=180)
        else:
            mysql_bin = shutil.which("mysql") or shutil.which("mariadb")
            if not mysql_bin:
                raise RuntimeError("Binary mysql client tidak tersedia di container.")
            user = "root" if settings.mysql_root_password else settings.mysql_user
            pwd = settings.mysql_root_password or settings.mysql_password
            cmd = [mysql_bin, "-h", settings.mysql_host, "-P", str(settings.mysql_port), "-u", user, f"-p{pwd}", target_db]
            proc = subprocess.run(cmd, input=sql_bytes, capture_output=True, timeout=180)

        if proc.returncode != 0:
            err_txt = proc.stderr.decode("utf-8", errors="replace")[:500]
            db_manager.record_event("error", "storage-manager", "db_restore_failed", f"Restore {engine}/{target_db} gagal: {err_txt}", actor=actor)
            raise RuntimeError(f"Restore gagal (exit {proc.returncode}): {err_txt}")

        db_manager.record_event(
            "action",
            "storage-manager",
            "db_restore_completed",
            f"Restore {engine}/{target_db} dari {source}:{clean_key} selesai ({len(sql_bytes)} B)",
            actor=actor,
        )
        return {
            "ok": True,
            "dry_run": False,
            "engine": engine,
            "database": target_db,
            "source": source,
            "object_key": clean_key,
            "sql_bytes": len(sql_bytes),
        }

    def backup_configs_snapshot(self, db_manager) -> Dict[str, Any]:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        snapshot = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "managed_by": "aaron-core",
            "notification_settings": settings.read_storage_json("config/notification_settings.json", {}),
            "prometheus_settings": settings.read_storage_json("config/prometheus_settings.json", {}),
            "manifest": settings.read_storage_json("manifest.json", {}),
            "services": db_manager.query_all(
                "SELECT slug, name, category, local_domain, public_domain, port, status FROM aaron_services ORDER BY id",
                "SELECT slug, name, category, local_domain, public_domain, port, status FROM aaron_services ORDER BY id",
            ),
        }
        raw = json.dumps(snapshot, indent=2, ensure_ascii=False).encode("utf-8")
        key = f"aaron-snapshots/homelab_config_{ts}.json"

        # Always save locally in storage/backups
        local_target = settings.storage_dir / "backups" / f"homelab_config_{ts}.json"
        local_target.parent.mkdir(parents=True, exist_ok=True)
        local_target.write_bytes(raw)

        uploaded_s3 = False
        if self.client is not None:
            try:
                self.upload_bytes("backups", key, raw, content_type="application/json")
                uploaded_s3 = True
            except Exception as exc:
                logger.warning("S3 backup upload skipped: %s", exc)

        db_manager.record_backup(
            backup_type="config",
            target_name="homelab_config",
            bucket_name="backups" if uploaded_s3 else "local",
            object_key=key if uploaded_s3 else str(local_target.name),
            size_bytes=len(raw),
            notes="Uploaded to MinIO + saved locally" if uploaded_s3 else "Saved to local storage/backups",
        )
        db_manager.record_event("action", "storage-manager", "backup_created", f"Config snapshot backup saved ({len(raw)} bytes)")
        return {
            "status": "completed",
            "object_key": key,
            "local_file": str(local_target.name),
            "uploaded_to_s3": uploaded_s3,
            "size_bytes": len(raw),
        }

    def get_config_settings(self) -> Dict[str, Any]:
        return {
            "notification_settings": settings.read_storage_json("config/notification_settings.json", {}),
            "prometheus_settings": settings.read_storage_json("config/prometheus_settings.json", {}),
        }

    def update_notification_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        settings.write_storage_json("config/notification_settings.json", payload)
        return payload

    @staticmethod
    def _stream_cmd_to_gzip(
        cmd: List[str],
        dest_path: Path,
        env: Optional[Dict[str, str]] = None,
        timeout_sec: int = 180,
    ) -> bool:
        """Stream subprocess stdout directly into a gzip file in 64 KB chunks (O(1) RAM)."""
        proc = None
        timer = None
        timed_out = [False]
        try:
            proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def _kill_on_timeout() -> None:
                timed_out[0] = True
                try:
                    proc.kill()
                except Exception:
                    pass

            timer = threading.Timer(timeout_sec, _kill_on_timeout)
            timer.daemon = True
            timer.start()

            total_in = 0
            with gzip.open(dest_path, "wb", compresslevel=5) as gz_out:
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(65536)
                    if not chunk:
                        break
                    gz_out.write(chunk)
                    total_in += len(chunk)

            proc.wait(timeout=10)
            ok = (
                not timed_out[0]
                and proc.returncode == 0
                and total_in > 0
                and dest_path.exists()
                and dest_path.stat().st_size > 0
            )
            if not ok and dest_path.exists():
                try:
                    dest_path.unlink()
                except Exception:
                    pass
            return ok
        except Exception as exc:
            logger.warning("Streaming DB dump failed for %s: %s", cmd[0] if cmd else "cmd", exc)
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            if dest_path.exists():
                try:
                    dest_path.unlink()
                except Exception:
                    pass
            return False
        finally:
            if timer is not None:
                timer.cancel()
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

    def backup_database_dump(self, db_manager, engine: str = "postgresql", target_db: Optional[str] = None) -> Dict[str, Any]:
        """Create gzipped SQL dump via streaming pg_dump/mysqldump (O(1) RAM, safe JSON fallback), upload to MinIO & apply retention."""
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        db_name = target_db or (settings.pg_db if engine == "postgresql" else settings.mysql_db)
        backup_dir = settings.storage_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)

        filename = f"{engine}_{db_name}_{ts}.sql.gz"
        local_path = backup_dir / filename
        method = "fallback-json"
        streamed = False

        if engine == "postgresql" and shutil.which("pg_dump"):
            env = {**os.environ, "PGPASSWORD": settings.pg_password}
            cmd = ["pg_dump", "-h", settings.pg_host, "-p", str(settings.pg_port), "-U", settings.pg_user, "-d", db_name, "--no-owner"]
            if self._stream_cmd_to_gzip(cmd, local_path, env=env, timeout_sec=180):
                method = "pg_dump_stream"
                streamed = True
        elif engine == "mysql" and (shutil.which("mysqldump") or shutil.which("mariadb-dump")):
            bin_name = shutil.which("mysqldump") or shutil.which("mariadb-dump") or "mysqldump"
            user = "root" if settings.mysql_root_password else settings.mysql_user
            pwd = settings.mysql_root_password or settings.mysql_password
            cmd = [bin_name, "--single-transaction", "--quick", "-h", settings.mysql_host, "-P", str(settings.mysql_port), "-u", user, f"-p{pwd}", db_name]
            if self._stream_cmd_to_gzip(cmd, local_path, timeout_sec=180):
                method = "mysqldump_stream"
                streamed = True

        if not streamed:
            # Safe fallback snapshot if pg_dump/mysqldump binary or DB server is unreachable
            filename = f"{engine}_{db_name}_{ts}.snapshot.json.gz"
            local_path = backup_dir / filename
            fallback_payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "engine": engine,
                "database": db_name,
                "method": "aaron-metadata-fallback",
                "engines_overview": db_manager.inspect_all_engines(),
            }
            with gzip.open(local_path, "wb", compresslevel=5) as gz_out:
                gz_out.write(json.dumps(fallback_payload, indent=2, ensure_ascii=False).encode("utf-8"))

        file_size = local_path.stat().st_size
        object_key = f"db-dumps/{engine}/{filename}"
        uploaded_s3 = False
        if self.client is not None:
            try:
                self.upload_file("backups", object_key, local_path, content_type="application/gzip")
                uploaded_s3 = True
            except Exception as exc:
                logger.warning("S3 DB backup upload skipped: %s", exc)

        # Apply local & S3 retention (keep newest N files per engine_db prefix)
        prefix = f"{engine}_{db_name}_"
        matching = sorted([p for p in backup_dir.glob(f"{prefix}*") if p.is_file()], key=lambda p: p.stat().st_mtime, reverse=True)
        pruned_local = 0
        for old_file in matching[max(1, settings.backup_retention):]:
            try:
                old_file.unlink()
                pruned_local += 1
            except Exception:
                pass
        pruned_s3 = self.prune_s3_backups(engine, db_name) if uploaded_s3 else 0

        notes = f"Method={method}; S3={'yes' if uploaded_s3 else 'local-only'}; pruned_local={pruned_local}; pruned_s3={pruned_s3}"
        db_manager.record_backup(
            backup_type=engine,
            target_name=db_name,
            bucket_name="backups" if uploaded_s3 else "local",
            object_key=object_key if uploaded_s3 else filename,
            size_bytes=file_size,
            notes=notes,
        )
        db_manager.record_event("action", "backup-scheduler", "db_backup_completed", f"Backup {engine}/{db_name} selesai ({file_size} bytes, {method})")
        return {
            "ok": True,
            "engine": engine,
            "database": db_name,
            "method": method,
            "filename": filename,
            "object_key": object_key,
            "uploaded_to_s3": uploaded_s3,
            "size_bytes": file_size,
            "pruned_local": pruned_local,
            "pruned_s3": pruned_s3,
        }
