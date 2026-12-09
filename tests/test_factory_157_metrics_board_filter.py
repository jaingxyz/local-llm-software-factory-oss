"""factory-157: per-board filter on the factory metrics tab.

Offline: the factory-58 fixture world (tmp jobs/tasks dirs, fake git) plus a tmp Kanban
boards directory with three live boards (distinct and overlapping card membership, one
with no factory jobs) and one archived board.  The plugin API is loaded with a fake
``fastapi``; the UI bundle is exercised in node with a stub SDK when node is present.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from factory.metrics import collector as col
from factory.metrics import window as win
from tests.test_factory_58_metrics import PLUGIN, REPO, T0, world  # noqa: F401  (world is a fixture)

DAY = 86400
NOW = T0 + 8 * DAY


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _board(boards: Path, dirname: str, meta: dict, rows: list[tuple[str, str, str, str]]) -> None:
    """rows: (title, status, idempotency_key, body)."""
    d = boards / dirname
    d.mkdir(parents=True)
    (d / "board.json").write_text(json.dumps(meta))
    con = sqlite3.connect(d / "kanban.db")
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL, "
                "idempotency_key TEXT, body TEXT)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?)", [(f"t{i}", *r) for i, r in enumerate(rows)])
    con.commit()
    con.close()


@pytest.fixture
def boards(world):  # noqa: F811
    root = world.tmp / "boards"
    # factory board: card A by title, card C by idempotency key, held card D by bare key
    _board(root, "software-factory", {"slug": "software-factory", "name": "Software Factory", "archived": False}, [
        ("factory-01-a", "done", "", ""),
        ("Stall fix (factory-03-c)", "running", "factory-card:factory-03-c", ""),
        ("Held card", "ready", "factory-04-d", ""),
    ])
    # second board: card B by title, card A again by body line (overlap with the factory board)
    _board(root, "plumerize", {"slug": "plumerize", "name": "Plumerize", "archived": False}, [
        ("factory-02-b", "done", "", ""),
        ("Shared work", "done", "", "Status: merged\nFactory card: factory-01-a\n"),
        ("Landing page", "todo", "", "no factory card here"),
    ])
    # a board with no factory jobs at all
    _board(root, "ideas", {"slug": "ideas", "name": "Ideas Backlog"}, [("Sketch", "todo", "", "")])
    # archived board: never listed, never counted
    _board(root, "old-board", {"slug": "old-board", "name": "Old Board", "archived": True},
           [("factory-02-b", "todo", "", "")])
    world.src.boards_dir = str(root)
    world.src.claude_projects_dir = str(world.state / "no-claude-projects")
    return root


@pytest.fixture
def events(world, boards):  # noqa: F811
    snap = col.refresh(world.src, runner=world.git, now=NOW)
    ev = win.load_events(world.src.events_path())
    assert ev is not None
    return ev, snap


def _board_view(ev, slug, w=None):
    return win.window_view(ev, w, now=NOW, board=win.parse_board(slug, ev))


def _cards(view) -> set[str]:
    return {r["card"] for r in view["cards"]["table"]}


# --------------------------------------------------------------------------- discovery

def test_discover_boards_names_membership_and_archived_omitted(boards):
    got = {b["slug"]: b for b in col.discover_boards(str(boards))}
    assert set(got) == {"software-factory", "plumerize", "ideas"}  # archived old-board left out
    assert got["plumerize"]["name"] == "Plumerize" and got["ideas"]["name"] == "Ideas Backlog"
    assert got["software-factory"]["cards"] == ["factory-01-a", "factory-03-c", "factory-04-d"]
    assert got["plumerize"]["cards"] == ["factory-01-a", "factory-02-b"]
    assert got["ideas"]["cards"] == [] and got["ideas"]["counts"] == {"todo": 1}
    assert got["plumerize"]["counts"] == {"done": 2, "todo": 1}
    assert col.discover_boards(None) is None and col.discover_boards(str(boards / "nope")) is None


def test_discover_boards_skips_unsafe_slugs(tmp_path):
    root = tmp_path / "boards"
    _board(root, "weird", {"slug": "../Evil Slug", "name": "x"}, [])
    _board(root, "fine", {"name": "Fine"}, [])  # no slug: directory name
    assert [b["slug"] for b in col.discover_boards(str(root))] == ["fine"]


def test_production_boards_dir_is_configurable(monkeypatch, tmp_path):
    monkeypatch.setenv("FACTORY_METRICS_BOARDS_DIR", str(tmp_path))
    assert col.production_sources().boards_dir == str(tmp_path)
    monkeypatch.delenv("FACTORY_METRICS_BOARDS_DIR")
    assert col.production_sources().boards_dir.endswith(str(Path(".hermes") / "kanban" / "boards"))


# --------------------------------------------------------------------------- All boards vs one board

def test_all_boards_snapshot_is_unfiltered_and_counts_every_live_board(events):
    ev, snap = events
    assert snap["board"] == {"selected": "all", "slug": None, "name": "All boards"}
    assert snap["boards"] == [{"slug": "ideas", "name": "Ideas Backlog"}, {"slug": "plumerize", "name": "Plumerize"},
                              {"slug": "software-factory", "name": "Software Factory"}]
    assert snap["headline"]["rounds_total"] == 5 and snap["headline"]["merged_prs"] == 3
    assert snap["cards"]["kanban_counts"] == {"done": 3, "running": 1, "ready": 1, "todo": 2}
    assert {b["slug"] for b in snap["cards"]["kanban_by_board"]} == {"ideas", "plumerize", "software-factory"}
    # the CLI view of All boards over all time equals the snapshot's figures
    assert win.window_view(ev, None, now=NOW)["headline"] == snap["headline"]


def test_one_board_filters_every_job_figure(events):
    ev, snap = events
    v = _board_view(ev, "plumerize")
    assert v["board"] == {"selected": "plumerize", "slug": "plumerize", "name": "Plumerize"}
    assert v["window"] is None and "series" not in v
    assert _cards(v) == {"factory-01-a", "factory-02-b"}
    hl = v["headline"]
    assert hl["rounds_total"] == 3 and hl["merged_prs"] == 2 and hl["cards_merged"] == 2
    assert set(v["engines"]) == {"strands", "claude", "agy"}
    assert sum(sum(c.values()) for c in v["reviews"].values()) == 3
    assert v["interventions"]["round_failures"] == {}  # card C's failures are on the other board
    assert v["interventions"]["non_card_pr_merges"] == []
    assert v["interventions"]["cap_raises"] == 1  # card A's cap raise
    assert v["interventions"]["human_requested_reruns"] is None  # no card id on rerun requests
    assert sum(v["cost"]["runs_by_class"].values()) == 3
    assert {c["card"] for c in v["tokens"]["view"]["cards"]} <= {"factory-01-a", "factory-02-b"}
    assert v["cards"]["kanban_counts"] == {"done": 2, "todo": 1}
    assert v["cards"]["kanban_by_board"] == [{"slug": "plumerize", "name": "Plumerize",
                                              "counts": {"done": 2, "todo": 1}}]
    assert any(g["source"] == "board" for g in v["gaps"])
    assert v["boards"] == snap["boards"]

    sf = _board_view(ev, "software-factory")
    assert _cards(sf) == {"factory-01-a", "factory-03-c", "factory-04-d"}  # overlap: card A on both boards
    assert sf["headline"]["rounds_total"] == 4 and sf["headline"]["merged_prs"] == 1
    assert sf["headline"]["cards_held"] == 1 and sf["headline"]["cards_in_progress"] == 1
    assert sf["interventions"]["round_failures"] == {"empty_round": 1, "stalled": 1}
    assert sf["cards"]["kanban_counts"] == {"done": 1, "running": 1, "ready": 1}


def test_board_without_jobs_is_zero_but_keeps_kanban_counts(events):
    ev, _ = events
    v = _board_view(ev, "ideas")
    assert v["cards"]["table"] == [] and v["headline"]["rounds_total"] == 0
    assert v["headline"]["merged_prs"] == 0 and v["engines"] == {} and v["merges_per_week"] == []
    assert v["cards"]["kanban_counts"] == {"todo": 1}


def test_board_with_window_and_series(events):
    ev, _ = events
    w = win.Window("custom", T0, T0 + DAY)
    v = _board_view(ev, "plumerize", w)
    assert v["window"]["range"] == "custom" and v["board"]["slug"] == "plumerize"
    assert v["headline"]["rounds_total"] == 2 and v["headline"]["merged_prs"] == 1  # card A only
    assert sum(b["rounds"] for b in v["series"]["buckets"]) == 2
    assert sum(b["merges"] for b in v["series"]["buckets"]) == 1
    full = win.window_view(ev, w, now=NOW)
    assert full["headline"]["rounds_total"] == 4 and full["board"]["selected"] == "all"


@pytest.mark.parametrize("value", ["old-board", "nope", "../x", "Plumerize!", "a" * 80])
def test_unknown_archived_or_bad_board_is_rejected(events, value):
    ev, _ = events
    with pytest.raises(win.WindowError) as e:
        win.parse_board(value, ev)
    assert e.value.status == 400


def test_all_and_empty_board_mean_all_boards(events):
    ev, _ = events
    assert win.parse_board(None, ev) is None and win.parse_board("", ev) is None
    assert win.parse_board("ALL", ev) is None
    assert win.parse_board("Plumerize", ev)["slug"] == "plumerize"  # slugs are case-insensitive


def test_cli_board(events, world, capsys):  # noqa: F811
    path = world.src.events_path()
    assert win.main(["--events", path, "--board", "old-board"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == 400 and "board" in out["error"]
    assert win.main(["--events", path, "--board", "all"]) == 0
    assert json.loads(capsys.readouterr().out) == {"window": None}
    assert win.main(["--events", path, "--board", "plumerize"]) == 0
    v = json.loads(capsys.readouterr().out)
    assert v["board"]["slug"] == "plumerize" and v["window"] is None and v["headline"]["rounds_total"] == 3
    assert win.main(["--events", path, "--board", "plumerize", "--from", _iso(T0), "--to", _iso(T0 + DAY)]) == 0
    v = json.loads(capsys.readouterr().out)
    assert v["board"]["slug"] == "plumerize" and v["headline"]["rounds_total"] == 2


# --------------------------------------------------------------------------- plugin API

@pytest.fixture
def api(monkeypatch, events, world):  # noqa: F811
    from tests.test_factory_58_metrics import _load_plugin_api
    mod = _load_plugin_api(monkeypatch)
    cfg = world.tmp / "factory-metrics.json"
    cfg.write_text(json.dumps({"repo_dir": str(REPO), "python": sys.executable, "state_dir": str(world.state),
                               "snapshot_path": world.src.snapshot_path()}))
    monkeypatch.setattr(mod, "CONFIG_FILE", cfg)
    for v in ("FACTORY_METRICS_SNAPSHOT", "FACTORY_METRICS_REPO", "FACTORY_METRICS_PYTHON",
              "FACTORY_METRICS_STATE_DIR"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(mod, "start_refresh", lambda cfg: (False, "fresh"))
    mod._window_cache.clear()
    return mod


def test_api_all_boards_serves_snapshot_with_board_list(api, events):
    _, full = events
    for kw in ({}, {"board": "all"}, {"board": ""}):
        d = api.snapshot(**kw)
        assert d["headline"] == full["headline"] and "window_cache" not in d["_served"]
        assert d["board"]["selected"] == "all"
        assert [b["slug"] for b in d["boards"]] == ["ideas", "plumerize", "software-factory"]


def test_api_board_runs_cli_with_board_and_window(api, monkeypatch):
    real_run = api.subprocess.run
    calls = []
    monkeypatch.setattr(api.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or real_run(cmd, **kw))
    d = api.snapshot(board="plumerize")
    assert d["status"] == "ok" and d["board"]["slug"] == "plumerize" and d["window"] is None
    assert d["headline"]["rounds_total"] == 3 and calls[-1][-2:] == ["--board", "plumerize"]
    d = api.snapshot(range="7d", board="plumerize")
    assert d["window"]["range"] == "7d" and d["board"]["slug"] == "plumerize"
    assert "--range" in calls[-1] and "--board" in calls[-1]
    # board is part of the cache key: another board is a fresh run, the same one is a hit
    assert api.snapshot(board="ideas")["cards"]["kanban_counts"] == {"todo": 1} and len(calls) == 3
    assert api.snapshot(board="plumerize")["_served"]["window_cache"] == "hit" and len(calls) == 3


@pytest.mark.parametrize("board", ["old-board", "nope", "../etc", "a b", "x" * 80])
def test_api_unknown_or_archived_board_400(api, board):
    with pytest.raises(api.HTTPException) as e:
        api.snapshot(board=board)
    assert e.value.status_code == 400


def test_api_unknown_board_400_even_without_board_list(api, monkeypatch):
    monkeypatch.setattr(api, "check_board", lambda snap, b: None)  # only the CLI check left
    with pytest.raises(api.HTTPException) as e:
        api.snapshot(board="old-board", range="24h")
    assert e.value.status_code == 400


# --------------------------------------------------------------------------- UI bundle

BUNDLE = PLUGIN / "dashboard" / "dist" / "index.js"

NODE_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const start = process.argv[3];
const pushed = [];
const fetched = [];
const loc = new URL("http://127.0.0.1:9120" + start);
const window = {
  location: { get search() { return loc.search; }, get pathname() { return loc.pathname; },
              get hash() { return loc.hash; } },
  history: { pushState: (_s, _t, url) => { const u = new URL(url, "http://127.0.0.1:9120");
    loc.search = u.search; loc.pathname = u.pathname; pushed.push(u.pathname + u.search); } },
  addEventListener() {}, removeEventListener() {},
};
const h = (type, props, ...children) => ({ type, props: props || {}, children });
const hooks = {
  useState: (i) => [typeof i === "function" ? i() : i, () => {}],
  useEffect: (fn) => { fn(); }, useMemo: (fn) => fn(), useCallback: (fn) => fn,
};
let page = null;
window.__HERMES_PLUGIN_SDK__ = { React: { createElement: h }, hooks, components: {},
  fetchJSON: (url) => { fetched.push(url); return new Promise(() => {}); } };
window.__HERMES_PLUGINS__ = { register: (_n, c) => { page = c; } };
global.window = window;
global.setInterval = () => 0; global.clearInterval = () => {};
new Function("window", src)(window);
function find(node, name, out) {
  if (!node || typeof node !== "object") return out;
  if (Array.isArray(node)) { node.forEach((n) => find(n, name, out)); return out; }
  if (typeof node.type === "function" && node.type.name === name) out.push(node);
  (node.children || []).forEach((c) => find(c, name, out));
  return out;
}
function texts(node, out) {
  if (node === null || node === undefined || node === false) return out;
  if (typeof node !== "object") { out.push(String(node)); return out; }
  if (Array.isArray(node)) { node.forEach((n) => texts(n, out)); return out; }
  (node.children || []).forEach((c) => texts(c, out));
  return out;
}
const tree = page();
const board = find(tree, "BoardControl", [])[0];
const time = find(tree, "TimeRangeControl", [])[0];
const rendered = board.type(Object.assign({}, board.props, { boards: [
  { slug: "plumerize", name: "Plumerize" }, { slug: "software-factory", name: "Software Factory" }] }));
const result = { initialFetch: fetched[0], boardValue: board.props.value, options: texts(rendered, []) };
board.props.onChange("software-factory");
result.afterBoard = pushed[pushed.length - 1];
time.props.onChange({ range: "7d" });
result.afterRange = pushed[pushed.length - 1];
board.props.onChange("");
result.afterAll = pushed[pushed.length - 1];
console.log(JSON.stringify(result));
"""


def _run_bundle(tmp_path: Path, start: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(NODE_HARNESS)
    res = subprocess.run([node, str(harness), str(BUNDLE), start], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_bundle_board_query_round_trip(tmp_path):
    r = _run_bundle(tmp_path, "/factory-metrics?profile=default&board=plumerize&range=24h")
    assert r["boardValue"] == "plumerize"
    assert r["initialFetch"] == "/api/plugins/factory-metrics/snapshot?range=24h&board=plumerize"
    assert r["options"][0:1] == ["Board"] and "All boards" in r["options"]
    assert "Plumerize" in r["options"] and "Software Factory" in r["options"]
    # changing the board keeps profile and the time range
    assert r["afterBoard"] == "/factory-metrics?profile=default&board=software-factory&range=24h"
    # changing the time range keeps board and profile
    assert r["afterRange"] == "/factory-metrics?profile=default&board=software-factory&range=7d"
    # All boards drops board= and keeps the rest
    assert r["afterAll"] == "/factory-metrics?profile=default&range=7d"


def test_bundle_board_all_is_all_boards(tmp_path):
    r = _run_bundle(tmp_path, "/factory-metrics?profile=default&board=all")
    assert r["boardValue"] == "" and r["initialFetch"] == "/api/plugins/factory-metrics/snapshot"


def test_bundle_has_board_selector_and_kanban_section():
    js = BUNDLE.read_text()
    for needle in ('const BOARD_KEY = "board"', '"All boards"', 'htmlFor: "fm-board-select"', "kanban_by_board",
                   "setBoard(readBoard())", "Kanban counts"):
        assert needle in js, needle


def test_docs_cover_board_filter():
    doc = (REPO / "docs" / "factory-metrics-dashboard.md").read_text()
    for needle in ("board=", "board.json", "archived", "FACTORY_METRICS_BOARDS_DIR", "--board", "All boards"):
        assert needle in doc, needle
