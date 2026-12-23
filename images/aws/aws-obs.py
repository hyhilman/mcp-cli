#!/usr/bin/env python3
"""aws-obs: read-only AWS observability CLI (CloudWatch, Logs Insights, ECS).

Usage: aws-obs <subcommand> --key=value ...
An empty value means "not set". Output is one compact JSON object (max 60000 bytes).
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

MAX_BYTES = 60000
DEFAULT_REGION = "ap-northeast-1"
REGION = DEFAULT_REGION

# The only AWS calls this tool may ever make. All are read-only.
ALLOWED = {
    ("cloudwatch", "get-metric-data"),
    ("cloudwatch", "list-metrics"),
    ("cloudwatch", "describe-alarms"),
    ("cloudwatch", "describe-alarm-history"),
    ("logs", "start-query"),
    ("logs", "get-query-results"),
    ("logs", "describe-log-groups"),
    ("ecs", "list-clusters"),
    ("ecs", "list-services"),
    ("ecs", "describe-services"),
    ("ecs", "list-tasks"),
    ("ecs", "describe-tasks"),
    ("sts", "get-caller-identity"),
    ("s3api", "list-buckets"),
}

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def die(msg):
    sys.stderr.write("error: %s\n" % msg)
    sys.exit(2)


def aws(service, op, params):
    if (service, op) not in ALLOWED:
        raise PermissionError("aws %s %s is not allowed" % (service, op))
    argv = ["aws", service, op] + list(params) + ["--output", "json", "--region", REGION]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=110)
    except FileNotFoundError:
        sys.stderr.write("error: aws CLI not found\n")
        sys.exit(1)
    except subprocess.TimeoutExpired:
        sys.stderr.write("error: aws %s %s timed out\n" % (service, op))
        sys.exit(1)
    if p.returncode != 0:
        # Verbatim: mcp-cli matches SSO-expiry text in this stderr.
        sys.stderr.write(p.stderr)
        sys.exit(1)
    return json.loads(p.stdout) if p.stdout.strip() else {}


# ---------- time helpers ----------

def to_dt(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, timezone.utc)
    s = str(v).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s)
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def iso(d):
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_ts(v):
    if v is None or v == "":
        return None
    try:
        return iso(to_dt(v))
    except (ValueError, TypeError):
        return str(v)


def parse_time(s, name):
    s = s.strip()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if s == "now":
        return now
    m = re.fullmatch(r"now([+-])(\d+)([smhd])|([+-]?)(\d+)([smhd])", s)
    if m:
        if m.group(1):
            sign, n, u = m.group(1), m.group(2), m.group(3)
        else:
            sign, n, u = m.group(4) or "-", m.group(5), m.group(6)
        delta = timedelta(seconds=int(n) * UNITS[u])
        return now + delta if sign == "+" else now - delta
    try:
        return to_dt(s)
    except ValueError:
        die("bad time for --%s: %r" % (name, s))


def window(f, skey="start", ekey="end", max_days=None):
    start = parse_time(f[skey], skey)
    end = parse_time(f[ekey], ekey)
    if end <= start:
        die("--%s must be after --%s" % (ekey, skey))
    if max_days and (end - start) > timedelta(days=max_days):
        die("window is longer than %d days" % max_days)
    return start, end


# ---------- flag helpers ----------

def parse_flags(argv, spec):
    out = dict(spec)
    for a in argv:
        if not a.startswith("--") or "=" not in a:
            die("bad argument %r (use --key=value)" % a)
        k, v = a[2:].split("=", 1)
        if k not in spec:
            die("unknown flag --%s" % k)
        out[k] = "" if v == "_" else v  # mcp-cli sends "_" for an unset optional flag
    for k, v in out.items():
        if v == "" and spec[k] != "":
            out[k] = spec[k]
    return out


def int_flag(f, k, lo, hi):
    try:
        n = int(f[k])
    except ValueError:
        die("--%s must be an integer" % k)
    if not lo <= n <= hi:
        die("--%s must be between %d and %d" % (k, lo, hi))
    return n


def float_or_none(f, k):
    if f[k] == "":
        return None
    try:
        return float(f[k])
    except ValueError:
        die("--%s must be a number" % k)


def need(f, *keys):
    for k in keys:
        if f[k] == "":
            die("--%s is required" % k)


def csv(s):
    return [x.strip() for x in s.split(",") if x.strip()]


def parse_dims(s, need_value):
    out = []
    for item in csv(s):
        name, sep, val = item.partition("=")
        if not name or (need_value and not val):
            die("bad dimension %r (use Name=Value)" % item)
        out.append((name, val if sep else None))
    return out


# ---------- output ----------

def _lists(o, acc):
    if isinstance(o, list):
        acc.append(o)
        for x in o:
            _lists(x, acc)
    elif isinstance(o, dict):
        for x in o.values():
            _lists(x, acc)


def emit(obj):
    while True:
        s = json.dumps(obj, separators=(",", ":"))
        if len(s.encode()) <= MAX_BYTES:
            break
        acc = []
        _lists(obj, acc)
        acc = [x for x in acc if x]
        if not acc:
            die("output cannot be reduced under %d bytes" % MAX_BYTES)
        big = max(acc, key=len)
        del big[len(big) // 2:]
        obj["truncated"] = True
    sys.stdout.write(s + "\n")


def r2(v):
    return round(v, 2)


def summarize(points, threshold=None):
    n = len(points)
    if not n:
        return {"points": 0}
    vals = [v for _, v in points]
    top = max(points, key=lambda p: p[1])
    out = {"points": n, "min": r2(min(vals)), "avg": r2(sum(vals) / n),
           "max": r2(top[1]), "max_at": iso(top[0])}
    if n <= 120:
        out["series"] = [{"ts": iso(t), "value": r2(v)} for t, v in points]
    else:
        if threshold is not None:
            over = [p for p in points if p[1] >= threshold][:60]
            out["over_threshold"] = [{"ts": iso(t), "value": r2(v)} for t, v in over]
        hi = sorted(points, key=lambda p: -p[1])[:10]
        out["top"] = [{"ts": iso(t), "value": r2(v)} for t, v in hi]
    return out


# ---------- CloudWatch helpers ----------

def cw_get(queries, start, end):
    """Run metric queries (chunks of 500, paged). Returns {id: [(dt, value)]}."""
    data = {}
    for i in range(0, len(queries), 500):
        chunk = queries[i:i + 500]
        token = None
        while True:
            params = ["--metric-data-queries", json.dumps(chunk),
                      "--start-time", iso(start), "--end-time", iso(end),
                      "--scan-by", "TimestampAscending", "--no-paginate"]
            if token:
                params += ["--next-token", token]
            res = aws("cloudwatch", "get-metric-data", params)
            for r in res.get("MetricDataResults", []):
                pts = data.setdefault(r["Id"], [])
                for t, v in zip(r.get("Timestamps", []), r.get("Values", [])):
                    pts.append((to_dt(t), v))
            token = res.get("NextToken")
            if not token:
                break
    for pts in data.values():
        pts.sort(key=lambda p: p[0])
    return data


def mquery(qid, ns, metric, dims, period, stat):
    return {"Id": qid, "ReturnData": True, "MetricStat": {
        "Metric": {"Namespace": ns, "MetricName": metric,
                   "Dimensions": [{"Name": n, "Value": v} for n, v in dims]},
        "Period": period, "Stat": stat}}


def cw_list_metrics(ns, metric, dims, cap):
    items, token = [], None
    while True:
        params = ["--no-paginate"]
        if ns:
            params += ["--namespace", ns]
        if metric:
            params += ["--metric-name", metric]
        if dims:
            params.append("--dimensions")
            for n, v in dims:
                params.append("Name=%s,Value=%s" % (n, v) if v else "Name=%s" % n)
        if token:
            params += ["--next-token", token]
        res = aws("cloudwatch", "list-metrics", params)
        items += res.get("Metrics", [])
        token = res.get("NextToken")
        if not token or len(items) > cap:
            return items


def ratio_points(num, den):
    dmap = dict(den)
    return [(t, v * 100.0 / dmap[t]) for t, v in num if dmap.get(t)]


# ---------- Logs Insights helper ----------

def run_logs_query(groups, query, start, end, limit, deadline_s=100):
    res = aws("logs", "start-query", [
        "--log-group-names"] + groups + [
        "--start-time", str(int(start.timestamp())),
        "--end-time", str(int(end.timestamp())),
        "--query-string=" + query, "--limit", str(limit)])
    qid = res["queryId"]
    t0 = time.monotonic()
    while True:
        res = aws("logs", "get-query-results", ["--query-id", qid])
        status = res.get("status", "")
        if status in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        if time.monotonic() - t0 > deadline_s:
            break
        time.sleep(1)
    rows = [{c["field"]: c["value"] for c in row if c["field"] != "@ptr"}
            for row in res.get("results", [])]
    st = res.get("statistics", {})
    stats = {k: st.get(k) for k in ("recordsMatched", "recordsScanned", "bytesScanned")}
    return status, qid, stats, rows


# ---------- subcommands ----------

def cmd_metric_data(f):
    need(f, "namespace", "metric")
    dims = parse_dims(f["dimensions"], True)
    stats = csv(f["stats"])
    if not stats:
        die("--stats is empty")
    period = int_flag(f, "period", 1, 86400)
    start, end = window(f)
    if (end - start).total_seconds() / period > 10080:
        die("too many datapoints (max 10080); raise --period or shorten the window")
    thr = float_or_none(f, "threshold")
    qs = [mquery("m%d" % i, f["namespace"], f["metric"], dims, period, s)
          for i, s in enumerate(stats)]
    data = cw_get(qs, start, end)
    return {"namespace": f["namespace"], "metric": f["metric"],
            "dimensions": {n: v for n, v in dims}, "period": period,
            "start": iso(start), "end": iso(end),
            "stats": {s: summarize(data.get("m%d" % i, []), thr) for i, s in enumerate(stats)}}


def cmd_list_metrics(f):
    dims = parse_dims(f["dimensions"], False)
    items = cw_list_metrics(f["namespace"], f["metric"], dims, 200)
    trunc = len(items) > 200
    items = items[:200]
    return {"count": len(items), "truncated": trunc, "metrics": [
        {"namespace": m.get("Namespace"), "metric": m.get("MetricName"),
         "dims": {d["Name"]: d["Value"] for d in m.get("Dimensions", [])}} for m in items]}


def cmd_alarms(f):
    names, prefix = csv(f["names"]), f["prefix"]
    if names and prefix:
        die("--names and --prefix are exclusive")
    if len(names) > 100:
        die("--names takes at most 100 names")
    state = f["state"]
    if state not in ("", "OK", "ALARM", "INSUFFICIENT_DATA"):
        die("--state must be OK, ALARM, INSUFFICIENT_DATA or empty")
    if f["history"] not in ("true", "false"):
        die("--history must be true or false")
    mx = int_flag(f, "max", 1, 500)
    hstart = parse_time(f["history-start"], "history-start")
    alarms, token = [], None
    while len(alarms) < mx:
        params = ["--no-paginate", "--max-records", "100",
                  "--alarm-types", "MetricAlarm", "CompositeAlarm"]
        if names:
            params += ["--alarm-names"] + names
        if prefix:
            params += ["--alarm-name-prefix", prefix]
        if state:
            params += ["--state-value", state]
        if token:
            params += ["--next-token", token]
        res = aws("cloudwatch", "describe-alarms", params)
        for a in res.get("MetricAlarms", []):
            alarms.append(("MetricAlarm", a))
        for a in res.get("CompositeAlarms", []):
            alarms.append(("CompositeAlarm", a))
        token = res.get("NextToken")
        if not token:
            break
    alarms = alarms[:mx]
    out = []
    # One history call per alarm: past 10 alarms the call outruns the tool timeout.
    for i, (kind, a) in enumerate(alarms):
        item = {"name": a["AlarmName"], "type": kind, "state": a.get("StateValue"),
                "reason": a.get("StateReason"), "updated": norm_ts(a.get("StateUpdatedTimestamp")),
                "namespace": a.get("Namespace"), "metric": a.get("MetricName"),
                "dims": {d["Name"]: d["Value"] for d in a.get("Dimensions", [])},
                "stat": a.get("Statistic") or a.get("ExtendedStatistic"),
                "period": a.get("Period"), "threshold": a.get("Threshold"),
                "comparison": a.get("ComparisonOperator"),
                "eval_periods": a.get("EvaluationPeriods"),
                "actions_enabled": a.get("ActionsEnabled")}
        if kind == "CompositeAlarm":
            item["rule"] = a.get("AlarmRule")
        if f["history"] == "true" and i < 10:
            h = aws("cloudwatch", "describe-alarm-history", [
                "--alarm-name", a["AlarmName"], "--alarm-types", kind,
                "--start-date", iso(hstart), "--max-records", "20", "--no-paginate"])
            item["history"] = [{"ts": norm_ts(x.get("Timestamp")), "type": x.get("HistoryItemType"),
                                "summary": x.get("HistorySummary")}
                               for x in h.get("AlarmHistoryItems", [])][:20]
        out.append(item)
    res = {"count": len(out), "alarms": out}
    if f["history"] == "true" and len(out) > 10:
        res["note"] = "history only for the first 10 alarms; narrow by names, prefix or state"
    return res


def cmd_logs_query(f):
    groups = csv(f["log-groups"])
    if not groups:
        die("--log-groups is required")
    need(f, "query")
    limit = int_flag(f, "limit", 1, 500)
    start, end = window(f, max_days=7)
    status, qid, stats, rows = run_logs_query(groups, f["query"], start, end, limit)
    out = {"status": status, "query_id": qid, "statistics": stats,
           "count": len(rows), "rows": rows}
    if status == "Running" or status == "Scheduled":
        out["status"] = "Running"
        out["note"] = "query still running after 100 s; results not collected"
    return out


def arn_last(a):
    return (a or "").rsplit("/", 1)[-1]


def cmd_ecs(f):
    act = f["action"]
    if act not in ("clusters", "services", "service", "tasks"):
        die("--action must be clusters, services, service or tasks")
    cluster, service = f["cluster"], f["service"]
    mx = int_flag(f, "max", 1, 1000)
    if act == "clusters":
        names, token = [], None
        while True:
            res = aws("ecs", "list-clusters", ["--no-paginate"] + (["--next-token", token] if token else []))
            names += [arn_last(a) for a in res.get("clusterArns", [])]
            token = res.get("nextToken")
            if not token:
                return {"count": len(names), "clusters": names}
    need(f, "cluster")
    if act == "services":
        names, token = [], None
        while len(names) < 200:
            res = aws("ecs", "list-services", ["--cluster", cluster, "--no-paginate"] +
                      (["--next-token", token] if token else []))
            names += [arn_last(a) for a in res.get("serviceArns", [])]
            token = res.get("nextToken")
            if not token:
                break
        return {"cluster": cluster, "count": len(names[:200]), "services": names[:200]}
    if act == "service":
        need(f, "service")
        res = aws("ecs", "describe-services", ["--cluster", cluster, "--services", service])
        if not res.get("services"):
            die("service not found: %s" % json.dumps(res.get("failures", [])))
        s = res["services"][0]
        launch = s.get("launchType") or ",".join(
            c.get("capacityProvider", "") for c in s.get("capacityProviderStrategy", [])) or None
        return {"name": s.get("serviceName"), "status": s.get("status"),
                "desired": s.get("desiredCount"), "running": s.get("runningCount"),
                "pending": s.get("pendingCount"), "launch_type": launch,
                "task_definition": arn_last(s.get("taskDefinition")),
                "deployments": [{
                    "id": d.get("id"), "status": d.get("status"),
                    "rollout_state": d.get("rolloutState"), "rollout_reason": d.get("rolloutStateReason"),
                    "desired": d.get("desiredCount"), "running": d.get("runningCount"),
                    "pending": d.get("pendingCount"), "failed": d.get("failedTasks"),
                    "task_definition": arn_last(d.get("taskDefinition")),
                    "created": norm_ts(d.get("createdAt")), "updated": norm_ts(d.get("updatedAt"))}
                    for d in s.get("deployments", [])],
                "events": [{"ts": norm_ts(e.get("createdAt")), "message": e.get("message")}
                           for e in s.get("events", [])[:20]]}
    # tasks
    status = f["status"] or "RUNNING"
    if status not in ("RUNNING", "STOPPED"):
        die("--status must be RUNNING or STOPPED")
    arns, token = [], None
    while len(arns) < mx:
        params = ["--cluster", cluster, "--desired-status", status, "--no-paginate"]
        if service:
            params += ["--service-name", service]
        if token:
            params += ["--next-token", token]
        res = aws("ecs", "list-tasks", params)
        arns += res.get("taskArns", [])
        token = res.get("nextToken")
        if not token:
            break
    arns = arns[:mx]
    tasks = []
    for i in range(0, len(arns), 100):
        res = aws("ecs", "describe-tasks", ["--cluster", cluster, "--tasks"] + arns[i:i + 100])
        for t in res.get("tasks", []):
            tasks.append({
                "task_id": arn_last(t.get("taskArn")), "last_status": t.get("lastStatus"),
                "desired_status": t.get("desiredStatus"), "health": t.get("healthStatus"),
                "cpu": t.get("cpu"), "memory": t.get("memory"),
                "task_definition": arn_last(t.get("taskDefinitionArn")),
                "az": t.get("availabilityZone"), "started": norm_ts(t.get("startedAt")),
                "stopped": norm_ts(t.get("stoppedAt")), "stop_code": t.get("stopCode"),
                "stopped_reason": t.get("stoppedReason"),
                "containers": [{"name": c.get("name"), "last_status": c.get("lastStatus"),
                                "exit_code": c.get("exitCode"), "reason": c.get("reason")}
                               for c in t.get("containers", [])]})
    out = {"cluster": cluster, "service": service or None, "status": status,
           "count": len(tasks), "tasks": tasks}
    if not tasks and status == "STOPPED":
        out["note"] = "ECS keeps stopped tasks for about 1 hour only; older ones are gone"
    return out


def cmd_task_cpu(f):
    need(f, "cluster", "service")
    cluster, service = f["cluster"], f["service"]
    if not NAME_RE.match(cluster) or not NAME_RE.match(service):
        die("--cluster and --service may only use letters, digits, _ and -")
    period = int_flag(f, "period", 60, 86400)
    if period % 60:
        die("--period must be a multiple of 60")
    thr = float_or_none(f, "threshold")
    thr = 90.0 if thr is None else thr
    start, end = window(f, max_days=7)
    ns = "ECS/ContainerInsights"
    base = [("ClusterName", cluster), ("ServiceName", service)]

    cpu, mem, source, note = {}, {}, None, None

    # a) per-task dimension in CloudWatch, if the account has it
    found = [m for m in cw_list_metrics(ns, "CpuUtilized", base, 500)
             if any(d["Name"] == "TaskId" for d in m.get("Dimensions", []))]
    if found:
        source = "cloudwatch"
        qs, idmap = [], {}
        for i, m in enumerate(found):
            dims = [(d["Name"], d["Value"]) for d in m["Dimensions"]]
            tid = next(v for n, v in dims if n == "TaskId")
            for j, metric in enumerate(("CpuUtilized", "CpuReserved", "MemoryUtilized", "MemoryReserved")):
                qid = "t%d_%d" % (i, j)
                qs.append(mquery(qid, ns, metric, dims, period, "Maximum"))
                idmap[qid] = (tid, j)
        data = cw_get(qs, start, end)
        per = {}
        for qid, pts in data.items():
            tid, j = idmap[qid]
            per.setdefault(tid, {})[j] = pts
        for tid, p in per.items():
            cpu[tid] = ratio_points(p.get(0, []), p.get(1, []))
            mem[tid] = ratio_points(p.get(2, []), p.get(3, []))
    else:
        source = "logs-insights"
        q = ('filter Type="Task" and ServiceName="%s" | '
             'stats max(CpuUtilized*100/CpuReserved) as cpu_pct, '
             'max(MemoryUtilized*100/MemoryReserved) as mem_pct by bin(%ds) as ts, TaskId '
             '| sort ts asc | limit 10000' % (service, period))
        status, qid, _, rows = run_logs_query(
            ["/aws/ecs/containerinsights/%s/performance" % cluster], q, start, end, 10000)
        if status != "Complete":
            note = "logs query ended with status %s (query_id %s); data may be missing" % (status, qid)
        if len(rows) >= 10000:
            note = (note or "") + " Row limit 10000 reached; shorten the window."
        for row in rows:
            try:
                t = to_dt(row["ts"])
                tid = arn_last(row["TaskId"])
            except (KeyError, ValueError):
                continue
            for target, key in ((cpu, "cpu_pct"), (mem, "mem_pct")):
                try:
                    target.setdefault(tid, []).append((t, float(row[key])))
                except (KeyError, ValueError):
                    pass
        for pts in list(cpu.values()) + list(mem.values()):
            pts.sort(key=lambda p: p[0])

    tasks = []
    for tid, pts in cpu.items():
        if not pts:
            continue
        m = mem.get(tid, [])
        mm = max(m, key=lambda p: p[1]) if m else None
        over = sum(1 for _, v in pts if v >= thr)
        tasks.append({"task_id": tid, "cpu_pct": summarize(pts, thr),
                      "mem_pct": {"max": r2(mm[1]), "max_at": iso(mm[0])} if mm else None,
                      "minutes_over_threshold": over * period // 60,
                      "first_ts": iso(pts[0][0]), "last_ts": iso(pts[-1][0])})
    tasks.sort(key=lambda t: -t["cpu_pct"]["max"])

    avg = None
    if (end - start).total_seconds() / period <= 10080:
        d = cw_get([mquery("u", ns, "CpuUtilized", base, period, "Average"),
                    mquery("r", ns, "CpuReserved", base, period, "Average")], start, end)
        pts = ratio_points(d.get("u", []), d.get("r", []))
        if pts:
            avg = summarize(pts, thr)

    if not tasks:
        note = ("No per-task data. The performance log group may have short retention "
                "(1 day here), so older windows are gone. Try metric-data on ServiceName.")
    return {"cluster": cluster, "service": service, "start": iso(start), "end": iso(end),
            "period": period, "threshold": thr, "source": source, "tasks": tasks,
            "service_avg_cpu_pct": avg,
            "saturated": [t["task_id"] for t in tasks if t["cpu_pct"]["max"] >= thr],
            "note": note}


def cmd_whoami(f):
    r = aws("sts", "get-caller-identity", [])
    return {"account": r.get("Account"), "arn": r.get("Arn"), "user_id": r.get("UserId")}


def cmd_list_buckets(f):
    r = aws("s3api", "list-buckets", ["--no-paginate"])
    return {"buckets": [b["Name"] for b in r.get("Buckets", [])]}


COMMON = {"region": ""}
CMDS = {
    "metric-data": ({"namespace": "", "metric": "", "dimensions": "", "stats": "Maximum,Average",
                     "period": "60", "start": "now-1h", "end": "now", "threshold": ""}, cmd_metric_data),
    "list-metrics": ({"namespace": "", "metric": "", "dimensions": ""}, cmd_list_metrics),
    "alarms": ({"names": "", "prefix": "", "state": "", "history": "false",
                "history-start": "now-24h", "max": "50"}, cmd_alarms),
    "logs-query": ({"log-groups": "", "query": "", "start": "now-1h", "end": "now",
                    "limit": "500"}, cmd_logs_query),
    "ecs": ({"action": "", "cluster": "", "service": "", "status": "RUNNING", "max": "100"}, cmd_ecs),
    "whoami": ({}, cmd_whoami),
    "list-buckets": ({}, cmd_list_buckets),
    "task-cpu": ({"cluster": "", "service": "", "start": "now-2h", "end": "now",
                  "period": "60", "threshold": "90"}, cmd_task_cpu),
}


def main():
    global REGION
    argv = sys.argv[1:]
    if argv and argv[0] == "sso-login":
        if len(argv) > 1:
            die("sso-login takes no arguments")
        os.execvp("aws", ["aws", "sso", "login", "--use-device-code", "--no-browser"])
    if not argv or argv[0] not in CMDS:
        die("usage: aws-obs <%s> --key=value ..." % "|".join(CMDS))
    spec, fn = CMDS[argv[0]]
    spec = dict(spec, **COMMON)
    f = parse_flags(argv[1:], spec)
    REGION = f["region"] or os.environ.get("AWS_REGION") or DEFAULT_REGION
    emit(fn(f))


if __name__ == "__main__":
    main()
