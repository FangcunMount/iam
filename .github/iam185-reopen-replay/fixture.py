"""Exercise the real host runner and a private Nginx reload with synthetic inputs."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import reopen_commit

HERE = Path(__file__).resolve().parent
NAME = "iam185-reopen-isolated"
MARKER = "first-reopen.json"
REVIEW = "pre-reopen-verified.json"


def stamp(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(*args, **kwargs):
    return subprocess.check_output(args, timeout=15, **kwargs)


def original(root, name, data):
    path = root/name
    raw=(json.dumps(data,sort_keys=True)+"\n").encode()
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        __import__("os").fsync(handle.fileno())
    path.chmod(0o600)
    return sha256(raw).hexdigest()


def expect(root, file, seconds=22):
    cutoff=time.monotonic()+seconds
    while time.monotonic()<cutoff:
        path=root/file
        if path.is_file():
            return json.loads(path.read_bytes())
        time.sleep(0.1)
    raise TimeoutError(file)


def code():
    command=("docker", "exec", NAME, "wget", "-S", "-O", "/dev/null",
             "http://127.0.0.1:8080/probe")
    output=subprocess.run(command,stderr=subprocess.PIPE,stdout=subprocess.DEVNULL,timeout=5)
    for line in output.stderr.decode().splitlines():
        if "HTTP/1.1 " in line:
            return int(line.split()[1])
    raise RuntimeError("missing fixture HTTP status")


def exercise(root, lose):
    root.mkdir(mode=0o700)
    conf=root/"nginx.conf"
    conf.write_text("events {} http { server { listen 8080; location /probe { return 503; } } }\n")
    closed=root/"closed.conf"
    closed.write_bytes(conf.read_bytes())
    up=root/"open.conf"
    up.write_text("events {} http { server { listen 8080; location /probe { return 200; } } }\n")
    lock=root/"deploy.lock"
    lock.touch()
    stat=lock.stat()
    for file in ("host-session.py","reopen_commit.py","fixture_action.py"):
        shutil.copyfile(HERE/file,root/file)
        (root/file).chmod(0o600)
    window_start=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=1)
    end=window_start+timedelta(seconds=60)
    cutoff=window_start+timedelta(seconds=48)
    auto=window_start+timedelta(seconds=10)
    operation="isolated-reopen-"+("lost" if lose else "ok")
    base={"operation":operation,"opens_at":stamp(window_start),"closes_at":stamp(end)}
    candidate={"id":"fixture-candidate","image":"sha256:"+"1"*64,"started_at":stamp(window_start)}
    original(root,"window.json",base)
    review={"operation":operation,"target":candidate,"mode":"candidate","fixture":False,
            "eligible_for_review_before_reopen":True}
    review_sha=original(root,REVIEW,review)
    moment=datetime.now(timezone.utc)
    marker_sha=original(root,MARKER,reopen_commit.make_marker(operation,review_sha,moment))
    peer=root/"peer";peer.mkdir(mode=0o700)
    for file,digest in ((MARKER,marker_sha),(REVIEW,review_sha)):
        shutil.copyfile(root/file,peer/file)
        assert sha256((peer/file).read_bytes()).hexdigest()==digest
    protected={"operation":operation,"readbacks":{host:{"host":host,"operation":operation,"mode":"read",
               "fsynced":True,"at":datetime.now(timezone.utc).isoformat(),"first_reopen_sha256":marker_sha,
               "reopen_review_sha256":review_sha} for host in ("servera","serverd")}}
    original(root,"first-reopen-two-site.json",protected)
    original(root,"fixture.json",{"target":candidate,"container":NAME,"lose":lose})
    base_step={"opens_utc":stamp(window_start),"latest_start_utc":stamp(end),"phase":"recovery"}
    def step(mode):
        return base_step | {"argv":[sys.executable,"-B",str(root/"fixture_action.py"),mode,"@lock-fd:"+str(lock)]}
    plan={"operation":operation,"window_start_utc":stamp(window_start),"latest_forward_start_utc":stamp(cutoff),
          "window_end_utc":stamp(end),"auto_restore_utc":stamp(auto),"ddl_hold_required":False,
          "locks":{str(lock):[stat.st_dev,stat.st_ino]},"touched_by":["finish-open"],
          "actions":{"finish-open":step("finish-open"),"resume-auto":step("resume-auto")}}
    pin=original(root,"plan.json",plan)
    command=[sys.executable,"-I","-B",str(root/"host-session.py")]
    args=["docker","run","-d","--network","none","--name",NAME,"-v",f"{root}:/fixture:ro",
          "--entrypoint","nginx","nginx:1.28.0-alpine","-c","/fixture/nginx.conf","-g","daemon off;"]
    run(*args)
    runner=None
    try:
        for _ in range(20):
            try:
                if code()==503:
                    break
            except RuntimeError:
                time.sleep(0.2)
        else:
            raise AssertionError("fixture did not start closed")
        runner=subprocess.Popen([*command,"serve",str(root),pin],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        expect(root,"session.ready.json")
        with lock.open("rb") as attempted:
            try:
                fcntl.flock(attempted,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("host runner did not hold the original lock")
        run(*command,"request",str(root),pin,"finish-open")
        first=expect(root,"finish-open.finish.json")
        assert first["exit_code"]==(1 if lose else 0)
        if lose:
            final=expect(root,"resume-auto.finish.json")
            assert final["exit_code"]==0 and expect(root,"session.closed.json")["automatic"]
        else:
            run(*command,"request",str(root),pin,"close")
            expect(root,"session.closed.json")
        assert runner.wait(timeout=10)==0
        assert code()==200 and (root/"open-dispatch.json").exists()
        assert (root/"public-open.json").exists() and not (root/"original-restored.json").exists()
        with lock.open("rb") as released:
            fcntl.flock(released,fcntl.LOCK_EX|fcntl.LOCK_NB)
        print(json.dumps({"operation":operation,"http":200,"same_candidate":True,"automatic":lose,"lock_released":True}))
    finally:
        if runner and runner.poll() is None:
            runner.terminate()
            runner.wait(timeout=4)
        subprocess.run(["docker","rm","-f",NAME],check=True,capture_output=True,timeout=12)


with TemporaryDirectory(prefix="iam185-reopen-fixture-") as folder:
    directory=Path(folder).resolve()
    exercise(directory/"normal",False)
    exercise(directory/"lost",True)
