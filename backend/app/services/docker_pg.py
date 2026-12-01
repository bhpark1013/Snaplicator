from __future__ import annotations

import functools
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, List, Tuple

from . import clone_progress
import time
import json

from .btrfs import write_snaplicator_metadata, read_snaplicator_metadata, get_clone_detail, delete_subvolume

logger = logging.getLogger(__name__)


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, capture_output=True)


def _is_btrfs_subvolume(path: Path) -> bool:
    try:
        _run(["sudo", "-n", "btrfs", "subvolume", "show", str(path)])
        return True
    except subprocess.CalledProcessError:
        return False


_TIMING_LOG_PATH = Path(__file__).resolve().parents[3] / "timing.log"


def _timing_log(message: str) -> None:
    try:
        print(message, flush=True)
    except Exception:
        pass
    try:
        with open(_TIMING_LOG_PATH, "a", encoding="utf-8") as f:
            ts = datetime.now().isoformat()
            f.write(f"{ts} {message}\n")
    except Exception:
        pass


def _detect_postgres_uid_gid(image: str) -> tuple[int, int]:
    """Detect numeric uid:gid of the postgres user inside the given image.

    Fallback to 999:999 if detection fails.
    """
    try:
        # Try using sh with id; compatible with most distros (alpine/debian)
        proc = subprocess.run(
            [
                "docker", "run", "--rm", "--entrypoint", "sh", image,
                "-c", "id -u postgres; id -g postgres",
            ],
            check=True, text=True, capture_output=True,
        )
        lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
        uid = int(lines[0]) if len(lines) >= 1 else 999
        gid = int(lines[1]) if len(lines) >= 2 else uid
        return uid, gid
    except Exception:
        return 999, 999


def _pgdata_env_for_clone_path(clone_path: Path) -> str:
    # Use sudo test to avoid permission issues on files owned by uid 999
    try:
        subprocess.run(["sudo", "test", "-f", str(clone_path / "PG_VERSION")], check=True)
        return "/var/lib/postgresql/data"
    except subprocess.CalledProcessError:
        pass
    try:
        subprocess.run(["sudo", "test", "-f", str(clone_path / "pgdata" / "PG_VERSION")], check=True)
        return "/var/lib/postgresql/data/pgdata"
    except subprocess.CalledProcessError:
        raise RuntimeError(
            f"Could not determine PGDATA inside snapshot. Neither PG_VERSION nor pgdata/PG_VERSION found in {clone_path}"
        )


def _port_listening(port: int) -> bool:
    """Something LISTENs on the port (any address), per `ss -ltn`."""
    try:
        out = subprocess.run(["ss", "-ltn"], text=True, capture_output=True, check=True).stdout
        return f":{port} " in out
    except Exception:
        return False


def _port_bindable(port: int) -> bool:
    """The port can actually be bound on 0.0.0.0 right now.

    A listener check alone misses the port being some outgoing connection's
    source port (ESTABLISHED / TIME-WAIT): nothing listens, yet `docker run
    -p` fails with "address already in use". Binding without SO_REUSEADDR
    is the question docker will ask, so ask it first. The manager runs with
    network_mode: host, so this is the host's port space.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        s.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def is_port_in_use(port: int) -> bool:
    """Check if a port is currently in use: listened on, or not bindable."""
    return _port_listening(port) or not _port_bindable(port)


def _find_free_port(start_port: int, attempts: int = 1000) -> int:
    port = start_port
    for _ in range(attempts):
        if is_port_in_use(port):
            port += 1
            continue
        return port
    raise RuntimeError(f"Failed to find a free port starting from {start_port}")


def _is_port_conflict(message: str) -> bool:
    return "address already in use" in message or "already allocated" in message


def _find_container_mounting_path(host_path: Path) -> Optional[str]:
    """Return the name of a running container that mounts host_path at /var/lib/postgresql/data*.

    If multiple containers match, return the first.
    """
    try:
        ids_out = subprocess.run(["docker", "ps", "-q"], check=True, text=True, capture_output=True).stdout
        container_ids = [line.strip() for line in ids_out.splitlines() if line.strip()]
    except subprocess.CalledProcessError:
        return None
    for cid in container_ids:
        try:
            ins = subprocess.run(["docker", "inspect", "--format", "{{.Name}}\t{{json .Mounts}}", cid], check=True, text=True, capture_output=True).stdout.strip()
            if not ins:
                continue
            name_raw, mounts_json = (ins.split("\t") + [""])[:2]
            cname = name_raw.lstrip('/')
            mounts = []
            try:
                mounts = json.loads(mounts_json) or []
            except Exception:
                mounts = []
            for m in mounts:
                dest = m.get("Destination", "")
                src = m.get("Source", "")
                if not dest.startswith("/var/lib/postgresql/data") or not src:
                    continue
                try:
                    resolved = str(Path(src).resolve())
                except Exception:
                    resolved = src
                if resolved == str(host_path.resolve()):
                    return cname
        except subprocess.CalledProcessError:
            continue
    return None


def _force_checkpoint_on_container(container_name: str, user: str, db: str) -> None:
    """Force CHECKPOINT (and switch WAL) inside the given Postgres container.

    Best-effort: ignore failures but surface via timing logs.
    """
    t0 = time.monotonic()
    try:
        # Switch WAL to ensure current WAL segment is closed, then CHECKPOINT
        subprocess.run([
            "docker", "exec", container_name,
            "psql", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", db,
            "-c", "SELECT pg_switch_wal();",
        ], check=True, text=True, capture_output=True)
        subprocess.run([
            "docker", "exec", container_name,
            "psql", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", db,
            "-c", "CHECKPOINT;",
        ], check=True, text=True, capture_output=True)
        t1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] pre_checkpoint_ms={int((t1-t0)*1000)} container={container_name}")
    except subprocess.CalledProcessError as e:
        t1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] pre_checkpoint_failed_ms={int((t1-t0)*1000)} container={container_name} err={str(e).strip()}")


def _ensure_docker_network(network_name: str) -> None:
    try:
        tn0 = time.monotonic()
        out = subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"], check=True, text=True, capture_output=True).stdout
        nets = set(line.strip() for line in out.splitlines())
        if network_name not in nets:
            subprocess.run(["docker", "network", "create", network_name], check=True)
        tn1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] docker_network_prepare_ms={int((tn1-tn0)*1000)} network={network_name}")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to ensure docker network: {e}")


_SEQUENCE_SYNC_SQL = """DO $$
DECLARE
  r RECORD;
  v_max       bigint;
  v_start     bigint;
  seq_oqname  text;
BEGIN
  FOR r IN
    SELECT
      ns.nspname        AS table_schema,
      tbl.relname       AS table_name,
      col.attname       AS column_name,
      seq_ns.nspname    AS seq_schema,
      seq.relname       AS seq_name,
      seq.oid           AS seq_oid
    FROM pg_class seq
    JOIN pg_namespace seq_ns ON seq_ns.oid = seq.relnamespace
    JOIN pg_depend dep       ON dep.objid = seq.oid AND dep.deptype IN ('a', 'i')
    JOIN pg_class tbl        ON tbl.oid = dep.refobjid AND tbl.relkind IN ('r','p')
    JOIN pg_namespace ns     ON ns.oid = tbl.relnamespace
    JOIN pg_attribute col    ON col.attrelid = tbl.oid AND col.attnum = dep.refobjsubid AND NOT col.attisdropped
    WHERE seq.relkind = 'S'
  LOOP
    seq_oqname := format('%I.%I', r.seq_schema, r.seq_name);
    EXECUTE format('SELECT max(%I) FROM %I.%I', r.column_name, r.table_schema, r.table_name)
      INTO v_max;
    SELECT s.start_value
      INTO v_start
      FROM pg_sequences s
     WHERE s.schemaname  = r.seq_schema
       AND s.sequencename = r.seq_name;
    IF v_max IS NULL THEN
      PERFORM setval(seq_oqname, v_start, true);
    ELSE
      PERFORM setval(seq_oqname, v_max, true);
    END IF;
  END LOOP;
END$$;"""


def _sync_owned_sequences(container_name: str, user: str, db: str) -> None:
    clone_progress.stage("sequences")
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [
                "docker", "exec", container_name,
                "psql", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", db,
                "-c", _SEQUENCE_SYNC_SQL,
            ],
            text=True,
            capture_output=True,
            check=True,
        )
        t1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] sequence_sync_ms={int((t1-t0)*1000)} container={container_name}")
        stdout = (proc.stdout or "").strip()
        if stdout:
            _timing_log(f"[CLONE_TIMING] sequence_sync_stdout container={container_name} out={stdout}")
    except subprocess.CalledProcessError as e:
        t1 = time.monotonic()
        stderr = (e.stderr or e.stdout or "").strip()
        _timing_log(f"[CLONE_TIMING] sequence_sync_failed_ms={int((t1-t0)*1000)} container={container_name} err={stderr}")
        raise RuntimeError(f"Sequence synchronization failed: {stderr}") from e


@dataclass
class CloneOptions:
    root_data_dir: str
    main_data_dir: str
    snapshot_name: str
    container_name: str
    network_name: str
    host_port: int
    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_image: str = "postgres:17"
    description: Optional[str] = None
    display_name: Optional[str] = None



def _unique_stamp() -> str:
    """Timestamp for a new subvolume / container name, unique even within one second.

    Names used to be the bare second (`replica-clone-20261102-061437`), so two
    clones requested in the same second got the same path and the second
    `btrfs subvolume snapshot` failed with "File exists" -> POST /clones 500
    (2026-11-02, a prod-exec rehearsal and a QA host 0.1s apart). The random
    tail keeps names sortable by time while making a collision practically
    impossible.
    """
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


# Held from picking a free host port until `docker run` has published it.
# _find_free_port only asks "is anything listening now", so two clones built
# concurrently would both pick the same port and the second `docker run`
# would fail with "port is already allocated". The manager is one uvicorn
# process whose sync routes run on a thread pool, so a thread lock covers it.
_PORT_LOCK = threading.Lock()


def _tracked(what: str, name_of):
    """Report this operation's stages, and close the record however it ends.

    A decorator rather than a `with` inside each function because the failure
    path is the one that matters: an exception between begin() and finish()
    leaves the record active forever, and the screen watching it waits on a
    clone that is already gone.
    """
    def decorate(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            clone_progress.begin(what, name_of(*args, **kwargs))
            try:
                result = fn(*args, **kwargs)
            except BaseException as e:
                clone_progress.finish(error=str(e).strip() or e.__class__.__name__)
                raise
            clone_progress.finish()
            return result
        return inner
    return decorate


def _launch_clone_container(
    clone_path: Path,
    opts: CloneOptions,
    container_name: str,
    host_port_hint: Optional[int],
    description: Optional[str],
    remove_existing: bool = True,
    run_anonymize: bool = True,
) -> Tuple[int, str, bool, Optional[str]]:
    container_pgdata = _pgdata_env_for_clone_path(clone_path)

    if remove_existing:
        subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)

    _ensure_docker_network(opts.network_name)

    # Released right after `docker run` below (see _PORT_LOCK).
    _PORT_LOCK.acquire()
    try:
        host_port = int(host_port_hint) if host_port_hint is not None else _find_free_port(int(opts.host_port))
    except BaseException:
        _PORT_LOCK.release()
        raise

    labels = [
        "--label", "snaplicator=1",
        "--label", f"snaplicator.role=clone",
        "--label", f"snaplicator.main={opts.main_data_dir}",
    ]
    if description is not None:
        labels.extend(["--label", f"snaplicator.description={description}"])

    envs = [
        "-e", f"POSTGRES_USER={opts.postgres_user}",
        "-e", f"POSTGRES_PASSWORD={opts.postgres_password}",
        "-e", f"POSTGRES_DB={opts.postgres_db}",
        "-e", f"PGDATA={container_pgdata}",
    ]

    cmd = [
        "docker", "run", "-d",
        "--name", container_name,
        # Clones are long-lived dev databases: a host reboot must bring them
        # back, and nothing else does it (the manager is not a supervisor).
        "--restart", "unless-stopped",
        # json-file logs never rotate by default; the main replica's reached
        # 1.3G and `docker logs --tail` on it timed out.
        "--log-opt", "max-size=50m", "--log-opt", "max-file=3",
        # Docker's 64MB /dev/shm default is too small for parallel VACUUM and
        # parallel hash (dynamic shared memory): "could not resize shared
        # memory segment ... No space left on device".
        "--shm-size", os.environ.get("CLONE_SHM_SIZE", "512m"),
        "--network", opts.network_name,
        "-p", f"{host_port}:5432",
        *labels,
        *envs,
        "-v", f"{str(clone_path)}:/var/lib/postgresql/data",
        opts.postgres_image,
        "-c", "max_logical_replication_workers=0",
        # A clone is a dev database, not a primary: a small WAL budget keeps
        # it from holding GBs of segments, and compressed full-page images
        # mean fewer new blocks written after each checkpoint.
        "-c", "max_wal_size=256MB",
        "-c", "min_wal_size=80MB",
        "-c", "wal_compression=on",
    ]

    anonymize_ran = False
    anonymize_output: Optional[str] = None

    clone_progress.stage("container")
    tr0 = time.monotonic()
    # Capture docker's stderr: without it a failed `docker run` surfaces only
    # as "Command '[...]' returned non-zero exit status N", and the alert's
    # 500-char cut drops even that, leaving the cause (port taken, name
    # conflict, network missing, ...) invisible.
    try:
        # A port we picked ourselves can be lost between the check and docker
        # binding it; try the next free one once. A port the caller asked
        # for is theirs to change, so that failure goes back to them.
        for attempt in range(1 if host_port_hint is not None else 2):
            run = subprocess.run(cmd, text=True, capture_output=True)
            if run.returncode == 0:
                break
            message = f"{run.stderr or ''} {run.stdout or ''}"
            # `docker run` leaves the container it created behind when the
            # start fails ("Created", 29 of them on prod). Remove it — unless
            # the failure is that the name already belongs to another
            # container, which is not ours to delete.
            if "already in use by container" not in message:
                subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
            if attempt == 0 and host_port_hint is None and _is_port_conflict(message):
                logger.warning("docker run: port %s taken at bind time, retrying on the next free port", host_port)
                host_port = _find_free_port(host_port + 1)
                cmd[cmd.index("-p") + 1] = f"{host_port}:5432"
                continue
            break
    finally:
        _PORT_LOCK.release()
    if run.returncode != 0:
        stderr = (run.stderr or "").strip()
        stdout = (run.stdout or "").strip()
        logger.error(
            "docker run failed: container=%s port=%s exit=%s stderr=%r stdout=%r cmd=%r",
            container_name, host_port, run.returncode, stderr, stdout, cmd,
        )
        try:
            port_holders = subprocess.run(
                ["docker", "ps", "-a", "--filter", f"publish={host_port}",
                 "--format", "{{.Names}} {{.Status}} {{.Ports}}"],
                text=True, capture_output=True,
            ).stdout.strip()
            listening = _port_listening(host_port)
            bindable = _port_bindable(host_port)
            logger.error(
                "docker run failed: port %s listening=%s bindable=%s containers_publishing_port=%r",
                host_port, listening, bindable, port_holders,
            )
        except Exception:
            port_holders, listening, bindable = "", None, None
        # Cause first, so it survives any downstream truncation.
        raise RuntimeError(
            f"docker run exit {run.returncode}: {stderr or stdout or '(no output)'}"
            f" [container={container_name} port={host_port} port_listening={listening}"
            f" port_bindable={bindable} port_holders={port_holders or '-'}]"
        )
    tr1 = time.monotonic()
    _timing_log(f"[CLONE_TIMING] docker_run_ms={int((tr1-tr0)*1000)} container={container_name} port={host_port}")

    clone_progress.stage("ready")
    tw0 = time.monotonic()
    for _ in range(60):
        ready = subprocess.run(
            [
                "docker", "exec", container_name,
                "pg_isready", "-U", opts.postgres_user, "-d", opts.postgres_db,
            ],
            capture_output=True, text=True,
        )
        if ready.returncode == 0:
            break
        time.sleep(1)
    for _ in range(10):
        st = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", container_name], capture_output=True, text=True)
        ok = st.returncode == 0 and st.stdout.strip() == "true"
        ex = subprocess.run(["docker", "exec", container_name, "sh", "-c", "true"], capture_output=True, text=True)
        if ok and ex.returncode == 0:
            break
        time.sleep(1)
    tw1 = time.monotonic()
    _timing_log(f"[CLONE_TIMING] container_ready_wait_ms={int((tw1-tw0)*1000)} container={container_name}")

    clone_progress.stage("subscriptions")
    subs_proc = subprocess.run(
        [
            "docker", "exec", container_name,
            "psql", "-U", opts.postgres_user, "-d", opts.postgres_db, "-tAc",
            "SELECT subname FROM pg_subscription",
        ],
        capture_output=True, text=True,
    )
    subs_out = subs_proc.stdout.strip()
    if subs_out:
        for sub in subs_out.splitlines():
            sub = sub.strip()
            if not sub:
                continue
            subprocess.run(
                [
                    "docker", "exec", container_name,
                    "psql", "-v", "ON_ERROR_STOP=1", "-U", opts.postgres_user, "-d", opts.postgres_db,
                    "-c", f"ALTER SUBSCRIPTION \"{sub}\" DISABLE;",
                ],
                check=False,
            )

    try:
        _sync_owned_sequences(container_name, opts.postgres_user, opts.postgres_db)
    except Exception:
        subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
        raise

    repo_root = str(Path(__file__).resolve().parents[3])
    anon_file = Path(repo_root) / "configs/anonymize.sql"
    if run_anonymize:
        # Fail closed. A missing or statement-less script used to mean "skip
        # masking", which publishes a clone of production data that is
        # indistinguishable from a masked one. Opting out must be declared.
        from . import anonymize as anon_svc
        ready = anon_svc.readiness()
        if not ready["ok"]:
            subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
            raise RuntimeError(
                "Refusing to publish a clone without anonymization: " + ready["reason"]
            )
        if ready["opted_out"]:
            run_anonymize = False
            anonymize_ran = True
            anonymize_output = ready["reason"]
            _timing_log(f"[CLONE_TIMING] anonymize_opted_out container={container_name}")

    if run_anonymize and anon_file.exists():
        _timing_log(f"[CLONE_TIMING] anonymize_start file={anon_file}")
        clone_progress.stage("anonymize")
        ta0 = time.monotonic()
        copy_ok = False
        for _ in range(5):
            cp = subprocess.run(["docker", "cp", str(anon_file), f"{container_name}:/tmp/anonymize.sql"], capture_output=True, text=True)
            if cp.returncode == 0:
                copy_ok = True
                break
            time.sleep(1)
        if not copy_ok:
            subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
            raise RuntimeError("Anonymization setup failed: unable to copy anonymize.sql into container")

        exec_ok = False
        last_err = ""
        last_out = ""
        for _ in range(5):
            run_anon = subprocess.run(
                [
                    "docker", "exec", container_name,
                    "psql", "-v", "ON_ERROR_STOP=1", "-U", opts.postgres_user, "-d", opts.postgres_db,
                    "-f", "/tmp/anonymize.sql",
                ],
                capture_output=True, text=True,
            )
            if run_anon.returncode == 0:
                exec_ok = True
                anonymize_ran = True
                last_out = (run_anon.stdout or "").strip()
                break
            last_err = (run_anon.stderr or run_anon.stdout or "").strip()
            time.sleep(1)
        if not exec_ok:
            subprocess.run(["docker", "rm", "-f", container_name], check=False, capture_output=True)
            raise RuntimeError(f"Anonymization failed: {last_err}")
        anonymize_output = last_out
        ta1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] anonymization_ms={int((ta1-ta0)*1000)} container={container_name}")

    return host_port, container_pgdata, anonymize_ran, anonymize_output


def clone_from_snapshot_and_run(opts: CloneOptions) -> Dict:
    root = Path(opts.root_data_dir)
    snap_path = root / opts.snapshot_name
    if not snap_path.exists() or not _is_btrfs_subvolume(snap_path):
        raise FileNotFoundError(f"Snapshot not found or not a subvolume: {snap_path}")
    snap_meta = read_snaplicator_metadata(snap_path)
    # Main snapshots hold raw (non-anonymized) data; only clone snapshots are
    # already anonymized. Fail safe: anonymize unless provably a clone snapshot.
    run_anonymize = snap_meta.get("type") != "clone_snapshot"

    ts = _unique_stamp()
    clone_name = f"{opts.main_data_dir}-clone-{ts}"
    clone_path = root / clone_name

    t0 = time.monotonic()
    clone_progress.stage("snapshot")
    _run(["sudo", "-n", "btrfs", "subvolume", "snapshot", str(snap_path), str(clone_path)])
    t1 = time.monotonic()
    _timing_log(f"[CLONE_TIMING] btrfs_snapshot_ms={int((t1-t0)*1000)} source={snap_path} target={clone_path}")

    uid, gid = _detect_postgres_uid_gid(opts.postgres_image)
    clone_progress.stage("permissions")
    _run(["sudo", "-n", "chown", "-R", f"{uid}:{gid}", str(clone_path)])
    _run(["sudo", "-n", "chmod", "-R", "u+rwX,go-rwx", str(clone_path)])

    meta = {
        "name": clone_name,
        "path": str(clone_path),
        "source_snapshot": str(snap_path),
        "root_data_dir": str(root),
        "main_data_dir": opts.main_data_dir,
        "created_at": datetime.now().isoformat(),
        "created_by": "snaplicator-api",
        "display_name": opts.display_name,
        "description": opts.description,
    }
    meta_json = json.dumps(meta, ensure_ascii=False)
    meta_path = clone_path / ".snaplicator.json"
    try:
        _run(["sudo", "-n", "bash", "-lc", f"cat > {meta_path!s} <<'EOF'\n{meta_json}\nEOF\n"])
    except subprocess.CalledProcessError:
        pass
    try:
        _run(["sudo", "-n", "setfattr", "-n", "user.snaplicator", "-v", meta_json, str(clone_path)])
    except subprocess.CalledProcessError:
        pass

    container_name = f"{opts.container_name}-{ts}"
    try:
        host_port, container_pgdata, anonymize_ran, anonymize_output = _launch_clone_container(
            clone_path=clone_path,
            opts=opts,
            container_name=container_name,
            host_port_hint=None,
            description=opts.description,
            run_anonymize=run_anonymize,
        )
    except Exception:
        _delete_subvolume_quietly(clone_path)
        raise

    return {
        "snapshot": str(snap_path),
        "clone_subvolume": str(clone_path),
        "container_name": container_name,
        "host_port": host_port,
        "pgdata": container_pgdata,
        "metadata_path": str(meta_path),
        "anonymize_ran": anonymize_ran,
        "anonymize_output": anonymize_output,
    }


def _create_db_user(container_name: str, opts: CloneOptions, username: str, password: str) -> None:
    """Create (or update) an additional login role inside a freshly launched clone."""
    clone_progress.stage("user")
    if not re.fullmatch(r"[A-Za-z0-9_]+", username):
        raise ValueError("Invalid username: only letters, digits and underscore are allowed")
    escaped_pw = password.replace("'", "''")
    sql = (
        "DO $$ BEGIN "
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{username}') THEN "
        f"CREATE ROLE \"{username}\" WITH LOGIN SUPERUSER PASSWORD '{escaped_pw}'; "
        f"ELSE ALTER ROLE \"{username}\" WITH LOGIN SUPERUSER PASSWORD '{escaped_pw}'; "
        "END IF; END $$;"
    )
    last_err = ""
    for _ in range(10):
        res = subprocess.run(
            ["docker", "exec", container_name, "psql", "-U", opts.postgres_user, "-d", opts.postgres_db, "-c", sql],
            capture_output=True, text=True,
        )
        if res.returncode == 0:
            return
        last_err = (res.stderr or res.stdout or "").strip()
        time.sleep(1)
    raise RuntimeError(f"Clone started but creating user '{username}' failed: {last_err}")


@_tracked("create", lambda opts, *a, **k: opts.display_name or "new clone")
def clone_from_main_and_run(opts: CloneOptions, host_port_override: Optional[int] = None, db_user: Optional[str] = None, db_password: Optional[str] = None) -> Dict:
    root = Path(opts.root_data_dir)
    src_main = root / opts.main_data_dir
    if not src_main.exists() or not _is_btrfs_subvolume(src_main):
        raise FileNotFoundError(f"Main replica not found or not a subvolume: {src_main}")

    ts = _unique_stamp()
    clone_name = f"{opts.main_data_dir}-clone-{ts}"
    clone_path = root / clone_name

    try:
        clone_progress.stage("checkpoint")
        src_container = _find_container_mounting_path(src_main)
        if src_container:
            _force_checkpoint_on_container(src_container, opts.postgres_user, opts.postgres_db)
        else:
            _timing_log(f"[CLONE_TIMING] pre_checkpoint_skipped reason=no_container_for_src path={src_main}")
    except Exception as e:
        _timing_log(f"[CLONE_TIMING] pre_checkpoint_error path={src_main} err={str(e).strip()}")

    t0 = time.monotonic()
    clone_progress.stage("snapshot")
    _run(["sudo", "-n", "btrfs", "subvolume", "snapshot", str(src_main), str(clone_path)])
    t1 = time.monotonic()
    _timing_log(f"[CLONE_TIMING] btrfs_snapshot_ms={int((t1-t0)*1000)} source={src_main} target={clone_path}")

    uid, gid = _detect_postgres_uid_gid(opts.postgres_image)
    clone_progress.stage("permissions")
    _run(["sudo", "-n", "chown", "-R", f"{uid}:{gid}", str(clone_path)])
    _run(["sudo", "-n", "chmod", "-R", "u+rwX,go-rwx", str(clone_path)])

    meta = {
        "name": clone_name,
        "path": str(clone_path),
        "source_main_path": str(src_main),
        "root_data_dir": str(root),
        "main_data_dir": opts.main_data_dir,
        "created_at": datetime.now().isoformat(),
        "created_by": "snaplicator-api",
        "display_name": opts.display_name,
        "description": opts.description,
    }
    meta_json = json.dumps(meta, ensure_ascii=False)
    meta_path = clone_path / ".snaplicator.json"
    try:
        _run(["sudo", "-n", "bash", "-lc", f"cat > {meta_path!s} <<'EOF'\n{meta_json}\nEOF\n"])
    except subprocess.CalledProcessError:
        pass
    try:
        _run(["sudo", "-n", "setfattr", "-n", "user.snaplicator", "-v", meta_json, str(clone_path)])
    except subprocess.CalledProcessError:
        pass

    container_name = f"{opts.container_name}-{ts}"
    try:
        host_port, container_pgdata, anonymize_ran, anonymize_output = _launch_clone_container(
            clone_path=clone_path,
            opts=opts,
            container_name=container_name,
            host_port_hint=host_port_override,
            description=opts.description,
        )
    except Exception:
        # The subvolume holds a raw copy of production data that was never
        # masked; leaving it behind is both a disk leak and a copy nobody
        # accounted for.
        _delete_subvolume_quietly(clone_path)
        raise

    if db_user and db_password:
        _create_db_user(container_name, opts, db_user, db_password)

    return {
        "source_main": str(src_main),
        "db_user": db_user or opts.postgres_user,
        "clone_subvolume": str(clone_path),
        "container_name": container_name,
        "host_port": host_port,
        "pgdata": container_pgdata,
        "metadata_path": str(meta_path),
        "anonymize_ran": anonymize_ran,
        "anonymize_output": anonymize_output,
    }


def _delete_subvolume_quietly(path: Path) -> None:
    """Best-effort subvolume removal on a cleanup path, where raising would
    replace the real error with a less useful one."""
    try:
        if path.exists():
            _run(["sudo", "-n", "btrfs", "subvolume", "delete", str(path)])
    except subprocess.CalledProcessError as e:
        _timing_log(f"[CLONE_TIMING] cleanup_delete_failed path={path} err={str(e).strip()}")


def _stage_then_swap_clone_data(
    *,
    source_subvol,
    host_path,
    target_container: str,
    host_port,
    opts: "CloneOptions",
    meta: Dict,
    description: Optional[str],
    run_anonymize: bool,
    temp_suffix: str,
) -> Tuple[int, str, bool, Optional[str]]:
    """Rebuild a clone's data without putting the running clone at risk.

    The replacement subvolume is fully prepared AND anonymized behind a
    staging container on a spare port, while the clone the user is connected
    to keeps serving. Only after that succeeds is anything destructive done.

    The final step has to be a container recreate rather than a port hand-off:
    Docker fixes a published port at creation and cannot re-bind it on a live
    container. That is acceptable here precisely because the data is already
    prepared and masked on disk by then, so the recreate is the cheapest and
    least failure-prone step in the sequence.

    Anything that fails before the swap leaves the existing clone untouched
    and still serving. A failure during the swap restores the previous
    subvolume and brings the clone back up on its original port.
    """
    ts = _unique_stamp()
    temp_path = host_path.parent / f"{host_path.name}-{temp_suffix}-{ts}"
    staging_container = f"{target_container}-staging-{ts}"

    # ── Stage: build and validate the replacement out of the way ──
    try:
        t0 = time.monotonic()
        clone_progress.stage("snapshot")
        _run(["sudo", "-n", "btrfs", "subvolume", "snapshot", str(source_subvol), str(temp_path)])
        t1 = time.monotonic()
        _timing_log(f"[CLONE_TIMING] btrfs_snapshot_ms={int((t1-t0)*1000)} source={source_subvol} target={temp_path}")

        uid, gid = _detect_postgres_uid_gid(opts.postgres_image)
        clone_progress.stage("permissions")
        _run(["sudo", "-n", "chown", "-R", f"{uid}:{gid}", str(temp_path)])
        _run(["sudo", "-n", "chmod", "-R", "u+rwX,go-rwx", str(temp_path)])
        write_snaplicator_metadata(temp_path, meta)

        _, _, anonymize_ran, anonymize_output = _launch_clone_container(
            clone_path=temp_path,
            opts=opts,
            container_name=staging_container,
            host_port_hint=None,  # picked under _PORT_LOCK
            description=description,
            remove_existing=True,
            run_anonymize=run_anonymize,
        )
        if run_anonymize and not anonymize_ran:
            # Belt and braces: the swap is the point of no return, so never
            # cross it on a staged copy that was not actually masked.
            raise RuntimeError(
                "Staged clone reports no anonymization was applied; refusing to swap it in"
            )
        # Stop cleanly, or the final container inherits an unclean shutdown
        # and starts with crash recovery.
        subprocess.run(["docker", "stop", "-t", "60", staging_container], check=False, capture_output=True)
        subprocess.run(["docker", "rm", "-f", staging_container], check=False, capture_output=True)
    except Exception:
        subprocess.run(["docker", "rm", "-f", staging_container], check=False, capture_output=True)
        try:
            if temp_path.exists():
                _run(["sudo", "-n", "btrfs", "subvolume", "delete", str(temp_path)])
        except subprocess.CalledProcessError:
            pass
        _timing_log(
            f"[CLONE_TIMING] staging_failed container={target_container} "
            f"existing_clone_untouched=1"
        )
        raise

    # ── Swap: the only window in which the live clone is down ──
    backup_path = host_path.parent / f"{host_path.name}-prev-{ts}"
    subprocess.run(["docker", "stop", "-t", "60", target_container], check=False, capture_output=True)
    subprocess.run(["docker", "rm", "-f", target_container], check=False, capture_output=True)
    moved_backup = False
    swapped = False
    ts_swap = time.monotonic()
    try:
        if host_path.exists():
            _run(["sudo", "-n", "mv", str(host_path), str(backup_path)])
            moved_backup = True
        _run(["sudo", "-n", "mv", str(temp_path), str(host_path)])
        swapped = True
        final_port, container_pgdata, _, _ = _launch_clone_container(
            clone_path=host_path,
            opts=opts,
            container_name=target_container,
            host_port_hint=host_port,
            description=description,
            remove_existing=False,
            # Already applied to this exact data while it was staged; running
            # it again would re-randomize the fake ids for no benefit.
            run_anonymize=False,
        )
    except Exception:
        try:
            if swapped and host_path.exists():
                _run(["sudo", "-n", "mv", str(host_path), str(temp_path)])
                swapped = False
            if moved_backup and backup_path.exists():
                _run(["sudo", "-n", "mv", str(backup_path), str(host_path)])
                moved_backup = False
        except subprocess.CalledProcessError as e:
            _timing_log(f"[CLONE_TIMING] swap_restore_failed container={target_container} err={str(e).strip()}")
        subprocess.run(["docker", "rm", "-f", target_container], check=False, capture_output=True)
        try:
            _launch_clone_container(
                clone_path=host_path,
                opts=opts,
                container_name=target_container,
                host_port_hint=host_port,
                description=description,
                remove_existing=False,
                run_anonymize=False,
            )
            _timing_log(f"[CLONE_TIMING] swap_rolled_back container={target_container} clone_restored=1")
        except Exception as e:
            _timing_log(f"[CLONE_TIMING] swap_rollback_failed container={target_container} err={str(e).strip()}")
        try:
            if temp_path.exists():
                _run(["sudo", "-n", "btrfs", "subvolume", "delete", str(temp_path)])
        except subprocess.CalledProcessError:
            pass
        raise

    _timing_log(f"[CLONE_TIMING] swap_downtime_ms={int((time.monotonic()-ts_swap)*1000)} container={target_container}")

    if backup_path.exists():
        try:
            _run(["sudo", "-n", "btrfs", "subvolume", "delete", str(backup_path)])
        except subprocess.CalledProcessError:
            pass
    return final_port, container_pgdata, anonymize_ran, anonymize_output


@_tracked("refresh", lambda target_container, *a, **k: target_container)
def refresh_clone_in_place(
    target_container: str,
    opts: CloneOptions,
    description_override: Optional[str] = None,
) -> Dict:
    root = Path(opts.root_data_dir)
    src_main = root / opts.main_data_dir
    if not src_main.exists() or not _is_btrfs_subvolume(src_main):
        raise FileNotFoundError(f"Main replica not found or not a subvolume: {src_main}")

    try:
        inspect_out = subprocess.run(
            ["docker", "inspect", target_container],
            check=True,
            text=True,
            capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as e:
        raise FileNotFoundError(f"Container not found: {target_container}") from e

    try:
        inspect_data = json.loads(inspect_out)[0]
    except (IndexError, json.JSONDecodeError) as e:
        raise RuntimeError(f"Failed to inspect container: {target_container}") from e

    # NetworkSettings.Ports is the *live* mapping: docker empties it while the
    # container is stopped. HostConfig.PortBindings is the configured one and
    # survives a stop, so a clone that is merely down can still be refreshed
    # (the swap below recreates the container anyway).
    ports = inspect_data.get("NetworkSettings", {}).get("Ports", {}) or {}
    port_binding = ports.get("5432/tcp")
    if not port_binding:
        configured = inspect_data.get("HostConfig", {}).get("PortBindings", {}) or {}
        port_binding = configured.get("5432/tcp")
    if not port_binding:
        raise RuntimeError(f"Container {target_container} does not expose 5432/tcp")
    try:
        host_port = int(port_binding[0]["HostPort"])
    except (IndexError, KeyError, ValueError, TypeError) as e:
        raise RuntimeError(f"Failed to determine host port for container {target_container}") from e

    host_path: Optional[Path] = None
    for m in inspect_data.get("Mounts", []):
        dest = m.get("Destination", "")
        src = m.get("Source", "")
        if dest.startswith("/var/lib/postgresql/data") and src:
            host_path = Path(src)
            break
    if not host_path:
        raise RuntimeError(f"Could not determine clone subvolume path for container {target_container}")

    existing_meta = read_snaplicator_metadata(host_path)

    description = description_override
    if description is None:
        desc_val = existing_meta.get("description") if isinstance(existing_meta, dict) else None
        if isinstance(desc_val, str) and desc_val.strip():
            description = desc_val.strip()

    # Best-effort: force checkpoint on source main container before snapshot
    try:
        clone_progress.stage("checkpoint")
        src_container = _find_container_mounting_path(src_main)
        if src_container:
            _force_checkpoint_on_container(src_container, opts.postgres_user, opts.postgres_db)
        else:
            _timing_log(f"[CLONE_TIMING] pre_checkpoint_skipped reason=no_container_for_src path={src_main}")
    except Exception as e:
        _timing_log(f"[CLONE_TIMING] pre_checkpoint_error path={src_main} err={str(e).strip()}")

    meta = dict(existing_meta or {})
    meta.update({
        "name": host_path.name,
        "path": str(host_path),
        "source_main_path": str(src_main),
        "root_data_dir": str(root),
        "main_data_dir": opts.main_data_dir,
        "refreshed_at": datetime.now().isoformat(),
        "created_by": "snaplicator-api",
        "description": description,
    })

    host_port, container_pgdata, anonymize_ran, anonymize_output = _stage_then_swap_clone_data(
        source_subvol=src_main,
        host_path=host_path,
        target_container=target_container,
        host_port=host_port,
        opts=opts,
        meta=meta,
        description=description,
        run_anonymize=True,
        temp_suffix="refresh",
    )

    return {
        "refreshed_container": target_container,
        "host_port": host_port,
        "clone_subvolume": str(host_path),
        "pgdata": container_pgdata,
        "metadata_path": str(host_path / ".snaplicator.json"),
        "description": description,
        "anonymize_ran": anonymize_ran,
        "anonymize_output": anonymize_output,
    }


def reset_clone_to_snapshot(
    identifier: str,
    snapshot_name: str,
    opts: CloneOptions,
) -> Dict:
    clone_detail = get_clone_detail(opts.root_data_dir, opts.main_data_dir, identifier)
    if not clone_detail.get("has_container"):
        raise RuntimeError("Clone does not have an active container to reset.")

    container_name = clone_detail.get("container_name") or identifier
    host_port_hint = clone_detail.get("host_port")
    try:
        host_port_hint = int(host_port_hint) if host_port_hint is not None else None
    except Exception:
        host_port_hint = None

    host_path = Path(clone_detail["path"]).resolve()
    root = Path(opts.root_data_dir).resolve()
    snapshot_path = (root / snapshot_name).resolve()

    if not str(snapshot_path).startswith(str(root)):
        raise PermissionError(f"Snapshot path outside ROOT_DATA_DIR: {snapshot_path}")
    if not snapshot_path.exists() or not _is_btrfs_subvolume(snapshot_path):
        raise FileNotFoundError(f"Snapshot not found or not a subvolume: {snapshot_path}")

    snapshot_meta = read_snaplicator_metadata(snapshot_path)

    existing_meta = clone_detail.get("metadata") or {}
    meta = dict(existing_meta)
    # Reset does not take a description; preserve the clone's existing one
    # (falling back to the snapshot's description for legacy clones).
    description = None
    desc_candidate = meta.get("description")
    if not desc_candidate and isinstance(snapshot_meta, dict):
        desc_candidate = snapshot_meta.get("description")
    if isinstance(desc_candidate, str) and desc_candidate.strip():
        description = desc_candidate.strip()

    meta.update({
        "name": host_path.name,
        "path": str(host_path),
        "root_data_dir": str(root),
        "main_data_dir": opts.main_data_dir,
        "description": description,
        "reset_at": datetime.now().isoformat(),
        "reset_from_snapshot": snapshot_name,
        "created_by": "snaplicator-api",
    })

    host_port, container_pgdata, anonymize_ran, anonymize_output = _stage_then_swap_clone_data(
        source_subvol=snapshot_path,
        host_path=host_path,
        target_container=container_name,
        host_port=host_port_hint,
        opts=opts,
        meta=meta,
        description=description,
        run_anonymize=(snapshot_meta.get("type") != "clone_snapshot") if isinstance(snapshot_meta, dict) else True,
        temp_suffix="reset",
    )

    return {
        "reset_container": container_name,
        "host_port": host_port,
        "clone_subvolume": str(host_path),
        "pgdata": container_pgdata,
        "metadata_path": str(host_path / ".snaplicator.json"),
        "description": description,
        "snapshot_used": snapshot_name,
        "anonymize_ran": anonymize_ran,
        "anonymize_output": anonymize_output,
        "snapshot_metadata": snapshot_meta,
    }


class ClonePortInUse(RuntimeError):
    """A stopped clone cannot take its published port back.

    While a clone is down its port is just a free number, so the next clone
    created can be given it. Starting the old one then fails at the docker
    daemon, and the only way out is a different port — which is a decision,
    not a retry, so it is raised as its own type for the API to report.
    """

    def __init__(self, port: int, suggested_port: int, held_by: Optional[str] = None):
        held = f" (held by {held_by})" if held_by else ""
        super().__init__(f"Port {port} is already in use{held}")
        self.port = port
        self.suggested_port = suggested_port
        self.held_by = held_by


def _configured_host_port(container_name: str) -> Optional[int]:
    ins = subprocess.run(
        ["docker", "inspect", "-f", "{{json .HostConfig.PortBindings}}", container_name],
        capture_output=True, text=True,
    )
    if ins.returncode != 0:
        return None
    try:
        bindings = json.loads(ins.stdout.strip() or "{}") or {}
        return int(bindings["5432/tcp"][0]["HostPort"])
    except (json.JSONDecodeError, KeyError, IndexError, TypeError, ValueError):
        return None


def _container_publishing_port(port: int) -> Optional[str]:
    out = subprocess.run(
        ["docker", "ps", "--filter", f"publish={port}", "--format", "{{.Names}}"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        return None
    names = [n for n in out.stdout.split() if n]
    return names[0] if names else None


def restart_clone_container(
    container_name: str,
    postgres_user: str,
    postgres_db: str,
    wait_seconds: int = 60,
) -> Dict:
    """Start a stopped clone container, or restart a running one.

    The container is reused as-is: same data subvolume, same published port.
    A stopped clone whose port has since been handed to another container
    cannot start, and docker's own message says so — pass it through.
    """
    ins = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
        capture_output=True, text=True,
    )
    if ins.returncode != 0:
        raise FileNotFoundError(f"No container named {container_name}")
    was_running = ins.stdout.strip() == "true"
    action = "restart" if was_running else "start"

    proc = subprocess.run(["docker", action, container_name], capture_output=True, text=True)
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        if _is_port_conflict(message):
            port = _configured_host_port(container_name)
            if port is not None:
                raise ClonePortInUse(
                    port,
                    _find_free_port(port + 1),
                    _container_publishing_port(port),
                )
        raise RuntimeError(message or f"docker {action} {container_name} failed")

    ready = False
    for _ in range(max(1, wait_seconds)):
        probe = subprocess.run(
            ["docker", "exec", container_name, "pg_isready", "-U", postgres_user, "-d", postgres_db],
            capture_output=True, text=True,
        )
        if probe.returncode == 0:
            ready = True
            break
        time.sleep(1)

    return {
        "container_name": container_name,
        "action": action,
        "was_running": was_running,
        "running": True,
        "ready": ready,
    }


def start_clone_on_port(
    container_name: str,
    opts: CloneOptions,
    host_port: int,
    wait_seconds: int = 60,
) -> Dict:
    """Publish an existing clone on a different host port.

    Docker cannot rebind a container's published port, so the container is
    recreated over the same subvolume. The data is already anonymized — this
    is the same clone, only reachable elsewhere — so masking is not re-run.
    """
    if is_port_in_use(host_port):
        raise ClonePortInUse(host_port, _find_free_port(host_port + 1), _container_publishing_port(host_port))

    ins = subprocess.run(
        ["docker", "inspect", "-f", "{{json .Mounts}}", container_name],
        capture_output=True, text=True,
    )
    if ins.returncode != 0:
        raise FileNotFoundError(f"No container named {container_name}")
    clone_path: Optional[Path] = None
    try:
        for m in json.loads(ins.stdout.strip() or "[]"):
            if str(m.get("Destination", "")).startswith("/var/lib/postgresql/data") and m.get("Source"):
                clone_path = Path(m["Source"])
                break
    except json.JSONDecodeError:
        clone_path = None
    if clone_path is None:
        raise RuntimeError(f"Could not determine clone subvolume path for container {container_name}")

    meta = read_snaplicator_metadata(clone_path) or {}
    description = meta.get("description") if isinstance(meta, dict) else None

    new_port, container_pgdata, _anon_ran, _anon_out = _launch_clone_container(
        clone_path,
        opts,
        container_name,
        host_port,
        description,
        remove_existing=True,
        run_anonymize=False,
    )

    ready = False
    for _ in range(max(1, wait_seconds)):
        probe = subprocess.run(
            ["docker", "exec", container_name, "pg_isready", "-U", opts.postgres_user, "-d", opts.postgres_db],
            capture_output=True, text=True,
        )
        if probe.returncode == 0:
            ready = True
            break
        time.sleep(1)

    return {
        "container_name": container_name,
        "action": "rebound",
        "was_running": False,
        "running": True,
        "ready": ready,
        "host_port": new_port,
        "pgdata": container_pgdata,
        "clone_subvolume": str(clone_path),
    }


def list_clones(root_data_dir: str, base_container_name: Optional[str] = None) -> List[Dict]:
    """List docker containers relevant to Snaplicator clones/replica.

    Heuristics:
    - Include containers with label snaplicator=1 OR
      name startswith base_container_name (if provided) OR
      Mounts contain root_data_dir.
    - is_replica = label snaplicator.role=replica OR name == base_container_name.
    - is_clone = label snaplicator.role=clone OR name startswith f"{base_container_name}-".
    """
    try:
        out = subprocess.run(
            [
                "docker", "ps", "-a",
                "--format", "{{.ID}}\t{{.Names}}\t{{.Ports}}\t{{.Status}}\t{{.Labels}}\t{{.Mounts}}",
            ],
            check=True, text=True, capture_output=True,
        ).stdout
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"docker ps failed: {e}")

    clones: List[Dict] = []
    for line in out.splitlines():
        cid, name, ports, status, labels, mounts = (line.split("\t") + ["", "", "", "", "", ""])[:6]
        labels = labels or ""
        mounts = mounts or ""
        has_label = "snaplicator=1" in labels
        name_match = bool(base_container_name) and name.startswith(str(base_container_name))
        mounts_match = root_data_dir.rstrip("/") in mounts
        if not (has_label or name_match or mounts_match):
            continue
        is_replica = ("snaplicator.role=replica" in labels) or (bool(base_container_name) and name == str(base_container_name))
        is_clone = ("snaplicator.role=clone" in labels) or (bool(base_container_name) and name.startswith(f"{base_container_name}-"))
        clones.append({
            "id": cid,
            "name": name,
            "ports": ports,
            "status": status,
            "labels": labels,
            "is_replica": bool(is_replica),
            "is_clone": bool(is_clone),
        })
    return clones


def delete_clone(root_data_dir: str, main_data_dir: Optional[str], container_name: str) -> Dict:
    """Delete a clone by removing its docker container(s) mounting the clone subvolume, then delete the btrfs subvolume.

    Safety checks:
    - Inspect container mounts to find host source for /var/lib/postgresql/data*
    - Ensure source path is under ROOT_DATA_DIR
    - If MAIN_DATA_DIR provided, ensure basename startswith f"{MAIN_DATA_DIR}-clone-"
    - Ensure source is a btrfs subvolume
    """
    # First attempt: inspect container mounts to resolve the host clone subvolume path
    host_src: Optional[str] = None
    try:
        mounts_json = subprocess.run(
            ["docker", "inspect", container_name, "--format", "{{json .Mounts}}"],
            check=True, text=True, capture_output=True,
        ).stdout
        try:
            mounts = json.loads(mounts_json) or []
        except json.JSONDecodeError:
            mounts = []
        for m in mounts:
            dest = m.get("Destination", "")
            src = m.get("Source", "")
            if dest.startswith("/var/lib/postgresql/data") and src:
                host_src = src
                break
    except subprocess.CalledProcessError:
        # Container not found. Treat the provided name as a clone subvolume name under ROOT_DATA_DIR.
        candidate = Path(root_data_dir) / container_name
        if candidate.exists():
            host_src = str(candidate)
        else:
            # Fall back to original error for clarity
            raise FileNotFoundError(f"Container not found and no matching subvolume: {container_name}")

    if not host_src:
        raise RuntimeError("Could not determine clone subvolume path from container or subvolume name")

    host_path = Path(host_src).resolve()
    root_path = Path(root_data_dir).resolve()
    if not str(host_path).startswith(str(root_path)):
        raise PermissionError(f"Refusing to delete a path outside ROOT_DATA_DIR. path={host_path} root={root_path}")

    if main_data_dir:
        expected_prefix = f"{main_data_dir}-clone-"
        if not host_path.name.startswith(expected_prefix):
            raise PermissionError(f"Target subvolume name does not match MAIN_DATA_DIR clone naming. name={host_path.name} expected_prefix={expected_prefix}")

    if not _is_btrfs_subvolume(host_path):
        if not host_path.exists():
            raise FileNotFoundError(f"Clone subvolume not found (already deleted?): {host_path}")
        # Include filesystem type for diagnostics
        fstype = ""
        try:
            fstype = subprocess.run(["findmnt", "-no", "FSTYPE", "-T", str(host_path)], text=True, capture_output=True, check=True).stdout.strip()
        except subprocess.CalledProcessError:
            pass
        if not fstype:
            try:
                fstype = subprocess.run(["stat", "-f", "-c", "%T", str(host_path)], text=True, capture_output=True, check=True).stdout.strip()
            except subprocess.CalledProcessError:
                fstype = "unknown"
        raise RuntimeError(f"Target path is not a btrfs subvolume: {host_path} (fstype={fstype})")

    # Find and remove ALL containers that mount this host_path
    removed_containers: List[str] = []
    try:
        ids_out = subprocess.run(["docker", "ps", "-aq"], check=True, text=True, capture_output=True).stdout
        container_ids = [line.strip() for line in ids_out.splitlines() if line.strip()]
    except subprocess.CalledProcessError:
        container_ids = []

    for cid in container_ids:
        try:
            fmt = "{{.Name}}\t{{json .Mounts}}"
            ins = subprocess.run(["docker", "inspect", "--format", fmt, cid], check=True, text=True, capture_output=True).stdout.strip()
            if not ins:
                continue
            name_raw, mounts_json2 = (ins.split("\t") + [""])[:2]
            cname = name_raw.lstrip('/')
            mounts2 = []
            try:
                mounts2 = json.loads(mounts_json2) or []
            except Exception:
                mounts2 = []
            match = False
            for m in mounts2:
                dest = m.get("Destination", "")
                src = m.get("Source", "")
                if dest.startswith("/var/lib/postgresql/data") and src:
                    try:
                        resolved = str(Path(src).resolve())
                    except Exception:
                        resolved = src
                    if resolved == str(host_path):
                        match = True
                        break
            if match:
                # stop and remove
                subprocess.run(["docker", "rm", "-f", cname], check=False)
                removed_containers.append(cname)
        except subprocess.CalledProcessError:
            continue

    # Delete subvolume (FileNotFoundError if a concurrent request already deleted it)
    delete_subvolume(host_path)

    return {
        "containers_removed": removed_containers,
        "subvolume_deleted": str(host_path),
    } 