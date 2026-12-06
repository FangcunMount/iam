"""Protect the original IAM rollback boundary across a gateway reload."""
from datetime import datetime
from hashlib import sha256
import json

FIRST = "first-reopen"
PEER = "first-reopen-two-site"
DISPATCH = "open-dispatch"
RESULT = "public-open"


def time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("reopen timestamps must include an offset")
    return parsed


def need(condition, detail):
    if not condition:
        raise ValueError(detail)


def read(directory, name):
    file = directory/(name+".json")
    need(file.is_file() and not file.is_symlink(), f"missing original {name}")
    raw = file.read_bytes()
    return json.loads(raw), sha256(raw).hexdigest()


def dispatched(directory):
    path = directory/(DISPATCH+".json")
    return path.exists() or path.is_symlink()


def make_marker(operation, verified_sha, observed):
    return {"operation":operation,"at":observed.isoformat(),"reopen_review_sha256":verified_sha}


def binding(directory, operation, target):
    review, review_sha = read(directory,"pre-reopen-verified")
    marker, marker_sha = read(directory,FIRST)
    sites, sites_sha = read(directory,PEER)
    need(review["operation"]==operation and review["target"]==target
         and review["mode"]=="candidate" and review["fixture"] is False
         and review["eligible_for_review_before_reopen"] is True, "candidate reopen review changed")
    need(marker["operation"]==operation and marker["reopen_review_sha256"]==review_sha,
         "first reopen marker does not bind the review")
    need(sites["operation"]==operation and sites["readbacks"].keys()=={"servera","serverd"},
         "two distinct reopen marker readbacks are required")
    for host, row in sites["readbacks"].items():
        need(row["operation"]==operation and row["host"]==host and row["mode"]=="read"
             and row["first_reopen_sha256"]==marker_sha and row["reopen_review_sha256"]==review_sha
             and row["fsynced"] is True and time(marker["at"]) <= time(row["at"]),
             "reopen marker readback differs from the protected originals")
    return {"operation":operation,"target":target,"first_reopen_sha256":marker_sha,
            "reopen_review_sha256":review_sha,"two_site_sha256":sites_sha}


def dispatch(directory, window, target, observed, record):
    details = binding(directory,window["operation"],target)
    need(time(window["opens_at"]) <= observed < time(window["closes_at"]),
         "candidate reopen outside production window")
    if dispatched(directory):
        previous, _ = read(directory,DISPATCH)
        need(all(previous[k]==value for k,value in details.items()),"reopen dispatch already binds different originals")
        return previous
    result = details | {"at":observed.isoformat()}
    record(DISPATCH,result)
    return result


def resume_path(directory):
    # Even a malformed or unreadable dispatch file rules out reverting to the
    # original. A fresh operator audit must resolve ambiguous public traffic.
    return "candidate" if dispatched(directory) else "original"
