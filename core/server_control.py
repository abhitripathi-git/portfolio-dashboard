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
clean_env = {clean_env!r}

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
        env=clean_env,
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
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return target_log


def _find_google_drive_backup_dir() -> Path | None:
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


def sync_backup_to_cloud(db_path: Path, backup_dir: Path | None = None) -> dict[str, object]:
    """Create an atomic SQLite snapshot + portable zip and sync to Google Drive (or local backups/)."""
    import shutil
    import sqlite3
    from datetime import datetime

    drive_dir = backup_dir or _find_google_drive_backup_dir()
    if drive_dir is not None:
        dest_dir = drive_dir
        mode = "Google Drive"
    else:
        dest_dir = BASE_DIR / "backups"
        mode = "Local backups/"
    dest_dir.mkdir(parents=True, exist_ok=True)

    # 1. Atomic online SQLite backup (safe even with WAL active)
    db_dest = dest_dir / "portfolio.db"
    src_conn = sqlite3.connect(str(db_path))
    dst_conn = sqlite3.connect(str(db_dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # 2. Run package_backup.sh if available and overwrite a single latest zip (prune old timestamped zips)
    pkg_script = BASE_DIR / "scripts" / "package_backup.sh"
    zip_dest: Path | None = None
    if pkg_script.exists():
        try:
            subprocess.run(["bash", str(pkg_script)], cwd=str(BASE_DIR), check=False, capture_output=True, timeout=45)
        except subprocess.TimeoutExpired:
            pass
        zips = sorted(BASE_DIR.parent.glob("portfolio-dashboard-backup-*.zip"))
        if zips:
            latest_zip = zips[-1]
            zip_dest = dest_dir / "portfolio-dashboard-backup-latest.zip"
            shutil.copy2(latest_zip, zip_dest)
            for old_zip in zips:
                old_zip.unlink(missing_ok=True)
            for old_drive_zip in dest_dir.glob("portfolio-dashboard-backup-*.zip"):
                if old_drive_zip.name != zip_dest.name:
                    old_drive_zip.unlink(missing_ok=True)

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    return {
        "mode": mode,
        "dest_dir": dest_dir,
        "db_backup_path": db_dest,
        "zip_backup_path": zip_dest,
        "message": f"Synced to {mode} at {ts}",
    }


def sync_code_to_github(repo_dir: Path | None = None) -> dict[str, object]:
    """Stage, commit (if dirty), and push code changes to GitHub (`origin`), never touching DB/.env."""
    from datetime import datetime

    root = Path(repo_dir or BASE_DIR)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}

    if not (root / ".git").exists():
        return {"ok": False, "message": "Git repository not initialized in project root."}

    # Stage updates to already-tracked files only (never auto-adds stray untracked exports)
    add_res = subprocess.run(["git", "add", "-u"], cwd=str(root), env=env, capture_output=True, text=True)
    if add_res.returncode != 0:
        return {"ok": False, "message": f"git add failed: {add_res.stderr.strip()}"}

    status_res = subprocess.run(
        ["git", "status", "--porcelain", "-uno"], cwd=str(root), env=env, capture_output=True, text=True
    )
    committed = False
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    if status_res.stdout.strip():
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

    note = "Committed & pushed" if committed else "Already up-to-date; pushed"
    return {"ok": True, "committed": committed, "message": f"{note} to GitHub at {ts}"}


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


def sync_data_to_github_private_repo(
    db_path: Path,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
) -> dict[str, object]:
    """Push an atomic portfolio.db snapshot to a private GitHub repo using a single orphan commit (no history bloat)."""
    import sqlite3
    from datetime import datetime

    target_url = (repo_url or _resolve_data_repo_url()).strip()
    if not target_url:
        return {"ok": False, "skipped": True, "message": "No private data repo URL configured."}

    work_dir = Path(stage_dir or (BASE_DIR / "data" / ".data_repo_sync"))
    work_dir.mkdir(parents=True, exist_ok=True)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    # Initialize clean local git repo & orphan branch so remote keeps only 1 latest commit
    if not (work_dir / ".git").exists():
        init_res = subprocess.run(["git", "init"], cwd=str(work_dir), env=env, capture_output=True, text=True)
        if init_res.returncode != 0:
            return {"ok": False, "message": f"git init failed: {init_res.stderr.strip()}"}

    subprocess.run(["git", "remote", "remove", "origin"], cwd=str(work_dir), env=env, capture_output=True, text=True)
    subprocess.run(["git", "remote", "add", "origin", target_url], cwd=str(work_dir), env=env, capture_output=True, text=True)
    subprocess.run(["git", "checkout", "--orphan", "__latest_db__"], cwd=str(work_dir), env=env, capture_output=True, text=True)

    # Atomic SQLite backup copy + concise README
    db_dest = work_dir / "portfolio.db"
    src_conn = sqlite3.connect(str(db_path))
    dst_conn = sqlite3.connect(str(db_dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    (work_dir / "README.md").write_text(
        f"# Portfolio Dashboard Private DB Backup\n\nLatest atomic `portfolio.db` snapshot synced at `{ts}`.\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "add", "portfolio.db", "README.md"], cwd=str(work_dir), env=env, capture_output=True, text=True)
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

    return {"ok": True, "repo_url": target_url, "message": f"Pushed latest DB to private GitHub repo at {ts}"}


def sync_online(db_path: Path, backup_dir: Path | None = None) -> dict[str, object]:
    """Single-click online sync: DB + zip to Google Drive, code to GitHub, and DB to private GitHub data repo."""
    from datetime import datetime

    drive_res = sync_backup_to_cloud(db_path, backup_dir=backup_dir)
    git_res = sync_code_to_github()
    data_git_res = sync_data_to_github_private_repo(db_path)
    ts = datetime.now().strftime("%H:%M")

    data_note = ""
    if data_git_res.get("ok"):
        data_note = " + Data Repo"
    elif data_git_res.get("skipped"):
        data_note = f" (Data Repo: {data_git_res.get('message')})"
    else:
        data_note = f" (Data Repo failed: {data_git_res.get('message')})"

    if git_res.get("ok"):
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
        "message": f"{drive_res['mode']} synced at {ts} · GitHub: {git_res.get('message', 'push skipped')}{data_note}",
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


def pull_data_from_cloud(
    db_path: Path,
    repo_url: str | None = None,
    stage_dir: Path | None = None,
    backup_dir: Path | None = None,
) -> dict[str, object]:
    """Restore latest portfolio.db from private GitHub data repo (preferred) or Google Drive fallback."""
    import sqlite3
    from datetime import datetime

    target_url = (repo_url or _resolve_data_repo_url()).strip()
    work_dir = Path(stage_dir or (BASE_DIR / "data" / ".data_repo_sync"))
    work_dir.mkdir(parents=True, exist_ok=True)
    env = {**_clean_subprocess_env(), "GIT_TERMINAL_PROMPT": "0"}

    source_db: Path | None = None
    source_label = ""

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
                timeout=45,
            )
            if fetch_res.returncode == 0:
                subprocess.run(["git", "checkout", "-B", "main", "FETCH_HEAD"], cwd=str(work_dir), env=env, capture_output=True, text=True)
                cand = work_dir / "portfolio.db"
                if cand.exists() and cand.stat().st_size > 0:
                    source_db = cand
                    source_label = "Private GitHub Data Repo"
        except subprocess.TimeoutExpired:
            pass

    if source_db is None:
        drive_dir = backup_dir or _find_google_drive_backup_dir()
        if drive_dir and (drive_dir / "portfolio.db").exists():
            source_db = drive_dir / "portfolio.db"
            source_label = "Google Drive"

    if source_db is None:
        return {"ok": False, "message": "No remote DB found in Private Data Repo or Google Drive."}

    # Safety local backup before overwriting active DB
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        pre_bak = db_path.with_suffix(".db.pre_pull_bak")
        s_old = sqlite3.connect(str(db_path))
        d_old = sqlite3.connect(str(pre_bak))
        try:
            s_old.backup(d_old)
        finally:
            d_old.close()
            s_old.close()

    src_conn = sqlite3.connect(str(source_db))
    dst_conn = sqlite3.connect(str(db_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    ts = datetime.now().strftime("%H:%M")
    return {"ok": True, "source": source_label, "message": f"Restored DB from {source_label} at {ts}"}


def pull_online(db_path: Path, backup_dir: Path | None = None) -> dict[str, object]:
    """Single-click pull: fast-forward code from GitHub and restore latest DB from Data Repo / Drive."""
    from datetime import datetime

    code_res = pull_code_from_github()
    data_res = pull_data_from_cloud(db_path, backup_dir=backup_dir)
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
