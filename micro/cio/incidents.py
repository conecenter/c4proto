# incident copy: snapshot + txg (+ c4dig) from a live prefix to c4inc/<prefix> on any cluster, for replay
# layout on target (ExtractTx works with C4REPLAY_TOPIC_PREFIX=c4inc/<prefix> as is):
#   def/c4inc/<prefix>.snapshots/<snapshot>
#   logs/<logs_bucket>/c4inc/<prefix>.txg/<from>-<to>
#   logs/<logs_bucket>/c4inc/<prefix>.dig/pod/<pod>/<file>
# all target paths are built only by inc_paths -- nothing outside c4inc can be written or removed

import json
import re
import subprocess
from datetime import datetime, timezone

from util import run, run_no_die, Popen, never, never_if, one, log, debug_args
from cluster import get_kubectl, s3init, get_pods_json, get_env_values_from_pods
from snapshots import with_kube_contexts, snapshot_prefix_resolve

INC_BUCKET = "c4inc"
LIVE_PREFIX_RE = r'[a-z]{2}-[a-z\d]+-[a-z]+-[a-z]+(\.\d)?'  # same as with_kube_contexts
SNAPSHOT_RE = r'[0-9a-f]{16}-.+'
TXG_RE = r'([0-9a-f]{16})-([0-9a-f]{16})'
DIG_RE = r'\d+\.(\d{8}-\d{6})\..+'


def inc_paths(prefix, logs_bucket):
    never_if(None if re.fullmatch(LIVE_PREFIX_RE, prefix) else f"bad prefix {prefix}")
    never_if(None if logs_bucket and "/" not in logs_bucket else f"bad logs bucket {logs_bucket}")
    return {
        "snapshots": f"def/{INC_BUCKET}/{prefix}.snapshots/",
        "txg": f"logs/{logs_bucket}/{INC_BUCKET}/{prefix}.txg/",
        "dig": f"logs/{logs_bucket}/{INC_BUCKET}/{prefix}.dig/",
    }


def parse_time(s): return datetime.fromisoformat(s.replace("Z", "+00:00"))


def mc_ls(mc, path, recursive=False, missing_ok=False):  # -> [(key relative to path, size, mtime)]
    args = (*mc, "ls", "--json", *(("--recursive",) if recursive else ()), path)
    res = subprocess.run(debug_args("running", args), text=True, capture_output=True)
    never_if(None if res.returncode == 0 or missing_ok else f"ls failed {path}: {res.stderr}")
    return [
        (it["key"], int(it["size"]), parse_time(it["lastModified"]))
        for line in res.stdout.splitlines() for it in [json.loads(line)] if it.get("type") == "file"
    ] if res.returncode == 0 else []


def mc_copy(fr_mc, fr_path, to_mc, to_path, size, try_count=3):
    # streams through the runner (txg groups are up to ~1GB, do not load into memory)
    never_if("bad copy" if try_count <= 0 else None)
    with Popen((*fr_mc, "cat", fr_path), stdout=subprocess.PIPE) as src:
        run((*to_mc, "pipe", to_path), stdin=src.stdout)
        src.stdout.close()
    if src.returncode != 0 or [s for _, s, _ in mc_ls(to_mc, to_path, missing_ok=True)] != [size]:
        mc_copy(fr_mc, fr_path, to_mc, to_path, size, try_count - 1)


def copy_missing(fr_mc, fr_dir, items, to_mc, to_dir):
    has = {k: s for k, s, _ in mc_ls(to_mc, to_dir, recursive=True, missing_ok=True)}
    for key, size, _ in items:
        if has.get(key) == size: log(f"exists {to_dir}{key}")
        else: mc_copy(fr_mc, f"{fr_dir}{key}", to_mc, f"{to_dir}{key}", size)


def env_value(kc, key, explicit):
    return explicit or one(*get_env_values_from_pods(key, get_pods_json(kc, ())))


def select_snapshot(snapshots, start_time, explicit):
    names = sorted(
        k for k, _, m in snapshots if re.fullmatch(SNAPSHOT_RE, k) and (k == explicit if explicit else m <= start_time)
    )
    return names[-1] if names else never(f"no snapshot {explicit or f'before {start_time}'}")


def select_until(groups, end_time, explicit):
    # group is saved <= ~1min after its last tx, so first group saved after end_time covers end_time;
    # ExtractTx takes offset < until, so the very last tx of that group is excluded -- fine for approx window
    if explicit: return explicit if re.fullmatch(r'[0-9a-f]{16}', explicit) else never(f"bad until {explicit}")
    ends = sorted(to_n for (_, to_n), _, m in groups if m >= end_time)
    return ends[0] if ends else max(to_n for (_, to_n), _, _ in groups)


def incident_copy(deploy_context, opt):
    # opt: from: {app|prefix, kube_context(s), logs_bucket?, dig_bucket?}, to: {kube_context, logs_bucket?},
    #   start_time, end_time: incident window, iso with tz, e.g. "2026-11-30T12:00:00+02:00";
    #   snapshot?: snapshot name instead of last before start_time;
    #   until_offset?: hex offset instead of one derived from end_time (= C4REPLAY_UNTIL);
    #   dig_pods?: pod name prefix to copy c4dig files of, within the window
    fr_kube_context, prefix = snapshot_prefix_resolve(with_kube_contexts(deploy_context, opt["from"]))
    fr_kc = get_kubectl(fr_kube_context)
    to_kube_context = opt["to"]["kube_context"]
    to_kc = get_kubectl(to_kube_context)
    fr_mc, to_mc = s3init(fr_kc), s3init(to_kc)
    fr_logs_bucket = env_value(fr_kc, "C4S3_LOGS_BUCKET", opt["from"].get("logs_bucket"))
    to = inc_paths(prefix, env_value(to_kc, "C4S3_LOGS_BUCKET", opt["to"].get("logs_bucket")))
    start_time, end_time = parse_time(opt["start_time"]), parse_time(opt["end_time"])
    never_if("start_time > end_time" if start_time > end_time else None)
    #
    fr_snapshots_dir = f"def/{prefix}.snapshots/"
    snapshots = mc_ls(fr_mc, fr_snapshots_dir)
    snapshot = select_snapshot(snapshots, start_time, opt.get("snapshot"))
    snapshot_n = snapshot.split("-")[0]
    #
    fr_txg_dir = f"logs/{fr_logs_bucket}/{prefix}.txg/"
    groups = [
        (m.groups(), (k, s, tm)) for k, s, tm in mc_ls(fr_mc, fr_txg_dir) for m in [re.fullmatch(TXG_RE, k)] if m
    ]
    until = select_until([(g, s, tm) for g, (_, s, tm) in groups], end_time, opt.get("until_offset"))
    need_groups = [it for (from_n, to_n), it in groups if snapshot_n < to_n and from_n < until]  # as in ExtractTx
    never_if(None if need_groups else "no txg for range (purged?)")
    never_if(None if min(g[0] for g, _ in groups) <= snapshot_n else "txg starts after snapshot (purged?)")
    #
    run_no_die((*to_mc, "mb", f"def/{INC_BUCKET}"))
    copy_missing(fr_mc, fr_snapshots_dir, [it for it in snapshots if it[0] == snapshot], to_mc, to["snapshots"])
    copy_missing(fr_mc, fr_txg_dir, need_groups, to_mc, to["txg"])
    #
    dig_pods = opt.get("dig_pods")
    if dig_pods:
        fr_dig_bucket = env_value(fr_kc, "C4DIG_BUCKET", opt["from"].get("dig_bucket"))
        fr_dig_dir = f"logs/{fr_dig_bucket}/pod/"
        in_window = lambda k: (
            k.startswith(dig_pods) and
            (m := re.fullmatch(DIG_RE, k.split("/")[-1])) and
            start_time <= datetime.strptime(m[1], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc) <= end_time
        )
        dig_items = [it for it in mc_ls(fr_mc, fr_dig_dir, recursive=True) if in_window(it[0])]
        copy_missing(fr_mc, fr_dig_dir, dig_items, to_mc, f'{to["dig"]}pod/')
    #
    print(json.dumps({
        "C4REPLAY_KUBE_CONTEXT": to_kube_context, "C4REPLAY_TOPIC_PREFIX": f"{INC_BUCKET}/{prefix}",
        "C4REPLAY_SNAPSHOT": snapshot, "C4REPLAY_UNTIL": until,
    }, indent=2))


def incident_purge(opt):
    # opt: kube_context, prefix, logs_bucket?, older_than?: mc duration like "30d"
    kc = get_kubectl(opt["kube_context"])
    mc = s3init(kc)
    paths = inc_paths(opt["prefix"], env_value(kc, "C4S3_LOGS_BUCKET", opt.get("logs_bucket")))
    age = ("--older-than", opt["older_than"]) if opt.get("older_than") else ()
    for path in paths.values():
        run_no_die((*mc, "rm", "--recursive", "--force", *age, path))
