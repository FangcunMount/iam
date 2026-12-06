from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import reopen_commit

root=Path(__file__).resolve().parent
mode, descriptor=sys.argv[1:]
assert os.path.samestat(os.fstat(int(descriptor)),(root/"deploy.lock").stat())
settings=json.loads((root/"fixture.json").read_bytes())
window=json.loads((root/"window.json").read_bytes())


def record(name,row):
    target=root/(name+".json")
    with target.open("x") as out:
        json.dump(row,out)
        out.flush()
        os.fsync(out.fileno())
    target.chmod(0o600)
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def reload_http(source):
    conf=root/"nginx.conf.tmp"
    conf.write_bytes((root/source).read_bytes())
    conf.replace(root/"nginx.conf")
    subprocess.run(["docker","exec",settings["container"],"nginx","-c","/fixture/nginx.conf","-s","reload"],
                   check=True,capture_output=True,timeout=8)


if mode=="resume-auto" and reopen_commit.resume_path(root)=="original":
    reload_http("closed.conf")
    record("original-restored",{"operation":window["operation"]})
else:
    record_seen=reopen_commit.dispatch(root,window,settings["target"],datetime.now(timezone.utc),record)
    reload_http("open.conf")
    if mode=="finish-open" and settings["lose"]:
        raise RuntimeError("fixture lost the first reload response")
    for _ in range(16):
        receipt=subprocess.run(["docker","exec",settings["container"],"wget","-O","/dev/null",
                                "http://127.0.0.1:8080/probe"],capture_output=True,timeout=4)
        if receipt.returncode==0:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("candidate did not answer after fixture reload")
    record("public-open",{"operation":window["operation"],"target":record_seen["target"]})
