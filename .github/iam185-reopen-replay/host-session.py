"""Run approved host commands under existing locks, with receipts independent of SSH."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

# The coordinator's ServerC transport timeout. Checked again under the host request guard.
RENAME_TRANSPORT_SECONDS = 27


def now():
    return datetime.now(timezone.utc).isoformat()


def parse_utc(value):
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise ValueError("expected a whole second in UTC")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def validate_windows(spec):
    start, cutoff, end = (
        parse_utc(spec[key])
        for key in ("window_start_utc", "latest_forward_start_utc", "window_end_utc")
    )
    if not start < cutoff < end:
        raise ValueError("production and recovery boundaries are out of order")
    if spec.get("ddl_hold_required") and not cutoff <= parse_utc(spec["auto_restore_utc"]) < end:
        raise ValueError("automatic recovery time precedes the forward cutoff or exceeds the approved window")
    for step in spec["actions"].values():
        phase = step["phase"]
        opens = parse_utc(step["opens_utc"])
        closes = parse_utc(step["latest_start_utc"])
        limit = cutoff if phase == "forward" else end
        if phase not in {"forward", "recovery"} or not start <= opens < closes <= limit:
            raise ValueError("action window exceeds its approved phase")


def inside_window(step):
    stamp = datetime.now(timezone.utc)
    return parse_utc(step["opens_utc"]) <= stamp < parse_utc(step["latest_start_utc"])


def identity(path):
    info = path.stat()
    return (info.st_dev, info.st_ino)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receipt(path, data):
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode()
    temporary = path.with_name("." + path.name + "." + str(os.getpid()))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.link(temporary, path)
    finally:
        temporary.unlink()
    sync_directory(path.parent)


def private(path, directory=False):
    info = path.lstat()
    assert path == path.resolve() and info.st_uid == os.geteuid()
    assert (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
    assert stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600)
    return path


def digest(path):
    with path.open("rb") as source:
        return sha256(source.read()).hexdigest()


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_start(pid):
    return (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]


def acquire(path, expected, resources):
    assert path == path.resolve()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    resources.callback(os.close, fd)
    info = os.fstat(fd)
    assert stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == tuple(
        expected
    ) == identity(path)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert identity(path) == tuple(expected)
    return fd


def execute(root, action, spec, locks, step=None):
    assert all(identity(Path(p)) == tuple(meta) for p, meta in spec["locks"].items())
    step = step or spec["actions"][action]
    mapping = dict(zip(sorted(spec["locks"]), locks))
    inherited = {
        mapping[arg[9:]] for arg in step["argv"] if arg.startswith("@lock-fd:")
    }
    argv = [
        str(mapping[arg[9:]]) if arg.startswith("@lock-fd:") else arg
        for arg in step["argv"]
    ]
    assert argv and argv[0].startswith("/")
    stdin = step.get("stdin")
    done = root / (action + ".finish.json")

    def refuse_expired():
        receipt(
            done,
            dict(
                operation=spec["operation"],
                action=action,
                at=now(),
                status="outside_approved_action_window",
                executed=False,
                exit_code=None,
            ),
        )

    if not inside_window(step):
        refuse_expired()
        return
    with ExitStack() as stack:
        stream = None
        if stdin:
            assert re.fullmatch(r"[a-zA-Z0-9_.-]{1,120}", stdin["name"])
            binding = private(root / stdin["name"])
            stream = stack.enter_context(binding.open("rb"))
            assert sha256(stream.read()).hexdigest() == stdin["sha256"]
            stream.seek(0)
        if not inside_window(step):
            refuse_expired()
            return
        started = root / (action + ".start.json")
        receipt(
            started,
            dict(
                operation=spec["operation"],
                action=action,
                at=now(),
                runner_pid=os.getpid(),
                argv_sha256=sha256(
                    json.dumps(argv, separators=(",", ":")).encode()
                ).hexdigest(),
            ),
        )
        outpath = root / (action + ".stdout")
        errpath = root / (action + ".stderr")
        with outpath.open("xb") as out, errpath.open("xb") as err:
            if not inside_window(step):
                refuse_expired()
                return
            child = subprocess.Popen(
                argv,
                stdin=stream or subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("DOCKER_")
                },
                pass_fds=tuple(sorted(inherited)),
                cwd=root,
            )
            receipt(root / (action + ".pid.json"), dict(pid=child.pid, at=now()))
            code = child.wait()
            for handle in (out, err):
                handle.flush()
                os.fsync(handle.fileno())
        assert all(
            identity(Path(p)) == tuple(meta) for p, meta in spec["locks"].items()
        )
        receipt(
            done,
            dict(
                operation=spec["operation"],
                action=action,
                at=now(),
                exit_code=code,
                executed=True,
                stdout_sha256=digest(outpath),
                stderr_sha256=digest(errpath),
            ),
        )


RECOVERY_ACTIONS = frozenset(("resume", "resume-auto", "resume-retry", "close"))
HOLD = "ddl-recovery-hold.json"
RELEASE = "ddl-recovery-release.json"
RECOVERY_ID = r"[0-9]{8}t[0-9]{6}z"
RENEWED_ACTION = re.compile(rf"resume-recovery-({RECOVERY_ID})(?:-retry)?")


@contextmanager
def request_guard(root):
    guard = os.open(root / ".request.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield
    finally:
        os.close(guard)


def file_record(path):
    if not path.exists() and not path.is_symlink():
        return None
    return json.loads(private(path).read_bytes())


def hold_active(root):
    return file_record(root / HOLD) is not None and file_record(root / RELEASE) is None


def check_session(root, spec, plan_sha):
    assert not (root / "session.closed.json").exists()
    ready = json.loads(private(root / "session.ready.json").read_bytes())
    assert (ready["operation"], ready["plan_sha256"]) == (spec["operation"], plan_sha)
    assert (ready["boot_id"] == boot_id()
            and process_start(ready["pid"]) == ready["process_start"]), "host runner is not live"


def successful(root, action):
    done = file_record(root / (action + ".finish.json"))
    return bool(done and done.get("executed") is True and done.get("exit_code") == 0)


def resumed(root):
    if any(successful(root, name) for name in ("resume", "resume-retry")):
        return True
    return any(successful(root, path.name.removesuffix(".finish.json"))
               for path in root.glob("resume-recovery-*.finish.json")
               if RENEWED_ACTION.fullmatch(path.name.removesuffix(".finish.json")))


def renewal_path(root, recovery_id):
    assert re.fullmatch(RECOVERY_ID, recovery_id)
    return root / f"ddl-recovery-renewal-{recovery_id}.json"


def resolve_action(root, spec, action):
    match = RENEWED_ACTION.fullmatch(action)
    if match is None:
        return spec["actions"].get(action)
    renewal = file_record(renewal_path(root, match[1]))
    assert renewal is not None and renewal["operation"] == spec["operation"], "renewal receipt missing"
    assert not resumed(root), "reviewed recovery already succeeded"
    base = "resume-retry" if action.endswith("-retry") else "resume"
    if base == "resume-retry":
        previous = file_record(root / (action.removesuffix("-retry") + ".finish.json"))
        assert previous and not successful(root, action.removesuffix("-retry")), "initial renewed resume has no failed receipt"
    return dict(spec["actions"][base], opens_utc=renewal["opens_utc"], latest_start_utc=renewal["expires_utc"])


def renew(root, spec, payload, binding):
    required = {"recovery_id", "hold_sha256", "authorization_sha256", "decision_sha256", "outcome_sha256",
                "outcome", "opens_utc", "expires_utc"}
    assert set(payload) == required
    assert all(re.fullmatch(r"[a-f0-9]{64}", payload[name])
               for name in ("hold_sha256", "authorization_sha256", "decision_sha256", "outcome_sha256"))
    assert payload["outcome"] in ("original-verified", "history-ready-for-independent-review")
    path = renewal_path(root, payload["recovery_id"])
    assert payload["hold_sha256"] == digest(root / HOLD), "hold digest mismatch"
    opening = parse_utc(payload["opens_utc"])
    closing = parse_utc(payload["expires_utc"])
    stamp = datetime.now(timezone.utc)
    assert parse_utc(spec["window_end_utc"]) <= opening <= stamp < closing, "outside the separately approved recovery window"
    expected = binding | payload
    existing = file_record(path)
    if existing:
        assert {key: existing[key] for key in expected} == expected, "existing renewal differs"
    else:
        assert not resumed(root), "reviewed recovery already succeeded"
        for earlier in root.glob("ddl-recovery-renewal-*.json"):
            assert parse_utc(file_record(earlier)["expires_utc"]) <= opening, "renewal overlaps a prior recovery window"
        receipt(path, expected | {"at": now()})
    return path


def atomic_command(root, spec, plan_sha, mode):
    assert spec.get("ddl_hold_required") is True
    binding = dict(operation=spec["operation"], plan_sha256=plan_sha)
    armed = file_record(root / HOLD)
    release = file_record(root / RELEASE)
    forward_cutoff = parse_utc(spec["latest_forward_start_utc"])
    if mode == "status-ddl":
        print(json.dumps({"hold": armed, "release": release,
                          "hold_sha256": digest(root / HOLD) if armed else None,
                          "dispatch_time_remaining": datetime.now(timezone.utc) < forward_cutoff}))
        return
    payload = json.load(sys.stdin)
    if mode == "renew-ddl":
        assert armed is not None, "no durable hold to renew"
        print(renew(root, spec, payload, binding).read_text(), end="")
        return
    assert datetime.now(timezone.utc) < parse_utc(spec["window_end_utc"]), "approved recovery window ended"
    if mode == "arm-ddl":
        assert datetime.now(timezone.utc) < forward_cutoff, "forward cutoff reached"
        assert set(payload) == {"window_sha256", "approval_sha256", "approval_expires_utc"}
        expires = datetime.fromisoformat(payload["approval_expires_utc"])
        assert expires.utcoffset() is not None and expires <= forward_cutoff, "approval exceeds the forward cutoff"
        approved = {key: payload[key] for key in ("window_sha256", "approval_sha256")}
        assert all(re.fullmatch(r"[a-f0-9]{64}", value) for value in approved.values())
        assert not release, "existing hold has already been released"
        expected = binding | approved
        if armed:
            assert {key: armed[key] for key in expected} == expected, "existing hold differs"
        else:
            assert all(successful(root, action) for action in spec["touched_by"]), "stopped host actions not proven"
            assert not any((root / (action + suffix)).exists()
                           for action in RECOVERY_ACTIONS for suffix in (".request.json", ".start.json", ".finish.json")), \
                "recovery already requested or started"
            assert expires - datetime.now(timezone.utc) >= timedelta(seconds=RENAME_TRANSPORT_SECONDS), \
                "less than 27 seconds remain for the ServerC call"
            receipt(root / HOLD, expected | {"at": now()})
    else:
        assert armed is not None, "no durable hold to release"
        assert set(payload) == {"hold_sha256", "decision_sha256", "outcome_sha256", "outcome"}
        assert all(re.fullmatch(r"[a-f0-9]{64}", payload[key])
                   for key in ("hold_sha256", "decision_sha256", "outcome_sha256"))
        assert payload["hold_sha256"] == digest(root / HOLD), "hold digest mismatch"
        assert payload["outcome"] in ("original-verified", "history-ready-for-independent-review")
        expected = binding | payload
        if release:
            assert {key: release[key] for key in expected} == expected, "existing release differs"
        else:
            receipt(root / RELEASE, expected | {"at": now()})
    path = root / (HOLD if mode == "arm-ddl" else RELEASE)
    print(path.read_text(), end="")


def serve(root, spec, plan_sha):
    with ExitStack() as scope:
        locks = tuple(
            acquire(Path(p), meta, scope) for p, meta in sorted(spec["locks"].items())
        )
        receipt(
            root / "session.ready.json",
            dict(
                operation=spec["operation"],
                pid=os.getpid(),
                at=now(),
                plan_sha256=plan_sha,
                locks=spec["locks"],
                boot_id=boot_id(),
                process_start=process_start(os.getpid()),
                descriptors=dict(zip(sorted(spec["locks"]), locks)),
            ),
        )
        seen = set()
        while True:
            with request_guard(root):
                for request in sorted(root.glob("*.request.json")):
                    action = request.name.removesuffix(".request.json")
                    held = action in RECOVERY_ACTIONS and hold_active(root)
                    if action in seen or (held and not (action == "close" and resumed(root))):
                        continue
                    assert json.loads(private(request).read_bytes()) == dict(
                        operation=spec["operation"], plan_sha256=plan_sha
                    )
                    if action == "close":
                        if file_record(root / HOLD) is not None:
                            assert resumed(root), "reviewed recovery incomplete"
                        assert not any(
                            p.name.removesuffix(".request.json") not in seen | {"close"}
                            for p in root.glob("*.request.json")
                        )
                        receipt(
                            root / "session.closed.json",
                            dict(
                                operation=spec["operation"], at=now(), actions=sorted(seen)
                            ),
                        )
                        return
                    if action == "resume-auto" and file_record(root / HOLD) is not None:
                        raise RuntimeError("armed operations require manual recovery")
                    step = resolve_action(root, spec, action)
                    if step is None:
                        raise RuntimeError("action outside the approved plan")
                    execute(root, action, spec, locks, step)
                    seen.add(action)
                if (file_record(root / HOLD) is None
                        and datetime.now(timezone.utc) >= parse_utc(spec["auto_restore_utc"])):
                    touched = any((root / (step + ".start.json")).exists() for step in spec["touched_by"])
                    if touched and not any(successful(root, step) for step in RECOVERY_ACTIONS - {"close"}) and "resume-auto" not in seen:
                        execute(root, "resume-auto", spec, locks)
                        seen.add("resume-auto")
                    if not touched or any(successful(root, step) for step in RECOVERY_ACTIONS - {"close"}):
                        receipt(root / "session.closed.json", dict(operation=spec["operation"], at=now(),
                                actions=sorted(seen), automatic=True))
                        return
            time.sleep(0.2)


def main():
    if not __debug__:
        raise SystemExit("verification must run without Python optimization")
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("serve", "request", "arm-ddl", "status-ddl", "release-ddl", "renew-ddl"))
    parser.add_argument("directory", type=Path)
    parser.add_argument("plan_sha256")
    parser.add_argument("action", nargs="?")
    args = parser.parse_args()
    assert re.fullmatch(r"[a-f0-9]{64}", args.plan_sha256)
    root = private(args.directory, directory=True)
    plan = private(root / "plan.json")
    plan_raw = plan.read_bytes()
    assert sha256(plan_raw).hexdigest() == args.plan_sha256
    spec = json.loads(plan_raw)
    assert (
        re.fullmatch(r"[a-z0-9-]{6,80}", spec["operation"])
        and spec["locks"]
        and spec["actions"]
    )
    assert all(
        re.fullmatch(r"[a-z0-9-]{1,60}", name) and name != "close"
        for name in spec["actions"]
    )
    validate_windows(spec)
    if args.mode == "serve":
        assert args.action is None
        serve(root, spec, args.plan_sha256)
        return
    with request_guard(root):
        check_session(root, spec, args.plan_sha256)
        if args.mode != "request":
            assert args.action is None
            atomic_command(root, spec, args.plan_sha256, args.mode)
            return
        assert args.action is not None
        held = args.action in RECOVERY_ACTIONS and hold_active(root)
        assert not held or (args.action == "close" and resumed(root)), "unresolved DDL hold"
        step = None if args.action == "close" else resolve_action(root, spec, args.action)
        assert args.action == "close" or step is not None, "action outside the approved plan"
        if args.action == "resume-auto" and file_record(root / HOLD) is not None:
            raise SystemExit("armed operations require manual recovery")
        if args.action == "close" and file_record(root / HOLD) is not None:
            assert resumed(root), "reviewed recovery incomplete"
        assert all(
            (root / r.name.replace(".request.json", ".finish.json")).exists()
            for r in root.glob("*.request.json")
        ), "previous command result remains open"
        if step is not None and not inside_window(step):
            raise SystemExit("outside the approved action window")
        receipt(
            root / (args.action + ".request.json"),
            dict(operation=spec["operation"], plan_sha256=args.plan_sha256),
        )


if __name__ == "__main__":
    main()
