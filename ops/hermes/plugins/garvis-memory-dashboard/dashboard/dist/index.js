/**
 * Garvis memory — Hermes dashboard plugin (factory-93). Read-only.
 *
 * Plain IIFE, no build step (same shape as factory-metrics). React and UI primitives
 * come from window.__HERMES_PLUGIN_SDK__; the only network calls are SDK.fetchJSON GETs
 * to this plugin's own API (/api/plugins/garvis-memory/), which carry the dashboard
 * session auth. No edits or deletions. Times come pre-formatted from the API in
 * America/Los_Angeles with the zone label (PST/PDT).
 */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK) return;

  const { React } = SDK;
  const h = React.createElement;
  const C = SDK.components || {};
  const { useState, useEffect, useCallback } = SDK.hooks || React;
  const API = "/api/plugins/garvis-memory";
  const TZ = "America/Los_Angeles";
  const POLL_MS = 60000;

  const Card = C.Card || ((p) => h("div", { className: "gm-card " + (p.className || "") }, p.children));
  const CardContent = C.CardContent || ((p) => h("div", { className: "gm-card-body" }, p.children));
  const Button = C.Button || ((p) => h("button", p, p.children));

  function t(x) { return x && x.pt ? x.pt : "—"; }
  function num(v) { return v === null || v === undefined ? "—" : String(v); }
  function errMsg(e) { return String(e && e.message ? e.message : e); }

  function Section(props) {
    return h(Card, { className: "gm-section" },
      h(CardContent, null, h("h3", { className: "gm-h3" }, props.title), props.children));
  }

  function Stat(props) {
    return h("div", { className: "gm-stat" },
      h("div", { className: "gm-stat-value" }, props.value),
      h("div", { className: "gm-stat-label" }, props.label));
  }

  function Table(props) {
    const rows = props.rows || [];
    if (!rows.length) return h("div", { className: "gm-empty" }, props.empty || "None");
    return h("div", { className: "gm-table-wrap" },
      h("table", { className: "gm-table" },
        h("thead", null, h("tr", null, props.columns.map((c) => h("th", { key: c }, c)))),
        h("tbody", null, rows.map((r, i) => h("tr", { key: i }, r.map((c, j) => h("td", { key: j }, c)))))));
  }

  function PathLink(props) {
    return h("a", { href: "#", className: "gm-link", title: props.absPath || props.path,
      onClick: (e) => { e.preventDefault(); props.onOpen(props.path); } }, props.path);
  }

  function FileViewer(props) {
    const f = props.file;
    if (!f) return null;
    if (f.status !== "ok") return h("div", { className: "gm-error" }, f.message || "error");
    const prov = f.provenance || {};
    return h(Section, { title: "File: " + f.path },
      h("div", { className: "gm-muted" }, f.abs_path, " · ", t(f.time), " · ",
        h("a", { href: f.file_url, className: "gm-link" }, "file link"), " · ",
        h("a", { href: "#", className: "gm-link", onClick: (e) => { e.preventDefault(); props.onClose(); } }, "close")),
      h(Table, { columns: ["Provenance", "Value"], rows: Object.keys(prov).map((k) => [k, prov[k]]) }),
      h("pre", { className: "gm-pre" }, f.content));
  }

  function SearchBox(props) {
    const [q, setQ] = useState("");
    const [res, setRes] = useState(null);
    const [err, setErr] = useState(null);
    const run = useCallback((e) => {
      if (e) e.preventDefault();
      SDK.fetchJSON(`${API}/search?q=${encodeURIComponent(q)}`)
        .then((d) => { setRes(d); setErr(null); }).catch((x) => setErr(errMsg(x)));
    }, [q]);
    return h(Section, { title: "Search the KB (title and body, local only)" },
      h("form", { onSubmit: run, className: "gm-search" },
        h("input", { className: "gm-input", value: q, placeholder: "Search memories…",
          onChange: (e) => setQ(e.target.value) }),
        h(Button, { type: "submit" }, "Search")),
      err ? h("div", { className: "gm-error" }, err) : null,
      res && res.status !== "ok" ? h("div", { className: "gm-error" }, res.message) : null,
      res && res.status === "ok" && res.query ? h("div", null,
        h("p", { className: "gm-muted" }, `${res.total} match(es) for “${res.query}”`
          + (res.total > res.results.length ? ` (showing ${res.results.length})` : "")),
        h(Table, { columns: ["Path", "Kind", "Match", "Source", "Time (PT)", "Snippet"], empty: "No matches",
          rows: res.results.map((r) => [h(PathLink, { path: r.path, absPath: r.abs_path, onOpen: props.onOpen }),
            r.memory_type, r.match, r.author, t(r.time), h("span", { className: "gm-snippet" }, r.snippet)]) })) : null);
  }

  function GarvisMemoryPage() {
    const [data, setData] = useState(null);
    const [error, setError] = useState(null);
    const [file, setFile] = useState(null);

    const load = useCallback(() => {
      SDK.fetchJSON(`${API}/overview`).then((d) => { setData(d); setError(null); })
        .catch((e) => setError(errMsg(e)));
    }, []);
    const open = useCallback((path) => {
      SDK.fetchJSON(`${API}/file?path=${encodeURIComponent(path)}`).then(setFile)
        .catch((e) => setFile({ status: "error", message: errMsg(e) }));
    }, []);

    useEffect(() => {
      load();
      const timer = setInterval(load, POLL_MS);
      return () => clearInterval(timer);
    }, [load]);

    if (error) return h("div", { className: "gm-root" }, h("div", { className: "gm-error" }, "Error: " + error));
    if (!data) return h("div", { className: "gm-root" }, "Loading garvis memory…");

    const p = data.provider || {};
    const c = data.counts || {};
    const a = data.activity || {};
    const flags = p.flags || {};
    const kinds = c.by_kind || {};
    const trust = c.by_trust || {};
    const src = c.by_source || {};
    const last = data.last_write;

    return h("div", { className: "gm-root" },
      h("div", { className: "gm-header" },
        h("h2", { className: "gm-h2" }, "Garvis memory"),
        h("span", { className: "gm-muted" }, "Read-only · generated " + t(data.generated) + " · times in " + TZ),
        h(Button, { onClick: load, className: "gm-refresh" }, "Reload")),
      h(Section, { title: "Provider status" },
        h("p", { className: p.available ? "gm-ok" : "gm-warn" },
          p.available ? "garvis provider available" : "garvis provider not available: " + (p.reasons || []).join("; ")),
        h(Table, { columns: ["Setting", "Value"], rows: [
          ["KB root", (p.kb_root || "—") + (p.kb_root_exists ? "" : " (missing)") + (p.kb_is_git ? " · git" : "")],
          ["Hermes memory.provider", num(p.hermes_memory_provider)],
          ["Provider plugin installed", p.plugin_installed ? "yes" : "no"],
          ["Flag mode", `memory_provider=${num(flags.memory_provider)} · kb_mcp=${num(flags.kb_mcp)} · personal_memory=${num(flags.personal_memory)}`],
          ["Activity journal", (p.activity_log || "—") + (p.activity_log_exists ? "" : " (not written yet)")],
          ["Last KB write", last ? h("span", null, t(last.time), " · ",
            h(PathLink, { path: last.path, absPath: last.abs_path, onOpen: open })) : "—"],
        ] })),
      h("div", { className: "gm-stats" },
        h(Stat, { label: "Memory entries (files)", value: num(c.total) }),
        h(Stat, { label: "Current (latest version)", value: num(c.current) }),
        h(Stat, { label: "Facts", value: num(kinds.fact) }),
        h(Stat, { label: "Preferences", value: num(kinds.preference) }),
        h(Stat, { label: "Trusted / shared", value: num(trust.shared) }),
        h(Stat, { label: "Class P", value: num(trust.class_p) })),
      h(FileViewer, { file: file, onClose: () => setFile(null) }),
      h(SearchBox, { onOpen: open }),
      h("div", { className: "gm-grid" },
        h(Section, { title: "Counts by kind" },
          h(Table, { columns: ["Kind", "Entries"], rows: Object.keys(kinds).map((k) => [k, kinds[k]]) }),
          h("p", { className: "gm-muted" }, num(c.other_markdown_files) + " other Markdown file(s) in the KB "
            + "(e.g. reports/) are searchable but not counted as memories.")),
        h(Section, { title: "Counts by source (author)" },
          h(Table, { columns: ["Source", "Entries", "Trust"], rows: Object.keys(src).map((k) =>
            [k, src[k], (p.shared_authors || []).indexOf(k) >= 0 ? "shared" : "class P"]) }))),
      h(Section, { title: `Recent writes (provider journal; ${num((a.totals || {}).writes)} total)` },
        h(Table, { columns: ["Time (PT)", "Action", "Source", "Entry", "Confirmed", "Status", "Origin", "Session"],
          empty: "No writes journaled yet",
          rows: (a.writes || []).map((w) => [t(w.time), w.action, w.source,
            (w.memory_type || "") + "/" + (w.filename || ""), w.confirmed ? "yes" : "no", w.status || "—",
            w.write_origin || "—", w.session_id || "—"]) })),
      h(Section, { title: `Recent recalls per session (${num((a.totals || {}).sessions)} sessions)` },
        h(Table, { columns: ["Last (PT)", "Session", "Context", "Recall events", "Injected", "Memories injected"],
          empty: "No recalls journaled yet",
          rows: (a.recalls || []).map((s) => [t(s.last), s.session_id, s.agent_context || "—", s.events, s.injected,
            h("span", { className: "gm-snippet" }, (s.memories || []).map((m) =>
              m.memory + (m.times > 1 ? " ×" + m.times : "") + " (" + m.via.join(",") + ")").join(", ") || "—")]) })),
      h(Section, { title: `Refused writes (${num((a.totals || {}).refusals)} total)` },
        h(Table, { columns: ["Time (PT)", "Action", "Context", "Entry", "Reason", "Session"],
          empty: "No refusals journaled",
          rows: (a.refusals || []).map((r) => [t(r.time), r.action, r.agent_context || "—",
            (r.memory_type || "") + "/" + (r.filename || ""), r.reason || "—", r.session_id || "—"]) })),
      h(Section, { title: "Recently changed KB entries" },
        h(Table, { columns: ["Time (PT)", "Path", "Kind", "Source", "Trust", "Version"],
          rows: (data.recent_kb_changes || []).slice(0, 25).map((e) => [t(e.time),
            h(PathLink, { path: e.path, absPath: e.abs_path, onOpen: open }), e.memory_type, e.author,
            e.trust === "shared" ? "shared" : "class P", e.version]) })),
      h("p", { className: "gm-muted" },
        "Class P data: served only by this local, authenticated dashboard. The journal records which entries were "
        + "recalled or written (type/name, status, reason), never entry content or recall queries. No edits from this page."));
  }

  if (window.__HERMES_PLUGINS__ && typeof window.__HERMES_PLUGINS__.register === "function") {
    window.__HERMES_PLUGINS__.register("garvis-memory", GarvisMemoryPage);
  }
})();
