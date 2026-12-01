
from time import sleep, time
from tempfile import TemporaryDirectory
from json import dumps, loads
from pathlib import Path
from functools import reduce
from queue import Queue
from logging import info, debug
from os import kill
from signal import SIGTERM
from subprocess import run as sp_run, PIPE
from socket import create_connection
import re
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
from contextlib import closing

from threads import TaskQ, daemon
from cio_client import post_steps, task_kv, log_addr, kafka_addr, ev_topic
import snapshots as sn, incidents as inc, cluster as cl, git, kube_reporter as kr, distribution
from cio_preproc import arg_substitute
from util import run, list_dir, Popen, changing_text, one, read_text, never_if, \
    path_exists, read_json, never, repeat, decode, run_no_die, debug_args, run_text_out, log, \
    http_exchange, http_check
from cmd import get_cmd
from allure import allure_generate

def need_dir(d):
    Path(d).mkdir(parents=True, exist_ok=True)
    return d


def app_prep_start(q, env, app, app_dir, up_path):
    changing_text(lock_path(up_path), "")
    q.submit(*task_kv(f'prep {up_path}'))(get_cmd(app_prep, env, app, app_dir, up_path))

def app_prep(env, app, app_dir, up_path):
    tmp_life = TemporaryDirectory()
    kube_conf = f'{tmp_life.name}/config'
    run(("cp", env["C4KUBECONFIG"], kube_conf)) # normal user will not be able to create remote /c4conf-... dir
    kc = cl.get_kubectl(env["C4DEPLOY_CONTEXT"])
    image = loads((Path(app_dir)/"gitlab-ci-generated.yml").read_bytes())[".handler"]["image"]
    name = f'cb-w1-{sha256(image.encode()).hexdigest()[:8]}'
    cont_security = { "allowPrivilegeEscalation": False }
    container = { "name": "main", "image": image, "command": ["sleep","infinity"], "securityContext": cont_security }
    pod_security = { "runAsUser": 1979, "runAsGroup": 1979, "fsGroup": 1979, "runAsNonRoot": True } # need same user, at least for git; tar saves it
    spec = { "containers": [container], "imagePullSecrets": [{ "name": "c4pull" }], "securityContext": pod_security }
    pod = { "apiVersion": "v1", "kind": "Pod", "metadata": { "name": name }, "spec": spec }
    run((*kc, "apply", "-f-"), input=dumps(pod, sort_keys=True).encode())
    run((*kc, "wait", "--for", "condition=ready", "--timeout", "30s", f'pod/{name}'))
    Path(up_path).write_bytes(b'')
    tar = run(("tar", "-czf-", app_dir, kube_conf, up_path), capture_output=True).stdout
    run((*kc, "exec", "-i", name, "--", "tar", "-xzf-"), input=tar)
    args = ("--context", app_dir, "--c4env", app, "--state", "main", "--info-out", up_path)
    run((*kc, "exec", name, "--", "env", f"KUBECONFIG={kube_conf}", "c4ci_prep", *args))
    Path(up_path).write_bytes(run((*kc, "exec", name, "--", "cat", up_path), capture_output=True).stdout)
    run((*kc, "exec", name, "--", "rm", "-r", app_dir, kube_conf, up_path))
    Path(lock_path(up_path)).unlink()


def app_up(it):
    prune_list = [f"--prune-whitelist={v}" for v in (
        "/v1/Service", "apps/v1/Deployment", "apps/v1/StatefulSet", "networking.k8s.io/v1/Ingress"
    )]
    cmd = (*cl.get_kubectl(it["kube-context"]), "apply", "--prune", *prune_list, "-l", f'c4env={it["c4env"]}', "-f-")
    man_str = "\n".join(dumps(v) for v in it["manifests"])
    print(man_str)
    run(cmd, text=True, input=man_str)


def lock_path(path): return f"{path}.proc"


def app_cold_start(q, env, conf_from, snapshot_from):
    q.submit(*task_kv(f'cold {conf_from}'))(get_cmd(app_cold_start_blocking, env, conf_from, snapshot_from))


def app_cold_start_blocking(env, conf_from, snapshot_from):
    repeat(lambda: (debug("..."), sleep(1)) if path_exists(lock_path(conf_from)) else True, (True,))
    it = read_json(conf_from)
    if snapshot_from is not None:
        never_if(f'bad ctx {it["kube-context"]} {it["c4env"]}' if it["kube-context"] != env["C4DEPLOY_CONTEXT"] else None)
        pod_templates = [man["spec"]["template"] for man in it["manifests"] if man["kind"] == "Deployment"]
        install_prefix = one(*sn.get_prefixes_from_pods(pod_templates))
        sn.snapshot_copy(env, kafka_addr(0), snapshot_from, {"prefix": install_prefix})
    app_up(it)


def wait_no_app(kube_context, app):
    repeat(lambda: sleep(2) if len(sn.get_app_pods(cl.get_kubectl(kube_context), app)) > 0 else True, (True,))


def app_stop_start(kube_context, app):
    return Popen((*cl.get_kubectl(kube_context), "delete", "service,deploy,statefulset,ingress", "-l", f'c4env={app}'))


def app_substitute(fr, sub, to): changing_text(to, reduce(lambda t, s: t.replace(*s), sub, read_text(fr)))


def rsync_local(fr, to): run(("rsync", "-acr", fr+"/", need_dir(to)+"/"))


def distribution_run_outer(groups, tasks, try_count, check_task, dir_te, command_te):
    task_q = TaskQ(Queue(), log_addr())
    def do_start(group, task):
        arg = {"group": group, "task": task}
        task_q.submit(group, task, min_exec_time=2)(arg_substitute(arg, command_te), cwd=arg_substitute(arg, dir_te))
    def do_get():
        m = task_q.get()
        return m.ok, m.key, m.value
    distribution.distribution_run(groups, tasks, try_count, check_task, do_start, do_get)


def kafka_client_serve(deploy_context, port_offset, conf):
    life = TemporaryDirectory()
    kc = cl.get_kubectl(deploy_context)
    handlers = {
        "is": lambda path, k, v: [("L",k,v)],
        "is_content_of": lambda path, k, v: [("L",k,decode(cl.get_secret_part(kc,v)))],
        "is_path_of": lambda path, k, v: [("L",k,path),("F",path,cl.get_secret_part(kc,v))]
    }
    todo = [r for i, (k, mode, v) in enumerate(conf) for r in handlers[mode](f"{life.name}/{i}",k,v)]
    for c, k, v in todo: c == "F" and Path(k).write_bytes(v)
    conf_path = f"{life.name}/kafka.conf"
    changing_text(conf_path, "".join(f"{k}={v}\n" for c, k, v in todo if c == "L"))
    cp = "/c4/c4lib/*"
    src_path = str(Path(__file__).parent/"kafka.java")
    run(("java", "--source", "25", "-cp", cp, src_path, str(kafka_addr(port_offset)[-1]), conf_path))


def purge(env, prefix, clients):
    kube_context = env["C4DEPLOY_CONTEXT"]
    kc = cl.get_kubectl(kube_context)
    cl.wait_no_active_prefix(kc, prefix)
    mc = cl.s3init(kc)
    def ls(tp):
        bucket = cl.s3path(f"{prefix}{tp}")
        proc = sp_run(debug_args("",(*mc, "ls", "--json", bucket)), check=False, text=True, capture_output=True)
        return [f'{bucket}/{loads(line)["key"]}' for line in proc.stdout.splitlines()] if proc.returncode == 0 else []
    to_rm = (*ls(".snapshots"), *ls(".txr"))
    if to_rm: run_no_die((*mc, "rm", *to_rm))
    for cl_id in clients:
        with create_connection(kafka_addr(cl_id)) as sock:
            exchange = cl.sock_exchange_init(sock)
            info(exchange(f'DELETE {prefix}.inbox'.encode(), "EXISTED"))
    never_if(ls(".snapshots"))
    for tp in (".snapshots", ".txr"): run_no_die((*mc, "rb", cl.s3path(f"{prefix}{tp}")))  # no --force: keeps non-empty


def wait_processes(processes):
    for proc in processes:
        proc.wait()
        hint = f"finished with {proc.returncode}"
        log(hint) if proc.returncode == 0 else debug_args(hint, proc.args)

def kube_report_serve(d, subdir_pf):
    life = TemporaryDirectory()
    wait_processes([Popen(
        get_cmd(kube_report_make, kube_context, f"{life.name}/{kube_context}.pods.txt")
    ) for kube_context in cl.get_all_contexts()])
    git.git_pull(d)
    rsync_local(life.name, f"{d}/{subdir_pf}")
    git.git_save_changed(d)
    sleep(30)


def kube_report_make(kube_context, out_path):
    changing_text(out_path, kr.get_cluster_report(cl.get_pods_json(cl.get_kubectl(kube_context), ())))


def local_kill_serve():
    stats = [f"{p}/status" for p in list_dir("/proc") if p.split("/")[-1].isdigit()]
    def path_text_contains_no_die(p, substr):
        try: return path_exists(p) and substr in read_text(p)
        except FileNotFoundError: return False
    to_kill = sorted(int(p.split("/")[-2]) for p in stats if path_text_contains_no_die(p, "\nPPid:\t1\n"))[1:]
    for p in to_kill:
        try:
            debug(f"will kill {p}")
            kill(p, SIGTERM)
        except ProcessLookupError: pass
    sleep(1 if to_kill else 5)


def access_once(deploy_context, d):
    path = f"{d}/.c4k8s_path"
    res = read_text(path)
    Path(path).unlink()
    return decode(cl.get_secret_part(cl.get_kubectl(deploy_context), res))


def produce_event(event):
    with create_connection(kafka_addr(0)) as sock:
        exchange = cl.sock_exchange_init(sock)
        exchange(f'PRODUCE {ev_topic()}'.encode(), "OK")
        exchange(dumps({**event, "at": time()}, sort_keys=True).encode(), "ACK")


def parse_duration_seconds(period_str): return int(period_str[:-1]) * {'m': 60, 'h': 3600, 'd': 86400}[period_str[-1]]


def app_scale(kc, replicas, names):
    if names: run((*kc, "scale", "--replicas", str(replicas), *(f"deployment/{n}" for n in names)))


def app_scale_old_down(kube_context, name_pattern, max_age):
    kc = cl.get_kubectl(kube_context)
    pattern = re.compile(name_pattern)
    cutoff_ts = time() - max_age
    cutoff_time_str = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    app_scale(kc, 0, sorted({
        ref["name"]
        for rs in loads(run_text_out((*kc, "get", "rs", "-o", "json"), timeout=8))["items"]
        if rs["spec"]["replicas"] > 0 and rs["metadata"]["creationTimestamp"] < cutoff_time_str
        for ref in rs["metadata"].get("ownerReferences", [])
        if ref.get("kind") == "Deployment" and pattern.search(ref["name"])
    }))


def get_deployments(kc): return loads(run_text_out((*kc, "get", "deploy", "-o", "json"), timeout=8))["items"]


def app_history_reset(kube_context, name_pattern):
    kc = cl.get_kubectl(kube_context)
    pattern = re.compile(name_pattern)
    deployment_names = [d["metadata"]["name"] for d in get_deployments(kc) if pattern.search(d["metadata"]["name"])]
    patch = dumps({"spec":{"revisionHistoryLimit":0}})
    run((*kc, "patch", "--type=merge", "-p", patch, *(f"deployment/{n}" for n in deployment_names)))


def app_pause_rt(kube_context, name_pattern, period_str):
    kc = cl.get_kubectl(kube_context)
    pattern = re.compile(name_pattern)
    deployment_names = [
        d["metadata"]["name"]
        for d in get_deployments(kc) if pattern.search(d["metadata"]["name"]) and d["spec"].get("replicas") == 1
    ]
    app_scale(kc, 0, deployment_names)
    sleep(parse_duration_seconds(period_str))
    app_scale(kc, 1, deployment_names)


def app_pause_de(kube_context, name_pattern, period_str):
    kc = cl.get_kubectl(kube_context)
    pattern = re.compile(name_pattern)
    pod_names = [pod["metadata"]["name"] for pod in cl.get_pods_json(kc, ())]
    p_open = lambda pod_name, act: (pod_name, Popen((*kc, "exec", pod_name, "--", "supervisorctl", act, "app")))
    status_processes = [p_open(pod_name, "status") for pod_name in pod_names if pattern.search(pod_name)]
    stop_processes = [p_open(pod_name, "stop") for pod_name, proc in status_processes if proc.wait() == 0]
    for pod_name, proc in stop_processes: proc.wait()
    sleep(parse_duration_seconds(period_str))
    start_processes = [p_open(pod_name, "start") for pod_name, proc in stop_processes]
    for pod_name, proc in start_processes: proc.wait()


def app_ctl_de(kube_context, name, action):
    run((*cl.get_kubectl(kube_context), "exec", f'deploy/{name}', "--", "supervisorctl", action, "app"))

def app_log_to_file(kube_context, app, to, until_str):
    kc = cl.get_kubectl(kube_context)
    until = until_str.encode()
    labeled = ("-l", f"c4env={app}")
    run((*kc, "wait", "--for", "jsonpath={.status.phase}=Running", "pod", *labeled))
    with open(to, "wb") as f:
        proc = Popen((*kc, "logs", "-f", *labeled), stdout=PIPE)
        for l in proc.stdout:
            f.write(l)
            if until in l: break
        proc.terminate()
        proc.wait()

def vault_get(env, a_dir, secret_path):
    kube_token = read_text("/var/run/secrets/kubernetes.io/serviceaccount/token")
    with closing(HTTPConnection(env["C4VAULT_HOST_PORT"])) as conn:
        login_req = dumps({"jwt": kube_token, "role": "app"}).encode()
        login_resp = http_check(*http_exchange(conn, "POST", "/v1/auth/kubernetes/login", login_req))
        headers = {"X-Vault-Token": loads(login_resp)["auth"]["client_token"]}
        secret = loads(http_check(*http_exchange(conn, "GET", f"/v1/kv/data/{secret_path}", headers=headers)))
        http_check(*http_exchange(conn, "POST", "/v1/auth/token/revoke-self", headers=headers))
    Path(a_dir).mkdir(parents=True)
    for key, content in secret["data"]["data"].items():
        never_if(f"bad key {key}" if "/" in key or ".." in key else None)
        Path(f"{a_dir}/{key}").write_bytes(content.encode())


def get_step_handlers(env, deploy_context, get_dir, main_q: TaskQ): return {
    "#": lambda *args: None,
    "called": lambda *args: None,
    "queue": lambda *args: None,
    "snapshot_copy": lambda opt: sn.snapshot_copy(env, kafka_addr(0), opt["from"], opt["to"]),
    "snapshot_make": lambda opt: sn.snapshot_make(deploy_context, opt),
    "incident_copy_replay": lambda opt: inc.incident_copy_replay(env, opt),
    "incident_copy_dig": lambda opt: inc.incident_copy_dig(env, opt),
    "incident_purge": lambda opt: inc.incident_purge(env, opt),
    "injection_make": lambda opt: sn.injection_make(
        deploy_context, get_dir(opt["from"]), opt.get("substitute", []), opt["to"]
    ),
    "injection_copy": lambda opt: sn.injection_copy(
        deploy_context, get_dir(opt["from"]), opt.get("substitute", []), opt["to"]
    ),
    "empty_dir": lambda name: need_dir(get_dir(name)),
    "git_repo": lambda name, k8s_path: changing_text(f'{need_dir(get_dir(name))}/.c4k8s_path', k8s_path),
    "git_init": lambda name: git.git_init(access_once(deploy_context, get_dir(name)), get_dir(name)),
    "git_clone": lambda name, br: git.git_clone(access_once(deploy_context, get_dir(name)), br, get_dir(name)),
    "git_clone_or_init": lambda name, br: (
        git.git_clone_or_init(access_once(deploy_context, get_dir(name)), br, get_dir(name))
    ),
    "git_add_tagged": lambda cwd, tag: git.git_add_tagged(get_dir(cwd), tag),
    "git_save_changed": lambda cwd: git.git_save_changed(get_dir(cwd)),
    "app_cold_start": lambda opt: app_cold_start(main_q, env, get_dir(opt["conf_from"]), opt.get("snapshot_from")),
    "app_stop_start": lambda kube_context, app: app_stop_start(kube_context, app),
    "app_prep_start": lambda opt: app_prep_start(main_q, env, opt["app"], get_dir(opt["ver"]), get_dir(opt["conf_to"])),
    "app_substitute": lambda opt: app_substitute(get_dir(opt["conf_from"]), opt["substitute"], get_dir(opt["conf_to"])),
    "app_scale": lambda opt: app_scale(cl.get_kubectl(opt["kube_context"]), str(opt["replicas"]), [opt["deployment"]]),
    "purge_start": lambda opt: main_q.submit(*task_kv(f'purge {opt["prefix"]}'))(
        get_cmd(purge, env, opt["prefix"], opt["clients"])
    ),
    "run": lambda cwd, cmd: run(cmd, cwd=get_dir(cwd)),
    "start": lambda cwd, cmd: main_q.submit(*task_kv(cmd[0]))(cmd, cwd=get_dir(cwd)),
    "wait_all": lambda: main_q.wait_all(False),
    "wait_all_ok": lambda: main_q.wait_all(True),
    "rsync": lambda fr, to: rsync_local(get_dir(fr), get_dir(to)),
    "kube_report_serve": lambda name, subdir: repeat(lambda: kube_report_serve(get_dir(name), subdir)),
    "distribution_run": lambda opt: distribution_run_outer(
        opt["groups"], loads(read_text(get_dir(opt["tasks"]))), opt["try_count"], opt["check_task"],
        get_dir(opt["dir"]), opt["command"]
    ),
    "secret_get": lambda fn, k8s_path: changing_text(get_dir(fn), decode(
        cl.get_secret_part(cl.get_kubectl(deploy_context), k8s_path)
    )),
    "vault_get": lambda name, secret_path: vault_get(env, get_dir(name), secret_path),
    "write_lines":lambda fn, lines: changing_text(get_dir(fn), "\n".join(lines)),
    "write_json": lambda fn, st: changing_text(get_dir(fn), dumps(st, sort_keys=True)),
    "wait_no_app": lambda kube_context, app: wait_no_app(kube_context, app),
    "local_kill_serve": lambda: repeat(local_kill_serve),
    "die_after": lambda per: daemon(lambda: (sleep(parse_duration_seconds(per)), never("expired"))),
    "kafka_client_serve": lambda opt: kafka_client_serve(deploy_context, opt["port_offset"], opt["conf"]),
    "queue_submit": lambda steps: post_steps(steps),
    "produce_event": lambda ev: produce_event(ev),
    "app_scale_old_down": lambda opt: app_scale_old_down(
        opt["kube_context"], opt["pattern"], parse_duration_seconds(opt["age"])
    ),
    "app_pause_de": lambda opt: app_pause_de(opt["kube_context"], opt["pattern"], opt["period"]),
    "app_pause_rt": lambda opt: app_pause_rt(opt["kube_context"], opt["pattern"], opt["period"]),
    "app_history_reset": lambda opt: app_history_reset(opt["kube_context"], opt["pattern"]),
    "app_ctl_de": lambda opt: app_ctl_de(opt["kube_context"], opt["name"], opt["action"]),
    "app_log_to_file": lambda opt: app_log_to_file(opt["kube_context"], opt["app"], get_dir(opt["to"]), opt["until"]),
    "allure_generate": lambda opt: allure_generate(
        get_dir(opt["from"]), env["C4S3_CONF_DIR"], opt["bucket"], opt["project"]
    ),
}


def run_steps(env, steps):
    life = TemporaryDirectory()
    task_q = TaskQ(Queue(), log_addr())
    info("plan:\n" + "\n".join(f"\t{dumps(step)}" for step in steps))
    handlers = get_step_handlers(env, env["C4DEPLOY_CONTEXT"], get_dir=(lambda nm: f'{life.name}/{nm}'), main_q=task_q)
    for step in steps:
        info(dumps(step))
        handlers[step[0]](*step[1:])


# process tree part: pod entrypoint tini -> /main.py -> cio_server.py main -> cio.py run_steps
# prod cio_call/snapshot_* -> ##-> cio /ci_serve.py -> cio_client.py main -> http-client -> http-server
# inside server: http-server -> PostReq -> requested_steps -> tasks/PlainTask -> submit -> run_steps



# print(f"{str(int(monotonic()-started)).zfill(5)} {line}", end="", file=log_file, flush=True)
