"""Process management helpers for restarting the Streamlit server from the UI."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from config import BASE_DIR, DATA_DIR


_EPHEMERAL_PROXY_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "all_proxy",
    "GIT_SSL_CAINFO", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE", "AWS_CA_BUNDLE", "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
    "NODE_EXTRA_CA_CERTS", "PIP_CERT",
)


def _clean_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip ephemeral localhost proxy / temp CA env vars so detached servers & git push work directly."""
    env = dict(base_env if base_env is not None else os.environ)
    for k in _EPHEMERAL_PROXY_KEYS:
        val = env.get(k, "")
        if "127.0.0.1:" in val or "proxy_cert_" in val:
            env.pop(k, None)
    return env


def _detect_port(default_port: int = 8501) -> int:
    """Detect `--server.port` from sys.argv if passed, else return `default_port`."""
    args = sys.argv[1:]
    for idx, tok in enumerate(args):
        if tok.startswith("--server.port="):
            try:
                return int(tok.split("=", 1)[1])
            except ValueError:
                pass
        elif tok == "--server.port" and idx + 1 < len(args):
            try:
                return int(args[idx + 1])
            except ValueError:
                pass
    return default_port


def schedule_server_restart(
    port: int | None = None,
    delay_seconds: float = 0.25,
    app_path: Path | None = None,
    log_path: Path | None = None,
) -> Path:
    """Spawn a detached restarter that terminates this server and starts a fresh one.

    Returns the log file path used by the restarted server.
    """
    target_pid = os.getpid()
    target_port = int(port or _detect_port(8501))
    target_app = str(app_path or (BASE_DIR / "app.py"))
    target_log = Path(log_path or (DATA_DIR / "streamlit.log"))
    target_log.parent.mkdir(parents=True, exist_ok=True)
    python_exe = sys.executable
    clean_env = _clean_subprocess_env()

    helper_script = f"""
import os, signal, socket, subprocess, time

pid = {target_pid}
port = {target_port}
delay = {float(delay_seconds)}
python_exe = {python_exe!r}
app_path = {target_app!r}
cwd = {str(BASE_DIR)!r}
log_path = {str(target_log)!r}
child_env = os.environ.copy()

time.sleep(delay)

try:
    os.kill(pid, signal.SIGTERM)
except ProcessLookupError:
    pass

deadline = time.monotonic() + 1.2
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
        time.sleep(0.1)
    except ProcessLookupError:
        break
else:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

port_deadline = time.monotonic() + 3.0
while time.monotonic() < port_deadline:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            break
        except OSError:
            time.sleep(0.1)

with open(log_path, "ab") as lf:
    subprocess.Popen(
        [
            python_exe, "-m", "streamlit", "run", app_path,
            "--server.port", str(port),
            "--server.headless", "true",
        ],
        cwd=cwd,
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=lf,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
"""

    with open(target_log, "ab") as lf:
        subprocess.Popen(
            [python_exe, "-c", helper_script],
            cwd=str(BASE_DIR),
            env=clean_env,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return target_log


def find_google_drive_backup_dir() -> Path | None:
    """Return a Google Drive sync folder on macOS if Google Drive for Desktop is mounted."""
    cloud_root = Path.home() / "Library" / "CloudStorage"
    if not cloud_root.exists():
        return None
    for entry in sorted(cloud_root.iterdir()):
        if entry.is_dir() and entry.name.startswith("GoogleDrive"):
            my_drive = entry / "My Drive"
            base = my_drive if my_drive.exists() else entry
            return base / "Portfolio-Dashboard-Backup"
    return None


def _find_google_drive_backup_dir() -> Path | None:
    return find_google_drive_backup_dir()


def _sqlite_backup(src_path: Path, dst_path: Path) -> None:
    """Atomically back up SQLite database `src_path` into `dst_path`."""
    import sqlite3

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_path), timeout=15)
    dst_conn = sqlite3.connect(str(dst_path), timeout=15)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a file without loading large binaries into RAM."""
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _acquire_sync_lock(lock_path: Path | None = None):
    """Non-blocking cross-process advisory file lock preventing double-click / concurrent sync races."""
    import fcntl
    from contextlib import contextmanager

    @contextmanager
    def _ctx():
        lp = Path(lock_path or (DATA_DIR / ".sync.lock"))
        lp.parent.mkdir(parents=True, exist_ok=True)
        fh = lp.open("a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            yield False
            return
        try:
            yield True
        finally:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()

    return _ctx()


def _write_sync_meta(dest_dir: Path, source_db: Path, encrypted: bool) -> dict[str, object]:
    """Record monotonic revision, SHA-256, timestamp & host so the other Mac detects conflicts reliably."""
    import json
    import socket
    from datetime import datetime, timezone

    meta_path = dest_dir / ".sync_meta.json"
    prev_rev = 0
    if meta_path.exists():
        try:
            prev_rev = int(json.loads(meta_path.read_text(encoding="utf-8")).get("sync_revision") or 0)
        except Exception:
            prev_rev = 0

    meta: dict[str, object] = {
        "sync_revision": prev_rev + 1,
        "db_sha256": _file_sha256(source_db) if source_db.exists() else "",
        "updated_at_epoch": float(source_db.stat().st_mtime) if source_db.exists() else 0.0,
        "synced_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "encrypted": bool(encrypted),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    try:
        os.chmod(meta_path, 0o600)
    except OSError:
        pass
    return meta


def check_remote_backup_freshness(db_path: Path, backup_dir: Path | None = None) -> dict[str, object]:
    """Detect whether Google Drive backup is newer than local DB using revision/SHA-256 + mtime fallback."""
    import json

    drive_dir = backup_dir or _find_google_drive_backup_dir()
    if drive_dir is None or not drive_dir.exists():
        return {"remote_newer": False, "reason": "no_drive"}
    meta_path = drive_dir / ".sync_meta.json"
    local_mtime = float(Path(db_path).stat().st_mtime) if Path(db_path).exists() else 0.0
    local_sha = _file_sha256(Path(db_path)) if Path(db_path).exists() else ""
    remote_mtime = 0.0
    remote_sha = ""
    remote_rev = 0
    remote_host = ""
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            remote_mtime = float(meta.get("updated_at_epoch") or 0.0)
            remote_sha = str(meta.get("db_sha256") or "")
            remote_rev = int(meta.get("sync_revision") or 0)
            remote_host = str(meta.get("host") or "")
        except Exception:
            remote_mtime = 0.0
    if remote_mtime <= 0.0:
        for fn in ("portfolio.db.enc", "portfolio.db"):
            cand = drive_dir / fn
            if cand.exists():
                remote_mtime = max(remote_mtime, float(cand.stat().st_mtime))
    # Identical content hash means zero conflict regardless of filesystem mtime drift
    if remote_sha and local_sha and remote_sha == local_sha:
        is_newer = False
    else:
        is_newer = remote_mtime > (local_mtime + 5.0)
    return {
        "remote_newer": is_newer,
        "remote_revision": remote_rev,
        "remote_sha256": remote_sha,
        "local_sha256": local_sha,
        "local_mtime": local_mtime,
        "remote_mtime": remote_mtime,
        "remote_host": remote_host,
        "backup_dir": drive_dir,
    }


def sync_backup_to_cloud(
    db_path: Path,
    backup_dir: Path | None = None,
    passphrase: str | None = None,
    force: bool = False,
) -> dict[str, object]:
    """Create an atomic SQLite snapshot + portable zip and sync to Google Drive (or local backups/).

    When `BACKUP_PASSPHRASE` is set in env (or passed explicitly), writes `portfolio.db.enc`
    (and `portfolio-dashboard-backup-latest.zip.enc`) using PBKDF2-HMAC-SHA256 + Fernet.
    """
    import shutil
    import sqlite3
    from datetime import datetime
    from core.backup_crypto import encrypt_file, get_backup_passphrase

    drive_dir = backup_dir or _find_google_drive_backup_dir()
    if drive_dir is not None:
        dest_dir = drive_dir
        mode = "Google Drive"
    else:
        dest_dir = BASE_DIR / "backups"
        mode = "Local backups/"
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Guard against silently overwriting a newer snapshot from the other MacBook
    if not force and drive_dir is not None:
        fresh = check_remote_backup_freshness(db_path, backup_dir=drive_dir)
        if fresh.get("remote_newer"):
            host_note = f" from {fresh['remote_host']}" if fresh.get("remote_host") else ""
            return {
                "ok": False,
                "blocked_remote_newer": True,
                "mode": mode,
                "dest_dir": dest_dir,
                "message": (
                    f"Blocked overwrite: {mode} backup{host_note} is newer than your local DB. "
                    "Click 'Pull Latest' first (or pass force=True)."
                ),
            }

    effective_pass = get_backup_passphrase(passphrase)

    # 1. Atomic online SQLite backup (safe even with WAL active)
    tmp_db = dest_dir / ".portfolio.db.snapshot.tmp"
    _sqlite_backup(Path(db_path), tmp_db)

    if effective_pass:
        db_dest = dest_dir / "portfolio.db.enc"
        encrypt_file(tmp_db, db_dest, effective_pass)
        snap_sha = _file_sha256(tmp_db)
        tmp_db.unlink(missing_ok=True)
        # Do not leave stale unencrypted snapshot alongside encrypted backup
        (dest_dir / "portfolio.db").unlink(missing_ok=True)
        encrypted = True
    else:
        db_dest = dest_dir / "portfolio.db"
        snap_sha = _file_sha256(tmp_db)
        tmp_db.replace(db_dest)
        try:
            os.chmod(db_dest, 0o600)
        except OSError:
            pass
        encrypted = False

    # 2. Run package_backup.sh if available and overwrite a single latest zip (prune old timestamped zips)
    pkg_script = BASE_DIR / "scripts" / "package_backup.sh"
    zip_dest: Path | None = None
    if pkg_script.exists():
        try:
            subprocess.run(["bash", str(pkg_script)], cwd=str(BASE_DIR), check=False, capture_output=True, timeout=45)
        except subprocess.TimeoutExpired:
            pass
        zips = sorted(BASE_DIR.parent.glob("portfolio-dashboard-backup-*.zip*"))
        if zips:
            latest_zip = zips[-1]
            if latest_zip.name.endswith(".enc"):
                zip_dest = dest_dir / "portfolio-dashboard-backup-latest.zip.enc"
                shutil.copy2(latest_zip, zip_dest)
                (dest_dir / "portfolio-dashboard-backup-latest.zip").unlink(missing_ok=True)
            elif effective_pass:
                zip_dest = dest_dir / "portfolio-dashboard-backup-latest.zip.enc"
                encrypt_file(latest_zip, zip_dest, effective_pass)
                (dest_dir / "portfolio-dashboard-backup-latest.zip").unlink(missing_ok=True)
            else:
                zip_dest = dest_dir / "portfolio-dashboard-backup-latest.zip"
                shutil.copy2(latest_zip, zip_dest)
            for old_zip in zips:
                old_zip.unlink(missing_ok=True)
            for old_drive_zip in dest_dir.glob("portfolio-dashboard-backup-*.zip*"):
                if old_drive_zip.name != zip_dest.name:
                    old_drive_zip.unlink(missing_ok=True)

    _write_sync_meta(dest_dir, Path(db_path), encrypted=encrypted)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    enc_tag = " (encrypted)" if encrypted else ""
    return {
        "ok": True,
        "encrypted": encrypted,
        "mode": mode,
        "dest_dir": dest_dir,
        "db_backup_path": db_dest,
        "zip_backup_path": zip_dest,
        "db_sha256": snap_sha,
        "message": f"Synced to {mode}{enc_tag} at {ts}",
    }


def sync_code_to_github(repo_dir: Path | None = None, commit_dirty: bool = False) -> dict[str, object]:
    """Push already-committed code changes to GitHub (`origin`), never auto-committing dirty files unless requested."""
    from datetime import datetime

    root = Path(repo_dir or BASE_DIR)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}

    if not (root / ".git").exists():
        return {"ok": False, "message": "Git repository not initialized in project root."}

    status_res = subprocess.run(
        ["git", "status", "--porcelain", "-uno"], cwd=str(root), env=env, capture_output=True, text=True
    )
    is_dirty = bool(status_res.stdout.strip())
    committed = False
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    if is_dirty and commit_dirty:
        add_res = subprocess.run(["git", "add", "-u"], cwd=str(root), env=env, capture_output=True, text=True)
        if add_res.returncode != 0:
            return {"ok": False, "message": f"git add failed: {add_res.stderr.strip()}"}
        cmt_res = subprocess.run(
            ["git", "commit", "-m", f"Sync portfolio dashboard ({ts})"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
        )
        if cmt_res.returncode != 0:
            return {"ok": False, "message": f"git commit failed: {cmt_res.stderr.strip() or cmt_res.stdout.strip()}"}
        committed = True
        is_dirty = False

    # Check if local HEAD is ahead of origin/main before pushing
    ahead_res = subprocess.run(
        ["git", "rev-list", "--count", "origin/main..HEAD"],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
    )
    try:
        ahead_cnt = int((ahead_res.stdout or "0").strip()) if ahead_res.returncode == 0 else 1
    except ValueError:
        ahead_cnt = 1

    if ahead_cnt <= 0:
        note = "Uncommitted code kept local" if is_dirty else "Code already up-to-date"
        return {"ok": True, "committed": False, "dirty_skipped": is_dirty, "message": note}

    try:
        push_res = subprocess.run(
            ["git", "push", "-u", "origin", "HEAD:main"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "committed": committed, "message": "git push timed out after 45s."}
    if push_res.returncode != 0:
        err = (push_res.stderr or push_res.stdout or "").strip()
        return {"ok": False, "committed": committed, "message": f"git push failed: {err}"}

    dirty_note = " (uncommitted edits kept local)" if is_dirty else ""
    note = f"Committed & pushed" if committed else f"Pushed {ahead_cnt} committed change(s){dirty_note}"
    return {"ok": True, "committed": committed, "dirty_skipped": is_dirty, "message": f"{note} to GitHub at {ts}"}


DEFAULT_DATA_REPO_URL = "https://github.com/abhitripathi-git/portfolio-data.git"


def _resolve_data_repo_url(repo_dir: Path | None = None) -> str:
    """Resolve private GitHub data repo URL from env or sibling of origin remote."""
    env_url = (os.environ.get("PORTFOLIO_DATA_REPO_URL") or "").strip()
    if env_url:
        return env_url
    root = Path(repo_dir or BASE_DIR)
    try:
        res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(root),
            env={**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        origin = (res.stdout or "").strip()
        if origin and "/" in origin:
            base = origin.rsplit("/", 1)[0]
            return f"{base}/portfolio-data.git"
    except Exception:
        pass
    return DEFAULT_DATA_REPO_URL


def _check_data_repo_remote_newer(work_dir: Path, target_url: str, state_file: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Return (is_remote_newer, remote_sha) without modifying local or remote."""
    import json

    try:
        ls_res = subprocess.run(
            ["git", "ls-remote", "origin", "refs/heads/main"],
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        remote_sha = (ls_res.stdout.split()[0] if ls_res.returncode == 0 and ls_res.stdout.strip() else "")
        if remote_sha and state_file.exists():
            last_sha = str(json.loads(state_file.read_text(encoding="utf-8")).get("last_pushed_sha") or "")
            if last_sha and remote_sha != last_sha:
                return True, remote_sha
        return False, remote_sha
    except Exception:
        return False, ""


def sync_data_to_github_private_repo(
    db_path: Path,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
    force: bool = False,
) -> dict[str, object]:
    """Push an atomic portfolio.db snapshot to a private GitHub repo using a single orphan commit (no history bloat)."""
    import json
    from datetime import datetime

    target_url = (_resolve_data_repo_url() if repo_url is None else repo_url).strip()
    if not target_url:
        return {"ok": False, "skipped": True, "message": "No private data repo URL configured."}

    work_dir = Path(stage_dir or (BASE_DIR / "data" / ".data_repo_sync"))
    work_dir.mkdir(parents=True, exist_ok=True)
    state_file = work_dir.parent / ".data_repo_state.json"
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Initialize clean local git repo
    if not (work_dir / ".git").exists():
        init_res = subprocess.run(["git", "init"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        if init_res.returncode != 0:
            return {"ok": False, "message": f"git init failed: {init_res.stderr.strip()}"}

    subprocess.run(["git", "remote", "remove", "origin"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    subprocess.run(["git", "remote", "add", "origin", target_url], cwd=str(work_dir), env=env, capture_output=True, text=True)

    # Guard against blindly overwriting a newer commit pushed by the other MacBook
    if not force:
        rem_newer, _ = _check_data_repo_remote_newer(work_dir, target_url, state_file, env)
        if rem_newer:
            return {
                "ok": False,
                "blocked_remote_newer": True,
                "message": "Private GitHub data repo was updated by another machine — Sync/Pull first.",
            }

    subprocess.run(["git", "branch", "-D", "__latest_db__"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    co_res = subprocess.run(["git", "checkout", "--orphan", "__latest_db__"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    if co_res.returncode != 0:
        return {"ok": False, "message": f"git checkout --orphan failed: {co_res.stderr.strip()}"}

    # Atomic SQLite backup copy (+ optional Fernet encryption) & concise README
    from core.backup_crypto import encrypt_file, get_backup_passphrase

    tmp_plain = work_dir / ".portfolio.db.snapshot.tmp"
    _sqlite_backup(Path(db_path), tmp_plain)

    effective_pass = get_backup_passphrase()
    plain_dest = work_dir / "portfolio.db"
    enc_dest = work_dir / "portfolio.db.enc"
    if effective_pass:
        encrypt_file(tmp_plain, enc_dest, effective_pass)
        tmp_plain.unlink(missing_ok=True)
        plain_dest.unlink(missing_ok=True)
        subprocess.run(["git", "rm", "-f", "--ignore-unmatch", "portfolio.db"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        db_file_name = "portfolio.db.enc"
        enc_note = " (encrypted with BACKUP_PASSPHRASE)"
    else:
        tmp_plain.replace(plain_dest)
        try:
            os.chmod(plain_dest, 0o600)
        except OSError:
            pass
        enc_dest.unlink(missing_ok=True)
        subprocess.run(["git", "rm", "-f", "--ignore-unmatch", "portfolio.db.enc"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        db_file_name = "portfolio.db"
        enc_note = ""

    (work_dir / "README.md").write_text(
        f"# Portfolio Dashboard Private DB Backup\n\nLatest atomic `{db_file_name}` snapshot synced at `{ts}`{enc_note}.\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "add", db_file_name, "README.md"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    cmt_res = subprocess.run(
        ["git", "commit", "-m", f"Latest DB snapshot ({ts})"],
        cwd=str(work_dir),
        env=env,
        capture_output=True,
        text=True,
    )
    if cmt_res.returncode != 0:
        return {"ok": False, "message": f"data repo commit failed: {(cmt_res.stderr or cmt_res.stdout).strip()}"}

    # Replace main branch cleanly with the single latest commit (zero old copy bloat)
    subprocess.run(["git", "branch", "-M", "main"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    try:
        push_res = subprocess.run(
            ["git", "push", "-f", "-u", "origin", "main"],
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "Private data repo push timed out after 45s."}

    if push_res.returncode != 0:
        err = (push_res.stderr or push_res.stdout or "").strip()
        if "not found" in err.lower() or "does not appear to be a git repository" in err.lower():
            return {
                "ok": False,
                "skipped": True,
                "message": "Create private GitHub repo 'portfolio-data' once to enable DB backup.",
            }
        return {"ok": False, "message": f"Private data repo push failed: {err}"}

    head_sha = (
        subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(work_dir), env=env, capture_output=True, text=True).stdout or ""
    ).strip()
    if head_sha:
        try:
            state_file.write_text(json.dumps({"last_pushed_sha": head_sha, "synced_at": ts}, indent=2), encoding="utf-8")
            os.chmod(state_file, 0o600)
        except Exception:
            pass
    return {"ok": True, "repo_url": target_url, "head_sha": head_sha, "message": f"Pushed latest DB to private GitHub repo at {ts}"}


def sync_online(db_path: Path, backup_dir: Path | None = None, force: bool = False) -> dict[str, object]:
    """Online sync guarded by an advisory file lock and preflight checks on both remotes."""
    from datetime import datetime

    with _acquire_sync_lock() as acquired:
        if not acquired:
            return {"ok": False, "busy": True, "message": "Another sync/pull is already running — wait a moment and retry."}
        # Preflight both Drive and Data Repo before writing to either to avoid drift
        if not force:
            drive_dir = backup_dir or find_google_drive_backup_dir()
            if drive_dir is not None and drive_dir.exists():
                fresh = check_remote_backup_freshness(db_path, backup_dir=drive_dir)
                if fresh.get("remote_newer"):
                    host_note = f" from {fresh['remote_host']}" if fresh.get("remote_host") else ""
                    return {
                        "ok": False,
                        "blocked_remote_newer": True,
                        "message": f"Blocked overwrite: Google Drive backup{host_note} is newer — run Sync/Pull first.",
                    }
            target_url = _resolve_data_repo_url().strip()
            work_dir = BASE_DIR / "data" / ".data_repo_sync"
            state_file = work_dir.parent / ".data_repo_state.json"
            if target_url and (work_dir / ".git").exists():
                env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}
                rem_newer, _ = _check_data_repo_remote_newer(work_dir, target_url, state_file, env)
                if rem_newer:
                    return {
                        "ok": False,
                        "blocked_remote_newer": True,
                        "message": "Blocked overwrite: Private GitHub data repo was updated by another machine — run Sync/Pull first.",
                    }
        drive_res = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=force)
        if drive_res.get("blocked_remote_newer"):
            return {
                "ok": False,
                "blocked_remote_newer": True,
                "drive": drive_res,
                "message": str(drive_res.get("message", "Remote Drive backup is newer — Pull Latest first.")),
            }
        git_res = sync_code_to_github()
        data_git_res = sync_data_to_github_private_repo(db_path, force=force)
    ts = datetime.now().strftime("%H:%M")

    data_note = ""
    if data_git_res.get("ok"):
        data_note = " + Data Repo"
    elif data_git_res.get("skipped"):
        data_note = f" (Data Repo: {data_git_res.get('message')})"
    else:
        data_note = f" (Data Repo failed: {data_git_res.get('message')})"

    all_ok = (
        bool(drive_res.get("ok"))
        and bool(git_res.get("ok"))
        and (bool(data_git_res.get("ok")) or bool(data_git_res.get("skipped")))
    )
    if all_ok:
        return {
            "ok": True,
            "drive": drive_res,
            "github": git_res,
            "data_repo": data_git_res,
            "message": f"Synced {drive_res['mode']} + GitHub{data_note} at {ts}",
        }
    return {
        "ok": False,
        "drive": drive_res,
        "github": git_res,
        "data_repo": data_git_res,
        "message": f"{drive_res['mode']}: {drive_res.get('message', 'ok')} · GitHub: {git_res.get('message', 'push skipped')}{data_note}",
    }


def pull_code_from_github(repo_dir: Path | None = None) -> dict[str, object]:
    """Fast-forward pull latest code from GitHub (`origin/main`), never overwriting uncommitted edits."""
    root = Path(repo_dir or BASE_DIR)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}

    if not (root / ".git").exists():
        return {"ok": False, "updated": False, "message": "Git repository not initialized."}

    before_sha = (
        subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), env=env, capture_output=True, text=True).stdout or ""
    ).strip()

    try:
        pull_res = subprocess.run(
            ["git", "pull", "--ff-only", "origin", "main"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "updated": False, "message": "git pull timed out after 45s."}

    if pull_res.returncode != 0:
        err = (pull_res.stderr or pull_res.stdout or "").strip()
        return {"ok": False, "updated": False, "message": f"git pull failed: {err}"}

    after_sha = (
        subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), env=env, capture_output=True, text=True).stdout or ""
    ).strip()
    updated = bool(before_sha and after_sha and before_sha != after_sha)
    note = "Updated code to latest" if updated else "Code already up-to-date"
    return {"ok": True, "updated": updated, "message": note}


_SYNC_TRACKED_TABLES: tuple[str, ...] = (
    "accounts",
    "transactions",
    "holding_baselines",
    "holdings",
    "mf_holdings",
    "symbol_aliases",
    "other_assets",
    "tax_profiles",
    "cap_allocations",
    "mf_theses",
    "import_logs",
)


def compute_db_content_hash(db_path: Path) -> str:
    """Compute a deterministic logical content hash across all user tables (independent of SQLite page layout/mtime)."""
    import hashlib
    import json
    import sqlite3

    p = Path(db_path)
    if not p.exists() or p.stat().st_size == 0:
        return ""
    h = hashlib.sha256()
    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    try:
        existing = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for tbl in _SYNC_TRACKED_TABLES:
            if tbl not in existing:
                continue
            cols = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            if not cols:
                continue
            h.update(f"TABLE:{tbl}:{','.join(cols)}\n".encode("utf-8"))
            rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
            encoded = sorted(json.dumps(list(r), default=str, ensure_ascii=True, separators=(",", ":")) for r in rows)
            for line in encoded:
                h.update(line.encode("utf-8"))
                h.update(b"\n")
    finally:
        conn.close()
    return h.hexdigest()


def _detect_local_ahead_of_remote(local_db: Path, remote_db: Path, source_label: str) -> str | None:
    """Return a block reason if local_db contains rows/updates absent from remote_db."""
    import json
    import sqlite3

    def _safe_set(conn: sqlite3.Connection, sql: str) -> set[str]:
        try:
            return {str(r[0]) for r in conn.execute(sql).fetchall() if r and r[0] is not None}
        except sqlite3.Error:
            return set()

    def _safe_rows_sig(conn: sqlite3.Connection, tbl: str) -> set[str]:
        try:
            rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
            return {json.dumps(list(r), default=str, ensure_ascii=True, separators=(",", ":")) for r in rows}
        except sqlite3.Error:
            return set()

    def _safe_scalar(conn: sqlite3.Connection, sql: str):
        try:
            row = conn.execute(sql).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    loc_conn = sqlite3.connect(f"{Path(local_db).resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    rem_conn = sqlite3.connect(f"{Path(remote_db).resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    try:
        reasons: list[str] = []

        local_tx_hashes = _safe_set(loc_conn, "SELECT dedup_hash FROM transactions WHERE dedup_hash IS NOT NULL AND dedup_hash != ''")
        remote_tx_hashes = _safe_set(rem_conn, "SELECT dedup_hash FROM transactions WHERE dedup_hash IS NOT NULL AND dedup_hash != ''")
        extra_tx = len(local_tx_hashes - remote_tx_hashes)
        if extra_tx > 0:
            reasons.append(f"{extra_tx} transaction(s)")

        local_aliases = _safe_set(loc_conn, "SELECT raw_symbol FROM symbol_aliases WHERE raw_symbol IS NOT NULL AND raw_symbol != ''")
        remote_aliases = _safe_set(rem_conn, "SELECT raw_symbol FROM symbol_aliases WHERE raw_symbol IS NOT NULL AND raw_symbol != ''")
        extra_aliases = len(local_aliases - remote_aliases)
        if extra_aliases > 0:
            reasons.append(f"{extra_aliases} symbol mapping(s)")

        # Check mutable user-edited tables by logical key + updated_at (so an updated row doesn't trigger a false conflict)
        mutable_specs = (
            ("accounts", ("owner", "broker", "account_name"), "account edits"),
            ("holdings", ("account_id", "symbol", "asset_type"), "equity holdings edits"),
            ("holding_baselines", ("account_id", "symbol", "asset_type"), "baseline edits"),
            ("mf_holdings", ("account_id", "folio_number", "scheme_name"), "MF holdings edits"),
            ("other_assets", ("owner", "name"), "alt asset edits"),
            ("tax_profiles", ("owner", "fy"), "tax profile edits"),
            ("cap_allocations", ("asset_key",), "cap allocation edits"),
            ("mf_theses", ("scheme_key",), "MF thesis edits"),
        )
        for tbl, key_cols, label in mutable_specs:
            try:
                loc_cols = [str(r[1]) for r in loc_conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
                rem_cols = [str(r[1]) for r in rem_conn.execute(f"PRAGMA table_info({tbl})").fetchall()]
            except sqlite3.Error:
                continue
            if not loc_cols or not rem_cols:
                continue
            if not all(k in loc_cols and k in rem_cols for k in key_cols):
                extra_rows = len(_safe_rows_sig(loc_conn, tbl) - _safe_rows_sig(rem_conn, tbl))
                if extra_rows > 0:
                    reasons.append(f"{extra_rows} {label}")
                continue
            has_ts = "updated_at" in loc_cols and "updated_at" in rem_cols
            common_cols = [c for c in loc_cols if c in rem_cols and c != "id"]
            k_idxs = [common_cols.index(k) for k in key_cols]
            ts_idx = common_cols.index("updated_at") if has_ts else -1
            sel = ", ".join(common_cols)
            loc_map: dict[tuple[str, ...], tuple[str, str]] = {}
            rem_map: dict[tuple[str, ...], tuple[str, str]] = {}
            try:
                for r in loc_conn.execute(f"SELECT {sel} FROM {tbl}").fetchall():
                    k = tuple(str(r[i] or "").strip().lower() for i in k_idxs)
                    ts = str(r[ts_idx] or "") if ts_idx >= 0 else ""
                    loc_map[k] = (ts, json.dumps(list(r), default=str, ensure_ascii=True, separators=(",", ":")))
                for r in rem_conn.execute(f"SELECT {sel} FROM {tbl}").fetchall():
                    k = tuple(str(r[i] or "").strip().lower() for i in k_idxs)
                    ts = str(r[ts_idx] or "") if ts_idx >= 0 else ""
                    rem_map[k] = (ts, json.dumps(list(r), default=str, ensure_ascii=True, separators=(",", ":")))
            except sqlite3.Error:
                continue
            ahead_cnt = 0
            for k, (loc_ts, loc_sig) in loc_map.items():
                if k not in rem_map:
                    ahead_cnt += 1
                else:
                    rem_ts, rem_sig = rem_map[k]
                    if loc_sig != rem_sig and (not has_ts or loc_ts >= rem_ts):
                        ahead_cnt += 1
            if ahead_cnt > 0:
                reasons.append(f"{ahead_cnt} {label}")

        if not reasons:
            local_log_max = _safe_scalar(loc_conn, "SELECT MAX(imported_at) FROM import_logs")
            remote_log_max = _safe_scalar(rem_conn, "SELECT MAX(imported_at) FROM import_logs")
            if local_log_max and (not remote_log_max or str(local_log_max) > str(remote_log_max)):
                reasons.append(f"newer import_logs ({local_log_max} > {remote_log_max or 'none'})")

        if reasons:
            return (
                f"Pull blocked to protect local edits: local DB has {', '.join(reasons)} "
                f"not in {source_label}. Push to cloud first, or pass force=True to overwrite."
            )
        return None
    finally:
        loc_conn.close()
        rem_conn.close()


def _summarize_db_diff(db_a: Path, db_b: Path) -> str:
    """Return short human-readable summary of rows in `db_a` that differ from `db_b`."""
    import json
    import sqlite3

    p_a, p_b = Path(db_a), Path(db_b)
    if not p_a.exists() or not p_b.exists():
        return "missing DB"
    conn_a = sqlite3.connect(f"{p_a.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    conn_b = sqlite3.connect(f"{p_b.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
    parts: list[str] = []
    try:
        for tbl, short in (
            ("transactions", "tx"),
            ("tax_profiles", "tax"),
            ("other_assets", "alt"),
            ("mf_theses", "theses"),
            ("cap_allocations", "caps"),
            ("symbol_aliases", "aliases"),
        ):
            try:
                sa = {json.dumps(list(r), default=str, separators=(",", ":")) for r in conn_a.execute(f"SELECT * FROM {tbl}").fetchall()}
                sb = {json.dumps(list(r), default=str, separators=(",", ":")) for r in conn_b.execute(f"SELECT * FROM {tbl}").fetchall()}
                diff = len(sa - sb)
                if diff:
                    parts.append(f"+{diff} {short}")
            except sqlite3.Error:
                continue
    finally:
        conn_a.close()
        conn_b.close()
    return ", ".join(parts) if parts else "no row diff"


def _fetch_remote_db_candidates(
    db_path: Path,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
    backup_dir: Path | None = None,
) -> tuple[Path | None, str, list[Path], dict[str, str]]:
    """Fetch remote DB from both Private GitHub Data Repo and Google Drive, returning the freshest valid one."""
    import json
    from datetime import datetime, timezone

    target_url = (_resolve_data_repo_url() if repo_url is None else repo_url).strip()
    work_dir = Path(stage_dir or (BASE_DIR / "data" / ".data_repo_sync"))
    work_dir.mkdir(parents=True, exist_ok=True)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}

    tmp_files: list[Path] = []
    candidates: list[tuple[float, Path, str]] = []
    meta_out: dict[str, str] = {"remote_sha": "", "drive_sha": "", "error": ""}

    def _decrypt_to_tmp(enc_path: Path, tag: str) -> tuple[Path | None, str | None]:
        from core.backup_crypto import decrypt_file, get_backup_passphrase

        passphrase = get_backup_passphrase()
        if not passphrase:
            return None, f"Found encrypted {tag} backup (portfolio.db.enc), but BACKUP_PASSPHRASE is not set in .env."
        tmp = Path(db_path).parent / f".portfolio.{tag}.decrypted.tmp"
        try:
            decrypt_file(enc_path, tmp, passphrase)
        except ValueError as exc:
            tmp.unlink(missing_ok=True)
            return None, str(exc)
        tmp_files.append(tmp)
        return tmp, None

    # 1. Private GitHub Data Repo candidate
    if target_url:
        if not (work_dir / ".git").exists():
            subprocess.run(["git", "init"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        subprocess.run(["git", "remote", "remove", "origin"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        subprocess.run(["git", "remote", "add", "origin", target_url], cwd=str(work_dir), env=env, capture_output=True, text=True)
        try:
            fetch_res = subprocess.run(
                ["git", "fetch", "--depth=1", "origin", "main"],
                cwd=str(work_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=25,
            )
            if fetch_res.returncode == 0:
                subprocess.run(["git", "checkout", "-B", "main", "FETCH_HEAD"], cwd=str(work_dir), env=env, capture_output=True, text=True)
                sha = (
                    subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(work_dir), env=env, capture_output=True, text=True).stdout or ""
                ).strip()
                meta_out["remote_sha"] = sha
                ts_res = subprocess.run(
                    ["git", "log", "-1", "--format=%ct"],
                    cwd=str(work_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                try:
                    git_epoch = float((ts_res.stdout or "0").strip())
                except ValueError:
                    git_epoch = 0.0
                enc_cand = work_dir / "portfolio.db.enc"
                cand = work_dir / "portfolio.db"
                if enc_cand.exists() and enc_cand.stat().st_size > 0:
                    dec, err = _decrypt_to_tmp(enc_cand, "github")
                    if err:
                        meta_out["error"] = err
                    elif dec is not None:
                        candidates.append((git_epoch or enc_cand.stat().st_mtime, dec, "Private GitHub Data Repo (encrypted)"))
                elif cand.exists() and cand.stat().st_size > 0:
                    candidates.append((git_epoch or cand.stat().st_mtime, cand, "Private GitHub Data Repo"))
        except subprocess.TimeoutExpired:
            meta_out["error"] = "GitHub data repo fetch timed out."

    # 2. Google Drive candidate
    drive_dir = backup_dir or find_google_drive_backup_dir()
    if drive_dir and drive_dir.exists():
        drive_epoch = 0.0
        meta_path = drive_dir / ".sync_meta.json"
        if meta_path.exists():
            try:
                m = json.loads(meta_path.read_text(encoding="utf-8"))
                meta_out["drive_sha"] = str(m.get("db_sha256") or "")
                iso = str(m.get("synced_at_utc") or "")
                if iso:
                    drive_epoch = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
                else:
                    drive_epoch = float(m.get("updated_at_epoch") or 0.0)
            except Exception:
                drive_epoch = 0.0
        enc_cand = drive_dir / "portfolio.db.enc"
        plain_cand = drive_dir / "portfolio.db"
        if enc_cand.exists() and enc_cand.stat().st_size > 0:
            dec, err = _decrypt_to_tmp(enc_cand, "drive")
            if err:
                meta_out["error"] = f"Google Drive decrypt failed: {err}"
            elif dec is not None:
                candidates.append((drive_epoch or enc_cand.stat().st_mtime, dec, "Google Drive (encrypted)"))
        elif plain_cand.exists() and plain_cand.stat().st_size > 0:
            candidates.append((drive_epoch or plain_cand.stat().st_mtime, plain_cand, "Google Drive"))

    if not candidates:
        return None, "", tmp_files, meta_out

    # Prefer whichever source has the newer commit/sync timestamp (tie-break: GitHub Data Repo)
    candidates.sort(key=lambda item: (item[0], 1 if "GitHub" in item[2] else 0), reverse=True)
    _, best_db, best_label = candidates[0]
    return best_db, best_label, tmp_files, meta_out


def pull_data_from_cloud(
    db_path: Path,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
    backup_dir: Path | None = None,
    force: bool = False,
) -> dict[str, object]:
    """Restore freshest portfolio.db comparing Private GitHub Data Repo and Google Drive."""
    from datetime import datetime

    source_db, source_label, tmp_files, meta_out = _fetch_remote_db_candidates(
        db_path=db_path, repo_url=repo_url, stage_dir=stage_dir, backup_dir=backup_dir
    )
    try:
        if source_db is None:
            err = meta_out.get("error") or "No remote DB found in Private Data Repo or Google Drive."
            return {"ok": False, "message": err}

        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        if not force and db_path.exists() and db_path.stat().st_size > 0:
            block_reason = _detect_local_ahead_of_remote(db_path, source_db, source_label)
            if block_reason:
                return {
                    "ok": False,
                    "blocked": True,
                    "source": source_label,
                    "message": block_reason,
                }

        # Safety local backup before overwriting active DB
        if db_path.exists():
            pre_bak = db_path.with_suffix(".db.pre_pull_bak")
            _sqlite_backup(db_path, pre_bak)
            try:
                os.chmod(pre_bak, 0o600)
            except OSError:
                pass

        _sqlite_backup(source_db, db_path)
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass

        ts = datetime.now().strftime("%H:%M")
        return {"ok": True, "source": source_label, "meta": meta_out, "message": f"Restored DB from {source_label} at {ts}"}
    finally:
        for tf in tmp_files:
            tf.unlink(missing_ok=True)


def _sync_receipt_path(db_path: Path) -> Path:
    return Path(db_path).parent / ".sync_state.json"


def _load_sync_receipt(db_path: Path) -> dict[str, object]:
    import json

    p = _sync_receipt_path(db_path)
    if p.exists():
        try:
            return dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return {}
    return {}


def _save_sync_receipt(db_path: Path, db_hash: str, remote_sha: str = "", drive_sha: str = "") -> None:
    import json
    from datetime import datetime, timezone

    p = _sync_receipt_path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_synced_db_hash": db_hash,
        "last_remote_sha": remote_sha,
        "last_drive_sha": drive_sha,
        "last_synced_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(p, 0o600)
    except OSError:
        pass


def smart_sync(
    db_path: Path,
    backup_dir: Path | None = None,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
    force_direction: str | None = None,  # None | "push" | "pull"
    sync_code: bool = True,
) -> dict[str, object]:
    """3-way Smart Sync: auto-pushes local changes, auto-pulls cloud changes, or hard-stops on conflict.

    - Never auto-commits dirty/uncommitted code edits.
    - When `sync_code=True`, runs `git pull --ff-only` if clean and pushes already-committed `main` commits.
    """
    from datetime import datetime

    db_path = Path(db_path)
    ts = datetime.now().strftime("%H:%M")

    with _acquire_sync_lock() as acquired:
        if not acquired:
            return {"ok": False, "status": "busy", "busy": True, "code_updated": False, "message": "Sync already running — try again shortly."}

        code_res: dict[str, object] = {"ok": True, "updated": False, "message": ""}
        if sync_code:
            code_res = pull_code_from_github()
            if code_res.get("ok"):
                push_code_res = sync_code_to_github(commit_dirty=False)
                if not push_code_res.get("ok"):
                    code_res = {**code_res, "push_warning": str(push_code_res.get("message", ""))}
                elif push_code_res.get("dirty_skipped"):
                    code_res = {**code_res, "message": f"{code_res.get('message', '')} (dirty edits kept local)".strip()}

        local_hash = compute_db_content_hash(db_path)
        receipt = _load_sync_receipt(db_path)
        base_hash = str(receipt.get("last_synced_db_hash") or "")

        remote_db, remote_label, tmp_files, meta_out = _fetch_remote_db_candidates(
            db_path=db_path, repo_url=repo_url, stage_dir=stage_dir, backup_dir=backup_dir
        )
        try:
            remote_hash = compute_db_content_hash(remote_db) if remote_db is not None else ""

            def _do_push(force_flag: bool) -> dict[str, object]:
                d_res = sync_backup_to_cloud(db_path, backup_dir=backup_dir, force=force_flag)
                g_res = sync_data_to_github_private_repo(db_path, repo_url=repo_url, stage_dir=stage_dir, force=force_flag)
                ok_push = bool(d_res.get("ok")) and (bool(g_res.get("ok")) or bool(g_res.get("skipped")))
                if ok_push:
                    _save_sync_receipt(
                        db_path,
                        local_hash,
                        remote_sha=str(g_res.get("head_sha") or meta_out.get("remote_sha") or ""),
                        drive_sha=str(d_res.get("db_sha256") or ""),
                    )
                msg = f"Pushed local DB to cloud at {ts}" if ok_push else f"Push partial: {d_res.get('message', '')} · {g_res.get('message', '')}"
                return {
                    "ok": ok_push,
                    "status": "pushed" if ok_push else "error",
                    "code_updated": bool(code_res.get("updated")),
                    "code": code_res,
                    "drive": d_res,
                    "data_repo": g_res,
                    "message": msg,
                }

            def _do_pull() -> dict[str, object]:
                if remote_db is None:
                    return {
                        "ok": False,
                        "status": "error",
                        "code_updated": bool(code_res.get("updated")),
                        "message": meta_out.get("error") or "No remote DB found to pull.",
                    }
                if db_path.exists() and db_path.stat().st_size > 0:
                    pre_bak = db_path.with_suffix(".db.pre_pull_bak")
                    _sqlite_backup(db_path, pre_bak)
                    try:
                        os.chmod(pre_bak, 0o600)
                    except OSError:
                        pass
                db_path.parent.mkdir(parents=True, exist_ok=True)
                _sqlite_backup(remote_db, db_path)
                try:
                    os.chmod(db_path, 0o600)
                except OSError:
                    pass
                _save_sync_receipt(db_path, remote_hash, remote_sha=meta_out.get("remote_sha", ""), drive_sha=meta_out.get("drive_sha", ""))
                return {
                    "ok": True,
                    "status": "pulled",
                    "source": remote_label,
                    "code_updated": bool(code_res.get("updated")),
                    "code": code_res,
                    "message": f"Pulled newer DB from {remote_label} at {ts}",
                }

            # Explicit user override on conflict
            if force_direction == "push":
                return _do_push(force_flag=True)
            if force_direction == "pull":
                return _do_pull()

            # No remote DB reachable yet
            if remote_db is None:
                if meta_out.get("error"):
                    return {
                        "ok": False,
                        "status": "offline",
                        "code_updated": bool(code_res.get("updated")),
                        "code": code_res,
                        "message": f"Offline / remote unavailable ({meta_out['error']})",
                    }
                if local_hash:
                    return _do_push(force_flag=False)
                return {"ok": True, "status": "up_to_date", "code_updated": bool(code_res.get("updated")), "message": f"No DB yet ({ts})"}

            # Identical logical DB contents -> instant receipt update
            if local_hash and local_hash == remote_hash:
                _save_sync_receipt(db_path, local_hash, remote_sha=meta_out.get("remote_sha", ""), drive_sha=meta_out.get("drive_sha", ""))
                return {
                    "ok": True,
                    "status": "up_to_date",
                    "code_updated": bool(code_res.get("updated")),
                    "code": code_res,
                    "message": f"Up to date ({ts})" + (f" · {code_res.get('message')}" if code_res.get("message") else ""),
                }

            # Local DB empty/absent -> pull remote cleanly
            if not local_hash:
                return _do_pull()

            # 3-way decision using last synced content hash
            if base_hash:
                local_changed = local_hash != base_hash
                remote_changed = remote_hash != base_hash
            else:
                # First-ever 3-way sync: be conservative — never silently overwrite
                loc_ahead = _detect_local_ahead_of_remote(db_path, remote_db, remote_label)
                rem_ahead = _detect_local_ahead_of_remote(remote_db, db_path, "local DB")
                local_changed = loc_ahead is not None
                remote_changed = rem_ahead is not None

            if local_changed and not remote_changed:
                return _do_push(force_flag=True)
            if remote_changed and not local_changed:
                return _do_pull()
            if local_changed and remote_changed:
                loc_diff = _summarize_db_diff(db_path, remote_db)
                rem_diff = _summarize_db_diff(remote_db, db_path)
                return {
                    "ok": False,
                    "status": "conflict",
                    "source": remote_label,
                    "local_summary": loc_diff,
                    "remote_summary": rem_diff,
                    "code_updated": bool(code_res.get("updated")),
                    "code": code_res,
                    "message": f"Conflict: Local ({loc_diff}) vs Cloud ({rem_diff}) — pick Keep Local or Use Cloud.",
                }

            return {"ok": True, "status": "up_to_date", "code_updated": bool(code_res.get("updated")), "message": f"Up to date ({ts})"}
        finally:
            for tf in tmp_files:
                tf.unlink(missing_ok=True)


import threading as _threading

_STARTUP_SYNC_LOCK = _threading.Lock()
_STARTUP_SYNC_STARTED: set[str] = set()
_LAST_SMART_SYNC_RESULT: dict[str, dict[str, object]] = {}


def get_last_smart_sync_result(db_path: Path) -> dict[str, object] | None:
    """Return latest background or manual smart_sync result for `db_path`."""
    with _STARTUP_SYNC_LOCK:
        res = _LAST_SMART_SYNC_RESULT.get(str(Path(db_path).resolve()))
        return dict(res) if res is not None else None


def record_smart_sync_result(db_path: Path, result: dict[str, object]) -> None:
    with _STARTUP_SYNC_LOCK:
        _LAST_SMART_SYNC_RESULT[str(Path(db_path).resolve())] = dict(result)


def trigger_startup_smart_sync(db_path: Path) -> bool:
    """Kick off non-blocking background Smart Sync once per server process (skipped under pytest)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    key = str(Path(db_path).resolve())
    with _STARTUP_SYNC_LOCK:
        if key in _STARTUP_SYNC_STARTED:
            return False
        _STARTUP_SYNC_STARTED.add(key)
        _LAST_SMART_SYNC_RESULT[key] = {"ok": True, "status": "syncing", "message": "Auto-syncing in background…"}

    def _run() -> None:
        try:
            res = smart_sync(db_path, sync_code=True)
        except Exception as exc:
            res = {"ok": False, "status": "error", "message": f"Auto-sync error: {exc}"}
        record_smart_sync_result(db_path, res)

    t = _threading.Thread(target=_run, name="startup-smart-sync", daemon=True)
    t.start()
    return True


def pull_online(db_path: Path, backup_dir: Path | None = None, force: bool = False) -> dict[str, object]:
    """Single-click pull guarded by an advisory file lock against concurrent runs."""
    from datetime import datetime

    with _acquire_sync_lock() as acquired:
        if not acquired:
            return {"ok": False, "busy": True, "code_updated": False, "message": "Another sync/pull is already running — wait a moment and retry."}
        code_res = pull_code_from_github()
        data_res = pull_data_from_cloud(db_path, backup_dir=backup_dir, force=force)
    ts = datetime.now().strftime("%H:%M")
    ok = bool(code_res.get("ok")) and bool(data_res.get("ok"))
    msg = f"{code_res.get('message', '')} · {data_res.get('message', '')} ({ts})".strip(" ·")
    return {
        "ok": ok,
        "code": code_res,
        "data": data_res,
        "code_updated": bool(code_res.get("updated")),
        "message": msg,
    }
