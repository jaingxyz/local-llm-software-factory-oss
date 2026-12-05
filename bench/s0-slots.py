#!/usr/bin/env python3
"""S0 memory/slot baseline for the local model server (plan v3 Step 0, §6.4, §9.1).

N concurrent synthetic agents (N=1..4) each stream one chat completion whose
prompt is a realistic coding transcript filled to a fixed client-side context
cap (default 32K and 64K tokens). Samples system memory every 1 s.

Records per run: peak used memory (wired + anonymous - purgeable + compressor,
from vm_stat), peak Rapid-MLX RSS, swap delta, memory-pressure level, TTFT,
per-agent and total decode tok/s. Runs are sequential with a cooldown; a run
aborts immediately if swap grows > 1 GiB or pressure goes critical.

Read-only towards the server: no restart/reconfigure; only client-side caps.
Stdlib plus the factory model registry (needs the factory venv). Usage:
  ~/.venvs/factory/bin/python bench/s0-slots.py [--caps 32768,65536] [--ns 1,2,3,4] [--out bench/results/...jsonl]
"""
import argparse, datetime, http.client, json, os, random, re, socket, subprocess, sys, threading, time, urllib.parse, urllib.request

# Endpoint comes from the model registry (plan v3 S1).  With model_registry
# off (default) resolve() returns DIRECT, http://localhost:8000/v1, and the
# bench keeps its historical model id; with it on, the registry entry is used.
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from factory.model.registry import DIRECT_ENDPOINT, resolve  # noqa: E402
from factory.model.served import default_model  # noqa: E402
from factory.selftune.wired_sampler import parse_vm_stat  # noqa: E402  (shared with the 43h2 sampler)

_EP = resolve()
URL = _EP.base_url.rstrip("/")
# Registry-off (DIRECT) still uses the configured :8000 model, not a hard-coded id.
MODEL = _EP.model if _EP is not DIRECT_ENDPOINT else default_model()
GIB = 1024 ** 3


def sh(cmd):
    # nosemgrep: python.lang.security.audit.subprocess-shell-true.subprocess-shell-true -- constant local pipelines in a benchmark script, no external input
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout


def mem_sample():
    vs = sh("vm_stat")
    page = parse_vm_stat(vs)[0]
    def pg(name):
        return parse_vm_stat(vs, name)[1]
    used = (pg("Pages wired down") + pg("Anonymous pages") - pg("Pages purgeable")
            + pg("Pages occupied by compressor")) * page
    sw = sh("sysctl -n vm.swapusage")
    m = re.search(r"used = ([\d.]+)M", sw)
    swap = float(m.group(1)) * 1024 * 1024 if m else 0.0
    lvl = sh("sysctl -n kern.memorystatus_vm_pressure_level").strip()
    rss = 0
    for line in sh("ps -axo rss=,args= | grep 'rapid-mlx serve' | grep -v grep").splitlines():
        try:
            rss += int(line.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    return {"t": time.time(), "used": used, "wired": pg("Pages wired down") * page,
            "compressor": pg("Pages occupied by compressor") * page,
            "free": pg("Pages free") * page, "swap": swap,
            "pressure": int(lvl) if lvl.isdigit() else 0, "mlx_rss": rss}


def hermes_active():
    a = sh("launchctl list | awk '$3 ~ /^com\\.example\\.sample-app-hermes-/ && $1 != \"-\"' | wc -l").strip()
    b = sh("pgrep -f 'hermes_cli.main.*work kanban task' | wc -l").strip()
    return int(a or 0) + int(b or 0)


FILES = ["src/api/client.ts", "src/screens/Home.tsx", "backend/functions/src/scrape.ts",
         "src/store/outings.ts", "tests/outings.test.ts", "app.json"]


def transcript_chunk(rng, i):
    f = rng.choice(FILES)
    fn = f"handle{rng.choice(['Fetch','Save','Merge','Retry','Parse'])}{i}"
    return (f"\n### Tool call {i}: read_file {f}\n```ts\n"
            f"export async function {fn}(input: Record<string, unknown>): Promise<Result> {{\n"
            f"  const started = Date.now(); // step {i}\n"
            f"  if (!input || typeof input !== 'object') throw new Error('bad input {i}');\n"
            f"  const res = await fetch(`${{BASE_URL}}/v1/items/${{input.id}}?page={i % 17}`, {{ method: 'GET' }});\n"
            f"  if (res.status === 429) return {{ ok: false, retryAfter: Number(res.headers.get('retry-after') ?? {i % 60}) }};\n"
            f"  const body = (await res.json()) as Item[];\n"
            f"  return {{ ok: true, items: body.filter((x) => x.score > {i % 9}), ms: Date.now() - started }};\n"
            f"}}\n```\n### Tool result {i}: tests {rng.randint(10,99)} passed, {rng.randint(0,3)} failed "
            f"(expected {fn} to return ok=false on 429 at line {rng.randint(10,400)})\n")


def build_prompt(target_tokens, chars_per_token, nonce):
    rng = random.Random(nonce)
    head = (f"[run {nonce}] You are a coding agent fixing a React Native + Node repo. "
            "Below is your transcript so far. Continue with the next tool call.\n")
    parts, n, i = [head], len(head), 0
    target_chars = int(target_tokens * chars_per_token)
    while n < target_chars:
        c = transcript_chunk(rng, i); parts.append(c); n += len(c); i += 1
    return "".join(parts)[:target_chars] + "\nNext step: write the fix as a unified diff."


def count_prompt_tokens(text):
    body = {"model": MODEL, "messages": [{"role": "user", "content": text}], "max_tokens": 1,
            "stream": False}
    req = urllib.request.Request(URL + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- URL comes from local config or env, not request input
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.load(r)["usage"]["prompt_tokens"]


def agent(idx, prompt, max_tokens, out, stop, conns=None):
    rec = {"agent": idx, "ok": False}
    t0 = time.time()
    body = {"model": MODEL, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0.2, "stream": True,
            "stream_options": {"include_usage": True},
            "chat_template_kwargs": {"enable_thinking": False}}
    try:
        # http.client (not urlopen) so the sampler thread can shut the socket down
        # while we are still blocked waiting for the first byte (prompt processing).
        u = urllib.parse.urlparse(URL)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=3600)
        conn.connect()
        if conns is not None:
            conns.append(conn)
        if stop.is_set():
            raise RuntimeError("aborted before send")
        conn.request("POST", u.path + "/chat/completions", body=json.dumps(body).encode(),
                     headers={"Content-Type": "application/json"})
        first = None; chunks = 0; usage = None
        r = conn.getresponse()
        with r:
            for raw in r:
                if stop.is_set():
                    rec["aborted"] = True; break
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    j = json.loads(data)
                except ValueError:
                    continue
                if j.get("usage"):
                    usage = j["usage"]
                for ch in j.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("content") or d.get("reasoning_content") or d.get("reasoning"):
                        if first is None:
                            first = time.time()
                            getattr(stop, "first_tokens", set()).add(idx)
                        chunks += 1
        t1 = time.time()
        if stop.is_set():
            rec["aborted"] = True     # socket shut down mid-stream may end as plain EOF
        comp = (usage or {}).get("completion_tokens") or chunks
        rec.update(ok=not rec.get("aborted"), ttft_s=round((first or t1) - t0, 2),
                   total_s=round(t1 - t0, 2), prompt_tokens=(usage or {}).get("prompt_tokens"),
                   completion_tokens=comp,
                   decode_tok_s=round(comp / max(1e-6, t1 - (first or t1)), 2) if first else None,
                   t_first=first, t_end=t1)
    except Exception as e:  # noqa
        rec["error"] = repr(e)[:300]
        if stop.is_set():
            rec["aborted"] = True
    out[idx] = rec


def _kill_conns(conns):
    """Emergency stop: close every agent socket, including ones still blocked in
    prompt processing (no streamed chunk yet). Closing the client socket is what
    we control; whether Rapid-MLX then cancels the in-flight prefill server-side
    is NOT verified (hypothesis) -- check server RSS/wired after an abort."""
    for c in list(conns):
        try:
            if c.sock is not None:
                c.sock.shutdown(socket.SHUT_RDWR)
            c.close()
        except OSError:
            pass


def run(n, cap, cpt, max_tokens, swap_limit, log, mem_limit=None):
    stop = threading.Event(); samples = []; out = {}; conns = []; done = threading.Event()
    stop.first_tokens = set()
    base = mem_sample()
    def sampler():
        # Runs for the whole request lifetime, i.e. also during prompt processing
        # (when memory peaks and no chunk arrives); it does not depend on agents.
        while not done.is_set():
            s = mem_sample(); s["phase"] = "decode" if stop.first_tokens else "prefill"
            samples.append(s)
            why = None
            if s["swap"] - base["swap"] > swap_limit:
                why = f"swap grew {(s['swap']-base['swap'])/GIB:.2f} GiB"
            elif s["pressure"] >= 4:
                why = "memory pressure critical"
            elif mem_limit and s["used"] > mem_limit:
                why = f"used {s['used']/GIB:.2f} GiB > limit {mem_limit/GIB:.1f} GiB"
            if why and not stop.is_set():
                log(f"ABORT ({s['phase']}) {why}"); s["abort"] = why
                stop.set(); _kill_conns(conns)
            time.sleep(1)
    th = threading.Thread(target=sampler, daemon=True); th.start()
    prompts = [build_prompt(cap - max_tokens - 64, cpt, f"{time.time_ns()}-{n}-{cap}-{i}") for i in range(n)]
    hermes_before = hermes_active()
    ts = [threading.Thread(target=agent, args=(i, prompts[i], max_tokens, out, stop, conns)) for i in range(n)]
    t0 = time.time()
    for t in ts: t.start()
    for t in ts: t.join()
    wall = time.time() - t0
    aborted = stop.is_set(); done.set(); th.join(timeout=3)
    agents = [out[i] for i in range(n)]
    oks = [a for a in agents if a.get("ok")]
    total_tokens = sum(a.get("completion_tokens") or 0 for a in oks)
    firsts = [a["t_first"] for a in oks if a.get("t_first")]
    ends = [a["t_end"] for a in oks if a.get("t_end")]
    agg = round(total_tokens / (max(ends) - min(firsts)), 2) if firsts and ends and max(ends) > min(firsts) else None
    peak = max(samples, key=lambda s: s["used"]) if samples else base
    return {"ts": datetime.datetime.now().astimezone().isoformat(), "n_agents": n, "context_cap": cap,
            "max_tokens": max_tokens, "wall_s": round(wall, 1), "aborted": aborted,
            "idle_used_gib": round(base["used"] / GIB, 2),
            "peak_used_gib": round(peak["used"] / GIB, 2),
            "peak_delta_gib": round((peak["used"] - base["used"]) / GIB, 2),
            "peak_wired_gib": round(max(s["wired"] for s in samples) / GIB, 2) if samples else None,
            "peak_mlx_rss_gib": round(max(s["mlx_rss"] for s in samples) / GIB, 2) if samples else None,
            "min_free_gib": round(min(s["free"] for s in samples) / GIB, 2) if samples else None,
            "swap_delta_gib": round((max(s["swap"] for s in samples) - base["swap"]) / GIB, 3) if samples else 0,
            "max_pressure_level": max(s["pressure"] for s in samples) if samples else 0,
            "hermes_sessions_before": hermes_before, "hermes_sessions_after": hermes_active(),
            "per_agent": [{k: v for k, v in a.items() if k not in ("t_first", "t_end")} for a in agents],
            "mean_ttft_s": round(sum(a["ttft_s"] for a in oks) / len(oks), 2) if oks else None,
            "mean_agent_decode_tok_s": round(sum(a["decode_tok_s"] or 0 for a in oks) / len(oks), 2) if oks else None,
            "aggregate_decode_tok_s": agg, "samples": len(samples)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--caps", default="32768,65536")
    ap.add_argument("--ns", default="1,2,3,4")
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--cooldown", type=int, default=60)
    ap.add_argument("--swap-limit-gib", type=float, default=1.0)
    ap.add_argument("--mem-limit-gib", type=float, default=56.0,
                    help="abort (close sockets) when system used memory exceeds this; 0 = off")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(os.path.join(here, "results"), exist_ok=True)
    out = a.out or os.path.join(here, "results", f"s0-slots-{datetime.datetime.now():%Y%m%d-%H%M%S}.jsonl")
    def log(m):
        print(f"{datetime.datetime.now():%H:%M:%S} {m}", flush=True)
    idle = mem_sample()
    meta = {"type": "meta", "ts": datetime.datetime.now().astimezone().isoformat(),
            "hw_memsize": int(sh("sysctl -n hw.memsize").strip()),
            "idle": {k: (round(v / GIB, 3) if k in ("used", "wired", "compressor", "free", "swap", "mlx_rss") else v) for k, v in idle.items()},
            "server_args": sh("ps -axo args= | grep 'rapid-mlx serve' | grep -v grep").strip(),
            "models": sh(f"curl -s -m 5 {URL}/models").strip()[:500]}
    # calibrate chars/token with a 4K-token probe
    probe = build_prompt(4000, 3.5, f"cal-{time.time_ns()}")
    cpt = len(probe) / count_prompt_tokens(probe)
    meta["chars_per_token"] = round(cpt, 3)
    log(f"calibrated chars/token={cpt:.3f}; idle used={idle['used']/GIB:.2f} GiB swap={idle['swap']/GIB:.2f} GiB")
    with open(out, "a") as f:
        f.write(json.dumps(meta) + "\n")
    for cap in [int(x) for x in a.caps.split(",")]:
        for n in [int(x) for x in a.ns.split(",")]:
            waited = 0
            while hermes_active() and waited < 1800:
                log("Hermes session active; waiting"); time.sleep(60); waited += 60
            log(f"run N={n} cap={cap}")
            r = run(n, cap, cpt, a.max_tokens, a.swap_limit_gib * GIB, log,
                    mem_limit=(a.mem_limit_gib * GIB) if a.mem_limit_gib else None)
            r["type"] = "run"
            with open(out, "a") as f:
                f.write(json.dumps(r) + "\n")
            log(f"  peak {r['peak_used_gib']} GiB (+{r['peak_delta_gib']}), swap +{r['swap_delta_gib']} GiB, "
                f"ttft {r['mean_ttft_s']}s, per-agent {r['mean_agent_decode_tok_s']} tok/s, agg {r['aggregate_decode_tok_s']}")
            if r["aborted"]:
                log("aborted; stopping further (heavier) runs at this cap"); break
            time.sleep(a.cooldown)
    log(f"done -> {out}")


if __name__ == "__main__":
    main()
