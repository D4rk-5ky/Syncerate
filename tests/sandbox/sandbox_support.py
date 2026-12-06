"""Helpers for the Syncerate sandbox end-to-end tests.

The sandbox (see sandbox_env.sh) provides real ZFS pools, Sanoid/Syncoid and an
OpenSSH server on 127.0.0.1. These helpers create one isolated set of datasets
per test case, write a TOML configuration, run the real Syncerate CLI (Python
source or the PyInstaller executable) and collect its results.

Only datasets below the sandbox pools are ever created or destroyed.
"""

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass, field
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

SANDBOX_DIR = Path(os.environ.get("SYNCERATE_SANDBOX_DIR", "/var/tmp/syncerate-sandbox"))
SSH_DIR = SANDBOX_DIR / "ssh"
SSH_PORT = int(os.environ.get("SYNCERATE_SANDBOX_SSH_PORT", "2222"))
SRC_POOL = "syncerate_sbx_src"
DST_POOL = "syncerate_sbx_dst"
TINY_POOL = "syncerate_sbx_tiny"
SANDBOX_POOLS = (SRC_POOL, DST_POOL, TINY_POOL)
SANDBOX_USER = "syncerate-sbx"
SSH_HOST = "127.0.0.1"


def sandbox_ready() -> tuple[bool, str]:
    """Return whether the sandbox is usable, and why not."""
    if os.environ.get("SYNCERATE_SANDBOX") != "1":
        return False, "set SYNCERATE_SANDBOX=1 to run sandbox tests"
    if any(ch.isspace() for ch in str(SANDBOX_DIR)):
        return False, "SYNCERATE_SANDBOX_DIR must not contain whitespace (the project folder may)"
    if os.geteuid() != 0:
        return False, "sandbox tests must run as root"
    if not (SANDBOX_DIR / "READY").is_file():
        return False, f"sandbox not set up ({SANDBOX_DIR}); run tests/sandbox/sandbox_env.sh setup"
    for pool in SANDBOX_POOLS:
        if subprocess.run(["zpool", "list", pool], capture_output=True).returncode != 0:
            return False, f"sandbox pool {pool} is not available"
    return True, ""


def zfs(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["zfs", *args], capture_output=True, text=True, check=check)


def datasets_below(root: str, types: str = "filesystem") -> list[str]:
    result = zfs("list", "-H", "-o", "name", "-t", types, "-r", root, check=False)
    return [line for line in result.stdout.splitlines() if line] if result.returncode == 0 else []


def snapshots_of(dataset: str) -> list[str]:
    result = zfs("list", "-H", "-o", "name", "-t", "snapshot", "-r", dataset, check=False)
    return [line.split("@", 1)[1] for line in result.stdout.splitlines()
            if line.startswith(dataset + "@")] if result.returncode == 0 else []


def destroy_tree(root: str) -> None:
    """Destroy one sandbox dataset tree; fail loudly if it survives.

    Only datasets below a sandbox pool are accepted.
    """
    if root.split("/", 1)[0] not in SANDBOX_POOLS or "/" not in root:
        raise ValueError(f"refusing to destroy non-sandbox dataset {root}")
    if zfs("list", root, check=False).returncode != 0:
        return
    # zfs-fuse often refuses a recursive destroy of mounted datasets ("busy");
    # unmounting deepest-first first makes the destroy reliable.
    # zfs-fuse also releases mounts asynchronously, so retry for a few seconds.
    for _ in range(20):
        for dataset in sorted(datasets_below(root), reverse=True):
            zfs("unmount", "-f", dataset, check=False)
        zfs("destroy", "-r", "-f", root, check=False)
        if zfs("list", root, check=False).returncode != 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"could not destroy sandbox dataset {root}")


def mountpoint(dataset: str) -> Path:
    return Path(zfs("get", "-H", "-o", "value", "mountpoint", dataset).stdout.strip())


def tree_digest(dataset: str) -> dict[str, str]:
    """SHA-256 of every regular file below a dataset's mountpoint (relative paths)."""
    root = mountpoint(dataset)
    digests = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digests[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def resume_supported(pool: str) -> bool:
    result = subprocess.run(["zpool", "get", "-H", "-o", "value", "feature@extensible_dataset", pool],
                            capture_output=True, text=True)
    return result.returncode == 0 and result.stdout.strip() in ("enabled", "active")


def ssh_options(known_hosts: Optional[Path] = None, key: Optional[str] = "id_plain") -> str:
    """Syncoid options for the sandbox sshd (port, key, isolated known_hosts)."""
    parts = [f"--sshport {SSH_PORT}",
             f"--sshoption=UserKnownHostsFile={known_hosts or SSH_DIR / 'known_hosts'}"]
    if key:
        parts.insert(0, f"--sshkey {SSH_DIR / key}")
    return " ".join(parts)


def secret(name: str) -> str:
    return (SSH_DIR / name).read_text(encoding="utf-8").strip()


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    logs: dict[str, str] = field(default_factory=dict)
    mails: list[dict] = field(default_factory=list)

    @property
    def combined(self) -> str:
        return self.stdout + self.stderr + "".join(self.logs.values())

    def summary_value(self, label: str) -> Optional[str]:
        for line in self.stdout.splitlines():
            if f"{label} :" in line or f"{label}  :" in line or f"{label}:" in line:
                return line.split(":", 3)[-1].strip()
        return None


class Case:
    """One test's private datasets, configuration files and run helpers."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.results: list["RunResult"] = []
        self.src = f"{SRC_POOL}/{name}"
        self.dst = f"{DST_POOL}/{name}"
        self.tiny = f"{TINY_POOL}/{name}"
        self.dir = SANDBOX_DIR / "cases" / name
        self.config_dir = self.dir  # write_config(config_subdir=...) may move it
        self.cleanup()
        self.dir.mkdir(parents=True)
        (self.dir / "bin").mkdir()
        (self.dir / "logs").mkdir()
        zfs("create", self.src)
        zfs("create", self.dst)
        self._write_fake_mail()

    # ---- datasets -------------------------------------------------------
    def dataset(self, rel: str, megabytes: float = 1, *, files: int = 1) -> str:
        """Create SRC/<name>/<rel> (parents too) filled with random data."""
        name = f"{self.src}/{rel}"
        zfs("create", "-p", name)
        root = mountpoint(name)
        for index in range(files):
            (root / f"file{index}.bin").write_bytes(os.urandom(int(megabytes * 1024 * 1024 / files)))
        return name

    def add_data(self, dataset: str, megabytes: float, filename: str = "extra.bin") -> None:
        (mountpoint(dataset) / filename).write_bytes(os.urandom(int(megabytes * 1024 * 1024)))

    def cleanup(self) -> None:
        for root in (self.src, self.dst, self.tiny):
            if root.split("/", 1)[0] in SANDBOX_POOLS and "/" in root:
                destroy_tree(root)
        if self.dir.exists():
            shutil.rmtree(self.dir)

    # ---- configuration ----------------------------------------------------
    def _write_fake_mail(self) -> None:
        # A "#!<interpreter>" line cannot contain spaces, and the interpreter may
        # live in a folder that does (e.g. a venv inside "~/Source/3 - copy/").
        # A small /bin/sh launcher quotes the interpreter path instead.
        recorder = self.dir / "bin" / "mail_recorder.py"
        recorder.write_text(textwrap.dedent(f"""\
            import json, sys
            body = sys.stdin.read()
            with open({str(self.dir / 'mail.jsonl')!r}, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({{"argv": sys.argv[1:], "body": body}}) + "\\n")
            """), encoding="utf-8")
        mail = self.dir / "bin" / "mail"
        mail.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(recorder))} "$@"\n',
                        encoding="utf-8")
        mail.chmod(0o755)

    def write_lists(self, pairs: list[tuple[str, str]]) -> None:
        (self.config_dir / "src.list").write_text("\n".join(p[0] for p in pairs) + "\n", encoding="utf-8")
        (self.config_dir / "dst.list").write_text("\n".join(p[1] for p in pairs) + "\n", encoding="utf-8")

    def write_config(self, pairs: list[tuple[str, str]], *, syncoid: str = "syncoid SourceDataSet DestDataSet",
                     password: str = "No", mail: str = "No", runtime: str = "", mqtt: str = "",
                     ssh: str = "", system_action: str = "No", title: str = "",
                     config_subdir: str = "") -> Path:
        """Write lists and TOML (in ``config_subdir`` of the case directory if given)."""
        self.config_dir = self.dir / config_subdir if config_subdir else self.dir
        (self.config_dir / "logs").mkdir(parents=True, exist_ok=True)
        self.write_lists(pairs)
        toml = textwrap.dedent(f"""\
            [backup]
            BackupTitle = {json.dumps(title or f"Sandbox {self.name}")}
            [syncoid]
            SourceListPath = {json.dumps(str(self.config_dir / 'src.list'))}
            DestListPath = {json.dumps(str(self.config_dir / 'dst.list'))}
            SyncoidCommand = {json.dumps(syncoid)}
            [ssh]
            PassWord = {json.dumps(password)}
            {ssh}
            [mail]
            Mail = {json.dumps(mail)}
            [mqtt]
            {mqtt}
            [logging]
            DateTime = "%Y%m%d-%H%M%S-%f"
            LogDestination = {json.dumps(str(self.config_dir / 'logs'))}
            [runtime]
            SystemAction = {json.dumps(system_action)}
            BrokenPipeRetryWaitSeconds = 0
            {runtime}
            """)
        # Option blocks are inserted as plain lines; TOML ignores indentation,
        # but stripping keeps the generated file readable.
        toml = "\n".join(line.strip() for line in toml.splitlines()) + "\n"
        path = self.config_dir / "job.toml"
        path.write_text(toml, encoding="utf-8")
        return path

    # ---- running ----------------------------------------------------------
    def command(self, *args: str) -> list[str]:
        binary = os.environ.get("SYNCERATE_SANDBOX_BIN")
        entry = [binary] if binary else [sys.executable, str(PROJECT_ROOT / "Syncerate.py")]
        return [*entry, "--conf", str(self.config_dir / "job.toml"), *args]

    def environment(self, extra: Optional[dict] = None) -> dict:
        env = dict(os.environ)
        env["PATH"] = f"{self.dir / 'bin'}:{env.get('PATH', '/usr/sbin:/usr/bin:/sbin:/bin')}"
        env.pop("SSH_AUTH_SOCK", None)
        env.update(extra or {})
        return env

    def run(self, *args: str, timeout: int = 300, env: Optional[dict] = None) -> RunResult:
        before = set(self._log_files())
        proc = subprocess.run(self.command(*args), capture_output=True, text=True, errors="replace",
                              timeout=timeout, stdin=subprocess.DEVNULL, env=self.environment(env),
                              cwd=self.dir)
        return self._result(proc.returncode, proc.stdout, proc.stderr, before)

    def start(self, *args: str, env: Optional[dict] = None) -> subprocess.Popen:
        return subprocess.Popen(self.command(*args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace", stdin=subprocess.DEVNULL,
                                env=self.environment(env), cwd=self.dir)

    def finish(self, proc: subprocess.Popen, timeout: int = 300) -> RunResult:
        stdout, stderr = proc.communicate(timeout=timeout)
        return self._result(proc.returncode, stdout, stderr, set())

    def _log_files(self) -> list[Path]:
        return sorted((self.config_dir / "logs").glob("Syncerate-*"))

    def _result(self, code: int, stdout: str, stderr: str, before: set) -> RunResult:
        logs = {p.name: p.read_text(encoding="utf-8", errors="replace")
                for p in self._log_files() if p not in before}
        mails = []
        mail_log = self.dir / "mail.jsonl"
        if mail_log.exists():
            mails = [json.loads(line) for line in mail_log.read_text(encoding="utf-8").splitlines()]
            mail_log.unlink()
        result = RunResult(code, stdout, stderr, logs, mails)
        self.results.append(result)
        return result


def wait_for(predicate, timeout: float = 30, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def pkill(pattern: str) -> int:
    return subprocess.run(["pkill", "-TERM", "-f", pattern]).returncode


def ssh_transport_pids(dataset: str) -> list[int]:
    """PIDs of ssh client processes carrying a zfs receive for this dataset.

    Only processes whose executable name is exactly "ssh" are returned, never
    the "sh -c" pipeline wrapper, so killing them mimics a dropped connection.
    """
    listing = subprocess.run(["ps", "-eo", "pid=,comm=,args="], capture_output=True, text=True).stdout
    pids = []
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[1] == "ssh" and "zfs receive" in parts[2] and dataset in parts[2]:
            pids.append(int(parts[0]))
    return pids


def drop_ssh_transport(dataset: str) -> bool:
    """Terminate the ssh transport of an in-flight replication (simulated network drop)."""
    pids = ssh_transport_pids(dataset)
    for pid in pids:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
    return bool(pids)


def quoted(path: Path) -> str:
    return shlex.quote(str(path))
