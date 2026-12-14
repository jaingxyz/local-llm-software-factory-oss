/**
 * Factory metrics — Hermes dashboard plugin (factory-58).
 *
 * Plain IIFE, no build step (same shape as the bundled Kanban plugin). React and
 * UI primitives come from window.__HERMES_PLUGIN_SDK__; the only network call is
 * SDK.fetchJSON to this plugin's own API (/api/plugins/factory-metrics/), which
 * carries the dashboard session auth. Times are shown in America/Los_Angeles.
 */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK) return;

  const { React } = SDK;
  const h = React.createElement;
  const C = SDK.components || {};
  const { useState, useEffect, useMemo, useCallback } = SDK.hooks || React;
  const API = "/api/plugins/factory-metrics";
  const TZ = "America/Los_Angeles";
  const POLL_MS = 60000;
  // factory-89 time windows: presets map to ?range=, custom to ?from=&to= (PT wall time).
  const PRESETS = [["1h", "Last 1h"], ["6h", "Last 6h"], ["24h", "Last 24h"], ["7d", "Last 7d"],
    ["30d", "Last 30d"], ["all", "All"]];
  const WINDOW_KEYS = ["range", "from", "to"];
  const BOARD_KEY = "board";

  const Card = C.Card || ((p) => h("div", { className: "fm-card " + (p.className || "") }, p.children));
  const CardContent = C.CardContent || ((p) => h("div", { className: "fm-card-body" }, p.children));
  const Button = C.Button || ((p) => h("button", p, p.children));

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString("en-US", {
        timeZone: TZ, year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
      });
    } catch (e) { return iso; }
  }
  function num(v, digits) {
    if (v === null || v === undefined) return "—";
    if (typeof v === "number" && digits !== undefined) return v.toFixed(digits);
    return String(v);
  }
  function pct(v) { return v === null || v === undefined ? "—" : Math.round(v * 100) + "%"; }

  function Section(props) {
    return h(Card, { className: "fm-section" },
      h(CardContent, null,
        h("h3", { className: "fm-h3" }, props.title),
        props.children));
  }

  function Stat(props) {
    return h("div", { className: "fm-stat" },
      h("div", { className: "fm-stat-value" }, props.value),
      h("div", { className: "fm-stat-label" }, props.label));
  }

  function BarChart(props) {
    const data = props.data || [];
    if (!data.length) return h("div", { className: "fm-empty" }, "No data");
    const W = 640, H = 180, pad = 28;
    const max = Math.max.apply(null, data.map((d) => d.value).concat([1]));
    const bw = (W - pad * 2) / data.length;
    const tick = props.tick || ((l) => l.slice(5));
    const every = Math.max(1, Math.ceil(data.length / 12));
    return h("svg", { viewBox: `0 0 ${W} ${H}`, className: "fm-chart", role: "img", "aria-label": props.label },
      data.map((d, i) => {
        const bh = ((H - pad * 2) * d.value) / max;
        const x = pad + i * bw + 2, y = H - pad - bh;
        return h("g", { key: d.label },
          h("rect", { x, y, width: Math.max(bw - 4, 1), height: bh, className: "fm-bar" },
            h("title", null, `${d.label}: ${d.value}`)),
          data.length <= 24 && d.value ? h("text", { x: x + (bw - 4) / 2, y: y - 4, className: "fm-bar-label",
            textAnchor: "middle" }, d.value) : null,
          i % every === 0 ? h("text", { x: x + (bw - 4) / 2, y: H - pad + 14, className: "fm-axis",
            textAnchor: "middle" }, tick(d.label)) : null);
      }));
  }

  function LineChart(props) {
    const data = props.data || [];
    if (!data.length) return h("div", { className: "fm-empty" }, "No data");
    const W = 640, H = 180, pad = 36;
    const vals = data.map((d) => d.value);
    const max = Math.max.apply(null, vals), min = Math.min.apply(null, vals);
    const span = Math.max(max - min, 1);
    const x = (i) => pad + (data.length === 1 ? 0 : (i * (W - pad * 2)) / (data.length - 1));
    const y = (v) => H - pad - ((v - min) * (H - pad * 2)) / span;
    const path = data.map((d, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(d.value).toFixed(1)}`).join(" ");
    return h("svg", { viewBox: `0 0 ${W} ${H}`, className: "fm-chart", role: "img", "aria-label": props.label },
      h("path", { d: path, className: "fm-line" }),
      data.map((d, i) => h("circle", { key: d.label, cx: x(i), cy: y(d.value), r: 3, className: "fm-dot" },
        h("title", null, `${d.label}: ${d.value}`))),
      h("text", { x: 4, y: y(max) + 4, className: "fm-axis" }, max),
      h("text", { x: 4, y: y(min) + 4, className: "fm-axis" }, min),
      h("text", { x: pad, y: H - 8, className: "fm-axis" }, data[0].label),
      h("text", { x: W - pad, y: H - 8, className: "fm-axis", textAnchor: "end" }, data[data.length - 1].label));
  }

  const COLUMNS = [
    { key: "card", label: "Card" },
    { key: "pr", label: "PR" },
    { key: "state", label: "State" },
    { key: "rounds", label: "Rounds" },
    { key: "engine", label: "Engine" },
    { key: "verdict", label: "Verdict" },
    { key: "time_to_merge_h", label: "To merge (h)" },
    { key: "merged_at", label: "Merged (PT)" },
    { key: "lines_added", label: "+lines" },
    { key: "lines_removed", label: "−lines" },
  ];

  function sortRows(rows, key, dir) {
    const out = rows.slice();
    out.sort((a, b) => {
      const av = a[key], bv = b[key];
      if (av === bv) return 0;
      if (av === null || av === undefined) return 1;
      if (bv === null || bv === undefined) return -1;
      const c = typeof av === "number" && typeof bv === "number" ? av - bv : String(av).localeCompare(String(bv));
      return dir === "asc" ? c : -c;
    });
    return out;
  }

  function CardTable(props) {
    const [sort, setSort] = useState({ key: "merged_at", dir: "desc" });
    const [filter, setFilter] = useState("");
    const rows = useMemo(() => {
      const f = filter.trim().toLowerCase();
      const base = (props.rows || []).filter((r) => !f || JSON.stringify(r).toLowerCase().includes(f));
      return sortRows(base, sort.key, sort.dir);
    }, [props.rows, sort, filter]);
    const click = (key) => setSort((s) => ({ key, dir: s.key === key && s.dir === "desc" ? "asc" : "desc" }));
    return h("div", null,
      h("input", { className: "fm-filter", placeholder: "Filter cards…", value: filter,
        onChange: (e) => setFilter(e.target.value) }),
      h("div", { className: "fm-table-wrap" },
        h("table", { className: "fm-table" },
          h("thead", null, h("tr", null, COLUMNS.map((c) =>
            h("th", { key: c.key, onClick: () => click(c.key), className: "fm-sortable" },
              c.label, sort.key === c.key ? (sort.dir === "asc" ? " ▲" : " ▼") : "")))),
          h("tbody", null, rows.map((r) => h("tr", { key: r.card },
            h("td", null, r.card),
            h("td", null, r.pr ? (r.pr_url ? h("a", { href: r.pr_url, target: "_blank", rel: "noopener noreferrer" },
              "#" + r.pr) : "#" + r.pr) : "—"),
            h("td", null, r.state),
            h("td", null, num(r.rounds)),
            h("td", { title: (r.engines || []).join(", ") }, r.engine || "—"),
            h("td", null, r.verdict || "—"),
            h("td", null, num(r.time_to_merge_h, 1)),
            h("td", null, fmtTime(r.merged_at)),
            h("td", null, num(r.lines_added)),
            h("td", null, num(r.lines_removed))))))));
  }

  function KeyValueTable(props) {
    const rows = props.rows || [];
    if (!rows.length) return h("div", { className: "fm-empty" }, props.empty || "No data");
    return h("div", { className: "fm-table-wrap" }, h("table", { className: "fm-table" },
      h("thead", null, h("tr", null, props.columns.map((c) => h("th", { key: c }, c)))),
      h("tbody", null, rows.map((r, i) => h("tr", { key: i }, r.map((v, j) => h("td", { key: j }, v)))))));
  }

  // factory-82: tokens per card / round, local Qwen vs Claude vs agy, by role, plus efficiency.
  function kt(v) {
    if (v === null || v === undefined) return "—";
    if (v >= 1e6) return (v / 1e6).toFixed(2) + "M";
    if (v >= 1e3) return (v / 1e3).toFixed(1) + "k";
    return String(v);
  }
  // factory-92: null = the engine ran but reported no usage -> "unknown", never 0.
  function ku(v) { return v === null || v === undefined ? "unknown" : kt(v); }
  function TokensView(props) {
    const v = props.view;
    const [showRounds, setShowRounds] = useState(false);
    if (!v) return h(Section, { title: "Tokens (factory-82)" },
      h("div", { className: "fm-empty" }, "Tokens view not present (see gaps)."));
    const ef = v.efficiency || {};
    const cov = v.coverage || {};
    const shareLabel = "Local share of tokens" + (cov.rounds !== undefined
      ? " (" + num(ef.local_share_rounds) + " of " + num(cov.rounds) + " rounds with full data; "
        + num(cov.unknown) + " unknown, " + num(cov.partial) + " partial)" : "");
    const bf = (x) => (x ? " (backfilled)" : "");
    const cls = v.by_class || {};
    const roles = v.by_role || {};
    const cards = (v.cards || []).slice().sort((a, b) => b.total - a.total);
    const rounds = (v.rounds || []).slice().reverse();
    return h(Section, { title: "Tokens per card and round (factory-82)" },
      h("div", { className: "fm-stats" },
        h(Stat, { label: "Tokens / merged card", value: kt(ef.tokens_per_merged_card) }),
        h(Stat, { label: "Tokens / approved round", value: kt(ef.tokens_per_approved_round) }),
        h(Stat, { label: "Approval rate", value: pct(ef.approval_rate) }),
        h(Stat, { label: "Median h to merge", value: num(ef.median_hours_to_merge) }),
        h(Stat, { label: shareLabel, value: pct(ef.local_share_of_tokens) }),
        h(Stat, { label: "Rounds with token data", value: num(cov.with_data) + " / " + num(cov.rounds) }),
        h(Stat, { label: "Backfilled rows", value: num(v.backfilled_rows) })),
      h("div", { className: "fm-grid" },
        h(KeyValueTable, { columns: ["Engine", "Calls", "Input", "Output", "Cache read", "Total", "No usage"],
          rows: Object.keys(cls).map((k) => { const x = cls[k];
            return [k, x.calls, kt(x.input), kt(x.output), kt(x.cache_read), kt(x.total), x.missing_calls]; }) }),
        h(KeyValueTable, { columns: ["Role", "Calls", "Total", "No usage"],
          rows: Object.keys(roles).map((k) => { const x = roles[k]; return [k, x.calls, kt(x.total), x.missing_calls]; }) })),
      h(KeyValueTable, { columns: ["Card", "State", "Rounds", "Unknown / partial", "Local Qwen", "Claude", "agy", "Builder", "Reviewer", "Total", "Local %"],
        empty: "No token rows yet",
        rows: cards.map((c) => [c.card + bf(c.backfilled), c.state || "—", c.rounds_with_tokens,
          num(c.unknown_rounds) + " / " + num(c.partial_rounds), kt(c.local_tokens),
          kt(c.claude_tokens), kt(c.agy_tokens), kt(c.builder_tokens), kt(c.reviewer_tokens), kt(c.total), pct(c.local_share)]) }),
      h(Button, { onClick: () => setShowRounds(!showRounds), className: "fm-refresh" },
        showRounds ? "Hide rounds" : "Show per-round rows"),
      showRounds ? h(KeyValueTable, { columns: ["Card", "Round", "Builder", "Verdict", "Coverage", "Local Qwen", "Claude", "agy", "Builder tok", "Reviewer tok", "Total"],
        rows: rounds.filter((r) => r.coverage !== "not_run").map((r) => [r.card + bf(r.backfilled), num(r.round),
          r.builder_engine || "—", r.verdict || "—", r.coverage || "—",
          ku(r.local_tokens), ku(r.claude_tokens), ku(r.agy_tokens), ku(r.builder_tokens), ku(r.reviewer_tokens), ku(r.total)]) }) : null,
      h("p", { className: "fm-muted" }, (v.definition || "") + ". Backfilled rows come from job logs (Strands "
        + "\"Session complete\" lines, saved Claude JSON, agy output usage) and Claude session transcripts of the "
        + "card worktree; real counts only, never estimated. " + num(v.rounds_without_tokens)
        + " round(s) have no token data (unknown) and " + num(cov.partial) + " only partial data; both are excluded "
        + "from the local share and per-card/round efficiency."));
  }

  // factory-94: GitHub status + pending-publish cards (docs/github-outage.md)
  function PublishView(props) {
    const p = props.publish;
    if (!p) return h(Section, { title: "GitHub publish" }, h("div", { className: "fm-empty" }, "Publish status not present (see gaps)."));
    const g = p.github || {};
    const pending = p.pending || [];
    const line = g.state === "down"
      ? `GitHub UNAVAILABLE (${g.kind || "unknown"}) since ${g.since || "?"} PT, last seen ${g.last_seen || "?"} PT: ${g.reason || ""}`
      : g.state === "up" ? `GitHub OK (last check ${g.last_ok || "?"} PT)` : "GitHub status: no record yet";
    return h(Section, { title: "GitHub publish" },
      h("p", { className: g.state === "down" ? "fm-headline" : "fm-muted" }, line),
      g.fix ? h("p", { className: "fm-muted" }, "Fix: ", h("code", null, g.fix)) : null,
      h(KeyValueTable, { columns: ["Pending-publish card", "Round", "Stage", "Kind", "Since", "Attempts", "Last error", "PR"],
        empty: "No cards pending publish",
        rows: pending.map((d) => [d.card, num(d.round), d.stage, d.kind, d.created_iso, num(d.attempts), d.last_error || "", d.pr || ""]) }));
  }

  // Lessons and delivery impact: KB recall per round, top lessons, lessons added per day, and
  // delivery metrics for on / shadow / off cohorts. Ids, types, names and counts only, never entry text.
  function gapText(v) { return v === null || v === undefined ? "gap" : v; }
  function LessonsView(props) {
    const l = props.lessons;
    const title = "Lessons and delivery impact";
    if (!l) return h(Section, { title }, h("div", { className: "fm-empty" }, "Lessons view not present (see gaps)."));
    const t = l.recall_totals;
    const co = l.cohorts || {};
    const names = { on: "Injected (on)", shadow: "Shadow (baseline)", off: "No recall (off)" };
    const gaps = l.gaps || [];
    return h(Section, { title },
      gaps.length ? h("ul", { className: "fm-muted", "aria-label": "Lessons data gaps" },
        gaps.map((g, i) => h("li", { key: i }, g.detail))) : null,
      h("h4", { className: "fm-h4" }, "Delivery by recall cohort"),
      h(KeyValueTable, { columns: ["Cohort", "Cards", "Merged", "First-pass approval", "Rounds to merge (median)",
        "Escalated cards (agy/Claude)", "Escalation rounds", "Median h to merge"],
        rows: ["on", "shadow", "off"].map((k) => { const c = co[k] || {}; const fp = c.first_pass || {};
          return [names[k], num(c.cards), num(c.merged),
            fp.reviewed ? pct(fp.rate) + " (" + fp.approved + "/" + fp.reviewed + ")" : "—",
            num(c.rounds_to_merge_median), num(c.escalated_cards), num(c.escalation_rounds),
            num(c.time_to_merge_h_median)]; }) }),
      h("p", { className: "fm-muted" }, l.cohort_note || ""),
      h("h4", { className: "fm-h4" }, "Recalls"),
      t ? h("div", { className: "fm-stats" },
        h(Stat, { label: "Rounds with recall", value: num(t.rounds) }),
        h(Stat, { label: "Injected rounds", value: num(t.injected_rounds) }),
        h(Stat, { label: "Shadow rounds", value: num(t.shadow_rounds) }),
        h(Stat, { label: "Lessons injected", value: num(t.injected) }),
        h(Stat, { label: "Lessons in shadow", value: num(t.shadow) }),
        h(Stat, { label: "Dropped", value: num(t.dropped) }),
        h(Stat, { label: "Truncated", value: num(t.truncated) }),
        h(Stat, { label: "Timeouts", value: num(t.timeouts) }))
        : h("div", { className: "fm-empty" }, "No recall artifacts: recall figures are a gap, not zero."),
      t ? h(KeyValueTable, { columns: ["Card", "Round", "Time (PT)", "Mode", "Injected", "Shadow", "Dropped", "Truncated"],
        empty: "No recall rounds in this window",
        rows: (l.recalls || []).map((r) => [r.card, num(r.round), fmtTime(r.time), r.mode + (r.timeout ? " (timeout)" : ""),
          num(r.injected_count), num(r.shadow_count), num(r.dropped_count), num(r.truncated_count)]) }) : null,
      h("div", { className: "fm-grid" },
        h("div", null, h("h4", { className: "fm-h4" }, "Top lessons used"),
          l.top_lessons ? h(KeyValueTable, { columns: ["Lesson id", "Name", "Type", "Injected", "Shadow", "Cards"],
            empty: "No lessons recalled in this window",
            rows: l.top_lessons.map((u) => [u.id || "—", u.withheld ? "withheld (private)" : (u.name || "—"),
              u.type || "—", num(u.injected_uses), num(u.shadow_uses), num(u.cards)]) })
            : h("div", { className: "fm-empty" }, "Unknown: no recall artifacts.")),
        h("div", null, h("h4", { className: "fm-h4" }, "Lessons added per day (dreaming)"),
          l.lessons_per_day ? h(BarChart, { label: "Lessons added per day",
            data: l.lessons_per_day.map((d) => ({ label: d.date, value: d.added })) })
            : h("div", { className: "fm-empty" }, "Unknown: no dreaming reports found."),
          h("p", { className: "fm-muted" }, "Total added: " + gapText(l.lessons_added_total)))));
  }

  // Factory lessons (two-level learning loop): lessons added per day (global / project), lessons
  // used in coding prompts, and the repeat-mistake rate. Ids, levels and counts only, never lesson text.
  function FactoryLessonsView(props) {
    const f = props.lessons;
    const title = "Factory lessons (global and per repo)";
    if (!f) return h(Section, { title }, h("div", { className: "fm-empty" }, "Factory lessons view not present (see gaps)."));
    const added = f.added_total, used = f.used, rep = f.repeat_mistakes;
    const gaps = f.gaps || [];
    return h(Section, { title },
      gaps.length ? h("ul", { className: "fm-muted", "aria-label": "Factory lessons data gaps" },
        gaps.map((g, i) => h("li", { key: i }, g.detail))) : null,
      h("div", { className: "fm-stats" },
        h(Stat, { label: "Global lessons", value: added ? num(added.global) : "gap" }),
        h(Stat, { label: "Project lessons", value: added ? num(added.project) : "gap" }),
        h(Stat, { label: "Rounds with lessons", value: used ? num(used.rounds_with_lessons) : "gap" }),
        h(Stat, { label: "Lesson uses", value: used ? num(used.lesson_uses) : "gap" }),
        h(Stat, { label: "Repeat-mistake rate", value: rep && rep.rate !== null ? pct(rep.rate) : "gap" }),
        h(Stat, { label: "Repeat rounds", value: rep ? num(rep.repeat_rounds) + " / " + num(rep.evaluated_rounds) : "gap" })),
      h("div", { className: "fm-grid" },
        h("div", null, h("h4", { className: "fm-h4" }, "Lessons added per day"),
          f.added_by_day ? h(KeyValueTable, { columns: ["Date", "Global", "Project"],
            empty: "No dated lessons yet",
            rows: f.added_by_day.map((d) => [d.date, num(d.global), num(d.project)]) })
            : h("div", { className: "fm-empty" }, "Unknown: no lesson store found.")),
        h("div", null, h("h4", { className: "fm-h4" }, "Most used lessons"),
          f.top_used ? h(KeyValueTable, { columns: ["Lesson id", "Level", "Uses"],
            empty: "No lessons injected yet",
            rows: f.top_used.map((u) => [u.id, u.level || "global", num(u.uses)]) })
            : h("div", { className: "fm-empty" }, "Unknown: no lesson artifacts."))),
      rep && rep.examples && rep.examples.length ? h(KeyValueTable, { columns: ["Card", "Round", "Time (PT)", "Repeated lesson", "Level"],
        rows: rep.examples.map((e) => [e.card, num(e.round), fmtTime(e.time), e.lesson_id, e.level]) }) : null);
  }

  // factory-91: memory headroom, admission queue/refusals, DEGRADE/OOM events (docs/oom-guard.md)
  function MemoryView(props) {
    const m = props.memory;
    if (!m) return h(Section, { title: "Memory headroom (local MLX)" }, h("div", { className: "fm-empty" }, "Memory view not present (see gaps)."));
    const c = m.counts || {};
    const line = m.paused
      ? `Factory PAUSED for low memory since ${m.paused_since || "?"} PT: ${m.pause_reason || ""} (resumes by itself when headroom returns)`
      : `Admission ${m.mode || "?"}; state as of ${m.as_of || "—"} PT`;
    return h(Section, { title: "Memory headroom (local MLX)" },
      h("p", { className: m.paused ? "fm-headline" : "fm-muted" }, line),
      h("div", { className: "fm-stats" },
        h(Stat, { label: "Headroom MB (now)", value: num(m.headroom_mb) }),
        h(Stat, { label: "Available MB", value: num(m.available_mb) }),
        h(Stat, { label: "Metal headroom MB", value: num(m.metal_headroom_mb) }),
        h(Stat, { label: "Free %", value: num(m.free_pct) }),
        h(Stat, { label: "Swap used MB", value: num(m.swap_used_mb) }),
        h(Stat, { label: "In flight / queued", value: `${num(m.in_flight)} / ${num(m.queued)}` }),
        h(Stat, { label: `Queued (${m.window_hours}h)`, value: num(c.queued) }),
        h(Stat, { label: `Refused (${m.window_hours}h)`, value: num(c.refused) }),
        h(Stat, { label: `OOM (${m.window_hours}h)`, value: num(c.oom) }),
        h(Stat, { label: `DEGRADE (${m.window_hours}h)`, value: num(c.degrade) })),
      (m.pending || []).length ? h(KeyValueTable, { columns: ["Pending card", "Round", "Engine", "Kind"],
        rows: m.pending.map((p) => [p.card, num(p.round), p.engine, p.kind]) }) : null,
      h(KeyValueTable, { columns: ["Time (PT)", "Event", "Engine", "Card", "Round", "Detail"],
        empty: "No memory events in the last " + m.window_hours + " h",
        rows: (m.recent || []).map((e) => [e.time, e.kind + (e.action ? ":" + e.action : ""), e.engine || "", e.card || "",
          e.round == null ? "" : String(e.round),
          [e.reason, e.headroom_mb != null ? "headroom " + e.headroom_mb + "MB" : "", e.waited_s != null ? "waited " + e.waited_s + "s" : "",
           e.new_prompt_tokens != null ? "tokens " + e.prompt_tokens + "→" + e.new_prompt_tokens : "", e.sha ? "sha " + e.sha : ""]
            .filter(Boolean).join("; ")]) }));
  }

  // factory-98: LoRA (weekly QLoRA job, :8000 serving, evals, promotion/rollback) — docs/qwen-lora-tuning.md.
  // Read-only: the rollback command is shown as text to copy; this page never runs it.
  function yn(v) { return v === true ? "yes" : v === false ? "no" : "—"; }
  function dur(s) {
    if (s === null || s === undefined) return "—";
    if (s < 120) return s + " s";
    if (s < 7200) return Math.round(s / 60) + " min";
    return (s / 3600).toFixed(1) + " h";
  }
  function score(v) { return v === null || v === undefined ? "gap" : Number(v).toFixed(4); }
  function servingLine(x) {
    if (!x) return "unknown (see gaps)";
    return x.kind === "adapter" ? "fused adapter " + x.adapter_id : "base model " + (x.model || "");
  }
  const RUN_LABEL = { training_failed: "FAILED (training)", error: "FAILED (error)", skipped: "skipped",
    trained: "trained, not promoted", promoted: "trained + promoted", rolled_back: "rolled back",
    dry_run: "dry-run", unknown: "unknown" };
  function LoraView(props) {
    const l = props.lora;
    const title = "LoRA (weekly QLoRA, :8000 serving)";
    if (!l) return h(Section, { title }, h("div", { className: "fm-empty" }, "LoRA view not present (see gaps)."));
    const sv = l.serving || {};
    const pr = l.pairs || {};
    const cr = l.cron || {};
    const hi = l.history || {};
    const evals = l.evals || [];
    const latest = evals[0];
    const fail = l.last_training_failed;
    const lr = l.last_run;
    return h(Section, { title },
      h("p", { className: "fm-muted" },
        "Base model: " + (l.base_model || "unknown (see gaps)")
        + (l.base_model_source ? " (" + l.base_model_source + ")" : "")
        + " · Last run: " + (lr ? (lr.result || "unknown") + (lr.at ? " " + fmtTime(lr.at) + " PT" : "")
          + (lr.reason ? " — " + lr.reason : "") : "none recorded yet")),
      h("p", { className: sv.agree === false ? "fm-headline" : "fm-muted" },
        "Serving on :8000 — recorded (lora-serving-state.json): " + servingLine(sv.state)
        + " · live (" + ((sv.live || {}).source || "probe") + "): " + servingLine(sv.live)
        + (sv.note ? " · " + sv.note : "")),
      fail ? h("p", { className: "fm-headline" }, "Last failed training run " + (fail.started_at ? fmtTime(fail.started_at) + " PT" : "")
        + ": " + (fail.detail || "") + (fail.oom ? " (out of memory)" : "")) : null,
      h("div", { className: "fm-stats" },
        h(Stat, { label: "Serving (live)", value: sv.live ? (sv.live.kind === "adapter" ? sv.live.adapter_id : "base") : "—" }),
        h(Stat, { label: "State file vs live", value: sv.agree === true ? "agree" : sv.agree === false ? "DISAGREE" : "—" }),
        h(Stat, { label: "New pairs / MIN_PAIRS gate", value: num(pr.new_since_last_training) + " / " + num(pr.min_pairs) }),
        h(Stat, { label: "Training gate met", value: yn(pr.gate_met) }),
        h(Stat, { label: "Last weekly run (PT)", value: fmtTime(cr.last_run_at) }),
        h(Stat, { label: "Next weekly run (PT)", value: fmtTime(cr.next_run_at) }),
        h(Stat, { label: "Promotion margin", value: num(l.promotion_margin) }),
        h(Stat, { label: "Latest candidate would promote", value: latest ? yn(latest.would_promote) : "—" })),
      h("p", { className: "fm-muted" },
        `Cron ${cr.id || l.cron_id} (${cr.name || "qwen-lora-weekly"}): schedule ${cr.schedule || "—"}, `
        + `enabled ${yn(cr.enabled)}, state ${cr.state || "—"}, last status ${cr.last_status || "—"}. `
        + `Pairs since last training ${num(pr.new_since_last_training)}`
        + (pr.gate_met === false ? ` (short by ${num(pr.short_by)})` : "")
        + `; last training ${pr.last_training_at ? fmtTime(pr.last_training_at) + " PT" : "—"}. Counts only; pair text is never read.`),
      h(KeyValueTable, { columns: ["Run start (PT)", "Source", "Status", "Duration", "Wrapper rc", "Detail"],
        empty: "No weekly-run output yet (see gaps)",
        rows: (l.runs || []).map((r) => [fmtTime(r.started_at), r.source + " " + r.file, RUN_LABEL[r.status] || r.status,
          dur(r.duration_s), r.wrapper_rc === null || r.wrapper_rc === undefined ? "—" : String(r.wrapper_rc), r.detail || ""]) }),
      h(KeyValueTable, { columns: ["Report (PT)", "Source", "Status", "Adapter", "Detail"],
        empty: "No LoRA training / weekly reports yet",
        rows: (l.reports || []).map((r) => [fmtTime(r.started_at), r.source + " " + r.file, RUN_LABEL[r.status] || r.status,
          r.adapter_id || "—", r.detail || ""]) }),
      h(KeyValueTable, { columns: ["Adapter", "Recorded (PT)", "Bench base", "Bench cand", "Held-out base", "Held-out cand",
        "Margin", "Required", "Would promote", "Why"],
        empty: "No recorded eval yet: candidate vs base is a gap, not zero",
        rows: evals.map((e) => [e.adapter_id, fmtTime(e.recorded_at), score(e.benchmark_base), score(e.benchmark_adapter),
          score(e.heldout_base), score(e.heldout_adapter), num(e.margin_computed !== null && e.margin_computed !== undefined ? e.margin_computed : e.margin, 4),
          num(e.margin_now), yn(e.would_promote), e.would_promote_reason || ""]) }),
      h("div", { className: "fm-grid" },
        h(KeyValueTable, { columns: ["Promoted adapter", "Date"],
          empty: hi.promotions ? "No promotions yet" : "Promotion history unknown (see gaps)",
          rows: (hi.promotions || []).map((p) => [p.adapter_id || "—", p.date || "—"]) }),
        h(KeyValueTable, { columns: ["Rolled back", "At (PT)", "OK", "Reason"],
          empty: hi.rollbacks ? "No rollbacks" : "Rollback history unknown (see gaps)",
          rows: (hi.rollbacks || []).map((r) => [r.adapter_id || "—", fmtTime(r.at), yn(r.ok), r.reason || ""])
            .concat((hi.guard_reports || []).map((g) => [g.adapter_id || "—", fmtTime(g.at), g.action || "—",
              "guard report " + g.file + (g.reason ? ": " + g.reason : "")])) })),
      hi.l4_gate ? h("p", { className: "fm-muted" }, "L4 gate (factory-54): eval " + (hi.l4_gate.eval || "none")
        + (hi.l4_gate.eval_adapter_id ? " for " + hi.l4_gate.eval_adapter_id : "")
        + ", promoted " + yn(hi.l4_gate.promoted) + ", rolled back " + yn(hi.l4_gate.rolled_back)) : null,
      h("div", { className: "fm-rollback" },
        h("b", null, "One-command rollback (:8000 back to the base model): "),
        h("code", { className: "fm-code", title: "Copy and run in a terminal" }, l.rollback_command),
        h("p", { className: "fm-muted" }, l.rollback_note || "Documentation only; the dashboard never runs it.")));
  }

  // --- factory-89: window <-> URL query
  function readWindow() {
    const q = new URLSearchParams(window.location.search);
    const w = {};
    WINDOW_KEYS.forEach((k) => { const v = q.get(k); if (v) w[k] = v; });
    if (w.range === "all") delete w.range;
    return w;
  }
  function windowQuery(w) {
    const q = new URLSearchParams();
    WINDOW_KEYS.forEach((k) => { if (w[k]) q.set(k, w[k]); });
    return q.toString();
  }
  function writeWindow(w) {
    const q = new URLSearchParams(window.location.search);
    WINDOW_KEYS.forEach((k) => { if (w[k]) q.set(k, w[k]); else q.delete(k); });
    const s = q.toString();
    window.history.pushState(null, "", window.location.pathname + (s ? "?" + s : "") + window.location.hash);
  }
  // --- factory-157: board <-> URL query (?board=<slug>; none or "all" = All boards).
  // Only the board key is touched, so profile and range/from/to stay in the URL.
  function readBoard() {
    const b = (new URLSearchParams(window.location.search).get(BOARD_KEY) || "").trim().toLowerCase();
    return b === "all" ? "" : b;
  }
  function writeBoard(slug) {
    const q = new URLSearchParams(window.location.search);
    if (slug) q.set(BOARD_KEY, slug); else q.delete(BOARD_KEY);
    const s = q.toString();
    window.history.pushState(null, "", window.location.pathname + (s ? "?" + s : "") + window.location.hash);
  }
  function apiQuery(w, board) {
    const q = new URLSearchParams(windowQuery(w));
    if (board) q.set(BOARD_KEY, board);
    return q.toString();
  }

  function BoardControl(props) {
    const boards = props.boards || [];
    const known = boards.some((b) => b.slug === props.value);
    return h("div", { className: "fm-board" },
      h("label", { htmlFor: "fm-board-select", className: "fm-time-range-label" }, "Board"),
      " ",
      h("select", { id: "fm-board-select", value: props.value || "all",
        onChange: (e) => props.onChange(e.target.value === "all" ? "" : e.target.value) },
        h("option", { value: "all" }, "All boards"),
        boards.map((b) => h("option", { key: b.slug, value: b.slug }, b.name || b.slug)),
        props.value && !known ? h("option", { value: props.value }, props.value + " (not listed)") : null));
  }

  function KanbanCounts(props) {
    const byBoard = props.byBoard;
    const total = props.counts;
    if (!byBoard && !total) return h("div", { className: "fm-empty" }, "No Kanban counts (see gaps).");
    const rows = byBoard || [{ slug: "", name: "Factory board", counts: total }];
    const statuses = [];
    rows.forEach((b) => Object.keys(b.counts || {}).forEach((s) => { if (statuses.indexOf(s) < 0) statuses.push(s); }));
    statuses.sort();
    const body = rows.map((b) => [b.name || b.slug].concat(statuses.map((s) => num((b.counts || {})[s] || 0))));
    if (rows.length > 1) body.push(["All boards"].concat(statuses.map((s) => num((total || {})[s] || 0))));
    return h(KeyValueTable, { columns: ["Board"].concat(statuses), rows: body, empty: "No boards" });
  }

  function activePreset(w) {
    if (w.from || w.to) return w.range ? null : "custom";
    return w.range || "all";
  }
  // "2026-11-22T09:00" for a datetime-local input; URL values may carry seconds/offsets.
  // Offset-less values are already PT wall time; values with Z/+hh:mm are converted to PT.
  function toInput(v) {
    if (!v || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(v)) return "";
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(v)) return v.slice(0, 16);
    const d = new Date(v.replace(" ", "+"));  // an unencoded "+" arrives as a space
    if (isNaN(d.getTime())) return "";
    try {
      const p = {};
      new Intl.DateTimeFormat("en-US", { timeZone: "America/Los_Angeles", hourCycle: "h23", year: "numeric",
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })
        .formatToParts(d).forEach((x) => { p[x.type] = x.value; });
      return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
    } catch (e) { return ""; }
  }
  function fmtBucket(key, gran) {
    if (gran === "hour") return key.slice(11, 16);
    return key.slice(5);
  }

  function TimeRangeControl(props) {
    const w = props.value;
    const active = activePreset(w);
    const [from, setFrom] = useState(toInput(w.from));
    const [to, setTo] = useState(toInput(w.to));
    useEffect(() => { setFrom(toInput(w.from)); setTo(toInput(w.to)); }, [w.from, w.to]);
    const apply = () => { if (from || to) props.onChange({ from: from || undefined, to: to || undefined }); };
    return h("div", { className: "fm-time-range" },
      h("span", { className: "fm-time-range-label" }, "Time range"),
      h("div", { className: "fm-time-range-presets", role: "group", "aria-label": "Time range presets" },
        PRESETS.map((p) => h("button", { key: p[0], type: "button",
          className: "fm-time-btn" + (active === p[0] ? " fm-time-active" : ""), "aria-pressed": active === p[0],
          onClick: () => props.onChange(p[0] === "all" ? {} : { range: p[0] }) }, p[1]))),
      h("div", { className: "fm-time-range-custom" },
        h("label", null, "From ", h("input", { type: "datetime-local", value: from, max: to || undefined,
          onChange: (e) => setFrom(e.target.value) })),
        h("label", null, " to ", h("input", { type: "datetime-local", value: to, min: from || undefined,
          onChange: (e) => setTo(e.target.value) })),
        h("span", { className: "fm-muted" }, " PT "),
        h("button", { type: "button", className: "fm-time-btn" + (active === "custom" ? " fm-time-active" : ""),
          disabled: Boolean((!from && !to) || (from && to && from >= to)), onClick: apply }, "Apply")));
  }

  function FactoryMetricsPage() {
    const [win, setWin] = useState(readWindow);
    const [board, setBoard] = useState(readBoard);
    const [boards, setBoards] = useState([]);
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    const qs = apiQuery(win, board);

    const load = useCallback(() => {
      SDK.fetchJSON(`${API}/snapshot${qs ? "?" + qs : ""}`).then((d) => {
        setData(d); setError(null);
        if (d && Array.isArray(d.boards)) setBoards(d.boards);
      }).catch((e) => setError(String(e && e.message ? e.message : e)));
    }, [qs]);

    const selectWindow = useCallback((w) => { writeWindow(w); setData(null); setWin(readWindow()); }, []);
    const selectBoard = useCallback((b) => { writeBoard(b); setData(null); setBoard(readBoard()); }, []);

    useEffect(() => {
      const onPop = () => { setData(null); setWin(readWindow()); setBoard(readBoard()); };
      window.addEventListener("popstate", onPop);
      return () => window.removeEventListener("popstate", onPop);
    }, []);

    const refresh = useCallback(() => {
      SDK.fetchJSON(`${API}/refresh`, { method: "POST" }).then(() => setTimeout(load, 5000))
        .catch((e) => setError(String(e && e.message ? e.message : e)));
    }, [load]);

    useEffect(() => {
      load();
      const t = setInterval(load, POLL_MS);
      return () => clearInterval(t);
    }, [load]);

    const controls = h("div", null,
      h(BoardControl, { value: board, boards: boards, onChange: selectBoard }),
      h(TimeRangeControl, { value: win, onChange: selectWindow }));
    const top = (extra) => h("div", null,
      h("div", { className: "fm-header" }, h("h2", { className: "fm-h2" }, "Factory metrics"), extra || null),
      controls);
    if (error) return h("div", { className: "fm-root" }, top(),
      h("div", { className: "fm-error" }, "Error: " + error + " ",
        h("button", { type: "button", className: "fm-time-btn", onClick: () => selectWindow({}) }, "Show all time"),
        board ? h("button", { type: "button", className: "fm-time-btn", onClick: () => selectBoard("") },
          "Show all boards") : null));
    if (!data) return h("div", { className: "fm-root" }, top(), "Loading factory metrics…");

    const gaps = data.gaps || [];
    if (data.status === "missing") {
      return h("div", { className: "fm-root" }, top(),
        h(Section, { title: "Notes and gaps" },
          h("ul", null, gaps.map((g, i) => h("li", { key: i }, h("b", null, g.source), ": ", g.detail)))));
    }

    const hl = data.headline || {};
    const served = data._served || {};
    const engines = data.engines || {};
    const models = (data.models || {}).serve_log || {};
    const bench = (data.models || {}).bench_s0 || [];
    const reviews = data.reviews || {};
    const iv = data.interventions || {};
    const cost = data.cost || {};
    const tok = (data.tokens || {}).summary;
    const au = (data.tokens || {}).authorship;
    const wnd = data.window;
    const series = data.series;
    const gran = series ? series.granularity : null;
    const sel = data.board || {};
    const boardLabel = sel.slug ? "Board: " + (sel.name || sel.slug) : "All boards";

    return h("div", { className: "fm-root" },
      top(h("span", { className: "fm-muted" },
        "Generated " + fmtTime(data.generated_at) + " PT",
        served.refreshing ? " · refreshing…" : "",
        " ", h(Button, { onClick: refresh, className: "fm-refresh" }, "Refresh"))),
      h("div", { className: "fm-window", role: "status" },
        h("b", null, "Showing: "),
        boardLabel + " · ",
        wnd ? wnd.label : "All time",
        h("span", { className: "fm-muted" }, " · times in America/Los_Angeles (PT)"
          + (wnd ? " · in progress / held / queued are as of now" : ""))),
      h("p", { className: "fm-headline" }, wnd
        ? `${num(hl.cards_merged)} cards merged (${num(hl.merged_prs)} PRs) in this window. `
          + `${num(hl.rounds_total)} rounds; ${num(hl.approvals)} approvals of ${num(hl.reviewed_rounds)} reviewed; `
          + `${num(hl.empty_rounds)} empty rounds; ${num(hl.failed_rounds)} failed/aborted; median start-to-merge `
          + `${num(hl.median_start_to_merge_h)} h; latest suite ${num(hl.latest_tests_passed)} tests passing.`
        : `${num(hl.cards_merged)} cards merged (${num(hl.merged_prs)} PRs) since ${fmtTime(hl.first_activity)} PT. `
          + `${num(hl.rounds_total)} rounds; ${num(hl.avg_rounds_per_merged_card)} rounds per merged card; `
          + `first-round approval ${pct(hl.first_round_approval_rate)}; median start-to-merge `
          + `${num(hl.median_start_to_merge_h)} h; latest suite ${num(hl.latest_tests_passed)} tests passing.`),
      h("div", { className: "fm-stats" },
        h(Stat, { label: "Merged cards", value: num(hl.cards_merged) }),
        wnd ? h(Stat, { label: "Rounds", value: num(hl.rounds_total) }) : null,
        wnd ? h(Stat, { label: "Approvals", value: num(hl.approvals) }) : null,
        wnd ? h(Stat, { label: "Empty rounds", value: num(hl.empty_rounds) }) : null,
        wnd ? h(Stat, { label: "Failed rounds", value: num(hl.failed_rounds) }) : null,
        h(Stat, { label: wnd ? "In progress (now)" : "In progress", value: num(hl.cards_in_progress) }),
        h(Stat, { label: wnd ? "Held (now)" : "Held", value: num(hl.cards_held) }),
        h(Stat, { label: wnd ? "Queued (now)" : "Queued", value: num(hl.cards_queued) }),
        h(Stat, { label: "Median round (min)", value: num(hl.median_round_wall_min) }),
        h(Stat, { label: "Tests passing", value: num(hl.latest_tests_passed) }),
        h(Stat, { label: wnd ? "Pending publish (now)" : "Pending publish", value: num(((data.publish || {}).pending || []).length) }),
        h(Stat, { label: wnd ? "GitHub (now)" : "GitHub", value: (((data.publish || {}).github || {}).state || "—") })),
      series ?h("div", { className: "fm-grid" },
        h(Section, { title: `Rounds per ${gran} (PT)` },
          h(BarChart, { label: "Rounds per " + gran, tick: (l) => fmtBucket(l, gran),
            data: series.buckets.map((b) => ({ label: b.bucket, value: b.rounds })) })),
        h(Section, { title: `Merges per ${gran} (PT)` },
          h(BarChart, { label: "Merges per " + gran, tick: (l) => fmtBucket(l, gran),
            data: series.buckets.map((b) => ({ label: b.bucket, value: b.merges })) }))) : null,
      h("div", { className: "fm-grid" },
        h(Section, { title: "Merges per week (week starting Monday, PT)" },
          h(BarChart, { label: "Merges per week",
            data: (data.merges_per_week || []).map((d) => ({ label: d.week, value: d.merges })) })),
        h(Section, { title: "Test growth (max passed per day)" },
          h(LineChart, { label: "Tests passing",
            data: (data.tests_growth || []).map((d) => ({ label: d.date, value: d.passed })) }))),
      h(Section, { title: "Cards" }, h(CardTable, { rows: (data.cards || {}).table })),
      h(Section, { title: sel.slug ? "Kanban counts (" + (sel.name || sel.slug) + ")" : "Kanban counts (all boards)" },
        h(KanbanCounts, { counts: (data.cards || {}).kanban_counts, byBoard: (data.cards || {}).kanban_by_board })),
      h(PublishView, { publish: data.publish }),
      h(MemoryView, { memory: data.memory }),
      h(LoraView, { lora: data.lora }),
      h(LessonsView, { lessons: data.lessons }),
      h(FactoryLessonsView, { lessons: data.factory_lessons }),
      h("div", { className: "fm-grid" },
        h(Section, { title: "Builder engines" },
          h(KeyValueTable, { columns: ["Engine", "Class", "Rounds", "Reviewed", "Approved", "Rate", "Failed", "Median min"],
            rows: Object.keys(engines).map((k) => { const e = engines[k];
              return [k, e.class, e.rounds, e.reviewed, e.approvals, pct(e.approval_rate), e.failed, num(e.median_wall_min)]; }) })),
        h(Section, { title: "Reviews by reviewer" },
          h(KeyValueTable, { columns: ["Reviewer", "Verdict", "Count"],
            rows: [].concat.apply([], Object.keys(reviews).map((r) =>
              Object.keys(reviews[r]).map((v) => [r, v, reviews[r][v]]))) }))),
      h("div", { className: "fm-grid" },
        h(Section, { title: "Interventions" },
          h(KeyValueTable, { columns: ["Kind", "Count"],
            rows: Object.keys(iv.round_failures || {}).map((k) => [k, iv.round_failures[k]]).concat([
              ["round-cap raises (task backups)", num(iv.cap_raises)],
              ["human-requested reruns", num(iv.human_requested_reruns)],
              ["cloud-assist PRs", num(iv.cloud_assist_prs)]]) })),
        h(Section, { title: "Cost" },
          h(KeyValueTable, { columns: ["Runs", "Count"],
            rows: [["$0 local", num(cost.local_zero_dollar_runs)], ["subscription (claude/agy)", num(cost.subscription_runs)],
              ["paid cloud", num(cost.paid_cloud_runs)], ["dollars", cost.dollars === null ? "no record" : num(cost.dollars)]] }),
          h("p", { className: "fm-muted" }, cost.note || ""))),
      h(Section, { title: "Models" },
        h(KeyValueTable, { columns: ["Model", "Completions", "Tokens", "Median tok/s", "Median TTFT s"],
          empty: "No serve.log figures",
          rows: Object.keys(models).map((m) => { const x = models[m];
            return [x.current ? m + " (current)" : m, x.completions, x.tokens, num(x.median_tok_s), num(x.median_ttft_s)]; }) }),
        h("p", { className: "fm-muted" },
          `serve starts ${num((data.models || {}).serve_starts)} · serve OOM events ${num((data.models || {}).serve_ooms)} · `
          + `breaker OOM events ${num((data.models || {}).breaker_oom_events)} · health-log OOMs ${num((data.models || {}).health_log_ooms)}`
          + ((data.models || {}).note ? ` · ${(data.models || {}).note}` : "")),
        h(KeyValueTable, { columns: ["S0 bench (24 Oct)", "Agents", "Context", "Mean TTFT s", "Decode tok/s/agent", "Peak GiB"],
          empty: "No S0 bench file",
          rows: bench.map((b) => [b.file, b.n_agents, b.context_cap, num(b.mean_ttft_s), num(b.mean_agent_decode_tok_s), num(b.peak_used_gib)]) })),
      h(TokensView, { view: (data.tokens || {}).view }),
      h(Section, { title: "Tokens and authorship (factory-59)" },
        tok ? h(KeyValueTable, { columns: ["Engine", "Totals"],
          rows: Object.keys(tok.by_engine || {}).map((k) => [k, JSON.stringify(tok.by_engine[k])]) })
          : h("div", { className: "fm-empty" }, "Token ledger summary not present (see gaps)."),
        au ? h("pre", { className: "fm-pre" }, JSON.stringify(au, null, 1))
          : h("div", { className: "fm-empty" }, "Authorship survival not present (see gaps).")),
      h(Section, { title: "Notes and gaps" },
        h("ul", null, gaps.map((g, i) => h("li", { key: i }, h("b", null, g.source), ": ", g.detail))),
        h("p", { className: "fm-muted" },
          "Every figure comes from local records (job status/tests logs, task files, the Kanban board DBs "
          + "read-only, git history, serve.log, the S0 bench file, factory-59 summaries). Missing sources are listed "
          + "above, never estimated. Round wall-clock = .prompt mtime → .status mtime. Snapshot: "
          + (served.snapshot_path || "?"))));
  }

  if (window.__HERMES_PLUGINS__ && typeof window.__HERMES_PLUGINS__.register === "function") {
    window.__HERMES_PLUGINS__.register("factory-metrics", FactoryMetricsPage);
  }
})();
