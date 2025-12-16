"""
library_pyvis_server.py

Interactive “Tree of Life” explorer for Sefaria using PyVis + FastAPI,
with ON-DEMAND expansion (so it won’t choke on ~6.5k books).

Run:
  pip install fastapi uvicorn pyvis
  python library_pyvis_server.py
Then open:
  http://127.0.0.1:8000

Notes:
- Uses your local cache file sefaria_index.json if present, otherwise fetches /api/index.
- Renders ONLY root + top-level categories initially.
- Click any category node to fetch + expand its direct children via /children.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pyvis.network import Network

# ------------------------------------------------------------
# Logging
# ------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# ------------------------------------------------------------
# Constants
# ------------------------------------------------------------
SEFARIA_INDEX_URL = "https://www.sefaria.org/api/index"
CACHE_FILE = Path(__file__).with_name("sefaria_index.json")

# ------------------------------------------------------------
# Normalized tree helpers (same shape you used)
# ------------------------------------------------------------
TreeNode = Dict[str, Any]


def fetch_full_library_index(force_refresh: bool = False) -> Any:
    if CACHE_FILE.exists() and not force_refresh:
        logger.info("Loading Sefaria index from cache: %s", CACHE_FILE)
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    logger.info("Fetching full Sefaria library index from %s", SEFARIA_INDEX_URL)
    resp = requests.get(SEFARIA_INDEX_URL, timeout=60)
    resp.raise_for_status()
    data = resp.json()

    logger.info("Saving Sefaria index cache to %s", CACHE_FILE)
    CACHE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def _make_category_node(title: str, he_title: Optional[str], path: List[str], children: List[TreeNode]) -> TreeNode:
    return {"title": title, "heTitle": he_title, "type": "category", "path": path, "children": children}


def _make_book_node(title: str, he_title: Optional[str], path: List[str]) -> TreeNode:
    return {"title": title, "heTitle": he_title, "type": "book", "path": path, "children": []}


def _normalize_node(raw: Dict[str, Any], parent_path: List[str]) -> Optional[TreeNode]:
    # Category node
    if "category" in raw:
        title = raw["category"]
        he_title = raw.get("heCategory")
        path = parent_path + [title]
        children_raw = raw.get("contents", []) or []
        children: List[TreeNode] = []
        for child_raw in children_raw:
            child_node = _normalize_node(child_raw, path)
            if child_node is not None:
                children.append(child_node)
        return _make_category_node(title, he_title, path, children)

    # Book node
    if "title" in raw:
        title = raw["title"]
        he_title = raw.get("heTitle")

        categories = raw.get("categories")
        if isinstance(categories, list) and categories:
            path = categories + [title]   # ✅ add title so ID is unique
        else:
            path = parent_path + [title]

        return _make_book_node(title, he_title, path)


    return None


def build_library_tree(index_data: Optional[Any] = None) -> TreeNode:
    if index_data is None:
        index_data = fetch_full_library_index()

    if not isinstance(index_data, list):
        raise ValueError("Expected /api/index to return a list at the top level.")

    root: TreeNode = {"title": "root", "heTitle": None, "type": "root", "path": [], "children": []}
    for raw in index_data:
        node = _normalize_node(raw, parent_path=[])
        if node is not None:
            root["children"].append(node)
    return root


# ------------------------------------------------------------
# ID + lookup indexes
# ------------------------------------------------------------
def node_id(node: TreeNode) -> str:
    # Stable, unique enough for our use: "Talmud>Bavli>Seder Moed>Shabbat"
    if node.get("type") == "root":
        return "root"
    path = node.get("path") or []
    return ">".join(path) if path else node.get("title", "")


def build_node_index(root: TreeNode) -> Dict[str, TreeNode]:
    idx: Dict[str, TreeNode] = {}

    def walk(n: TreeNode) -> None:
        idx[node_id(n)] = n
        for c in n.get("children", []):
            walk(c)

    walk(root)
    return idx


def build_title_index(root: TreeNode) -> Dict[str, List[str]]:
    """
    title/heTitle -> list[node_id]
    (multiple ids can share a title in rare cases; keep list)
    """
    t: Dict[str, List[str]] = {}

    def add(key: Optional[str], nid: str) -> None:
        if not key:
            return
        t.setdefault(key, []).append(nid)

    def walk(n: TreeNode) -> None:
        nid = node_id(n)
        add(n.get("title"), nid)
        add(n.get("heTitle"), nid)
        for c in n.get("children", []):
            walk(c)

    walk(root)
    return t


# ------------------------------------------------------------
# Minimal node/edge payload for PyVis
# ------------------------------------------------------------
def to_pyvis_node(n: TreeNode) -> Dict[str, Any]:
    nid = node_id(n)
    ntype = n.get("type")
    title = n.get("title", "")
    he = n.get("heTitle")
    path = n.get("path", [])

    # Keep labels short; full path in tooltip
    tooltip = " > ".join(path) if path else title
    if he:
        tooltip = f"{tooltip}\n{he}"

    is_category = ntype in ("root", "category")
    return {
        "id": nid,
        "label": title if title else nid,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 16 if ntype == "root" else (12 if is_category else 7),
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, str]:
    return {"from": node_id(parent), "to": node_id(child)}


# ------------------------------------------------------------
# FastAPI app
# ------------------------------------------------------------
app = FastAPI(title="MarehMakom Tree of Life (PyVis)")

LIB_TREE = build_library_tree()
NODE_INDEX = build_node_index(LIB_TREE)
TITLE_INDEX = build_title_index(LIB_TREE)


# ------------------------------------------------------------
# HTML (PyVis) builder
# ------------------------------------------------------------
def build_initial_html() -> str:
    """
    Render ONLY root + top-level categories. Expansion happens via JS + /children.
    """
    net = Network(
        height="92vh",
        width="100%",
        directed=True,
        bgcolor="#0b1020",
        font_color="#e7ecff",
        cdn_resources="in_line",
    )

    # Options: keep physics light; stabilize quickly.
    net.set_options(
        r"""
    {
    "interaction": {
        "hover": true,
        "tooltipDelay": 120,
        "navigationButtons": true,
        "keyboard": true,
        "zoomView": true
    },
    "nodes": {
        "borderWidth": 2,
        "shadow": { "enabled": true, "size": 18, "x": 0, "y": 0 },
        "font": { "color": "#EAF2FF", "size": 14, "face": "ui-sans-serif, system-ui" }
    },
    "edges": {
        "arrows": { "to": { "enabled": true, "scaleFactor": 0.6 } },
        "smooth": { "type": "dynamic" },
        "width": 1.6,
        "shadow": { "enabled": true, "size": 14, "x": 0, "y": 0 },
        "color": { "color": "#39d6ff", "highlight": "#ff3df2", "hover": "#8b5cff", "opacity": 0.65 }
    },
    "physics": {
        "enabled": true,
        "stabilization": { "iterations": 140, "fit": true },
        "barnesHut": { "gravitationalConstant": -14000, "springLength": 120, "springConstant": 0.055, "damping": 0.38 }
    },
    "groups": {
        "root": {
        "shape": "dot",
        "color": { "background": "#00fff0", "border": "#00aaff", "highlight": { "background": "#b8fff9", "border": "#00aaff" } },
        "font": { "size": 18 }
        },
        "category": {
        "shape": "dot",
        "color": { "background": "#00d4ff", "border": "#1b6bff", "highlight": { "background": "#5ee7ff", "border": "#8b5cff" } }
        },
        "book": {
        "shape": "box",
        "color": { "background": "#141a33", "border": "#ff3df2", "highlight": { "background": "#1a2040", "border": "#00fff0" } },
        "font": { "size": 12 }
        }
      }
    }
    """
    )



    # Root + top-level children only
    root_node = to_pyvis_node(LIB_TREE)
    net.add_node(root_node["id"], **{k: v for k, v in root_node.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = root_node["data"]

    for child in LIB_TREE.get("children", []):
        cn = to_pyvis_node(child)
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"])

    # Generate base PyVis HTML
    html = net.generate_html()

    # Inject our expansion + search UI JS/CSS
    inject = r"""
<style>
  :root{
    --bg: #070a16;
    --panel: rgba(10, 14, 30, 0.62);
    --stroke: rgba(255,255,255,0.10);
    --text: rgba(231,236,255,0.92);
    --muted: rgba(231,236,255,0.68);
    --cyan: #00fff0;
    --cyan2:#39d6ff;
    --mag: #ff3df2;
    --vio: #8b5cff;
  }
  body { margin: 0; background: radial-gradient(1200px 900px at 30% 10%, rgba(0,255,240,0.10), transparent 60%),
                             radial-gradient(1000px 800px at 75% 70%, rgba(255,61,242,0.08), transparent 55%),
                             var(--bg);
         font-family: ui-sans-serif, system-ui; color: var(--text); }
  /* PyVis container is usually #mynetwork */
  #mynetwork {
    position: relative;
    outline: none;
    box-shadow:
      0 0 0 1px rgba(255,255,255,0.06) inset,
      0 0 22px rgba(0,255,240,0.10),
      0 0 44px rgba(255,61,242,0.06);
  }
  /* Make the canvas feel glowy */
  #mynetwork canvas {
    filter: drop-shadow(0 0 10px rgba(0,255,240,0.12)) drop-shadow(0 0 12px rgba(255,61,242,0.08));
  }

  #topbar {
    position: fixed; top: 0; left: 0; right: 0;
    z-index: 50;
    display: flex; gap: 10px; align-items: center;
    padding: 10px 12px;
    background: linear-gradient(90deg, rgba(0,255,240,0.08), rgba(255,61,242,0.06)) , var(--panel);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--stroke);
  }
  #topbar:after{
    content:"";
    position:absolute; left:0; right:0; bottom:-1px; height:1px;
    background: linear-gradient(90deg, transparent, rgba(0,255,240,0.6), rgba(255,61,242,0.6), transparent);
    opacity: 0.55;
    pointer-events:none;
  }

  #q {
    width: 420px; max-width: 48vw;
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.05);
    color: var(--text);
    outline: none;
    box-shadow: 0 0 18px rgba(0,255,240,0.10);
  }
  #q::placeholder { color: rgba(231,236,255,0.42); }

  .btn {
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    cursor: pointer;
    transition: transform .08s ease, box-shadow .12s ease, border-color .12s ease;
  }
  .btn:hover {
    border-color: rgba(0,255,240,0.28);
    box-shadow: 0 0 18px rgba(0,255,240,0.14), 0 0 18px rgba(255,61,242,0.08);
    transform: translateY(-1px);
  }
  .btn:active { transform: translateY(0px) scale(0.99); }

  #hint {
    color: var(--muted);
    font-size: 12px;
    margin-left: auto;
    display:flex; gap:12px; align-items:center;
  }
  .chip{
    font-size: 11px;
    padding: 4px 8px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.12);
    background: rgba(0,255,240,0.05);
    box-shadow: 0 0 18px rgba(0,255,240,0.08);
  }

  #log {
    position: fixed; bottom: 12px; left: 12px;
    z-index: 60;
    max-width: 560px;
    padding: 10px 12px;
    border-radius: 16px;
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(255,255,255,0.10);
    color: rgba(231,236,255,0.86);
    font-size: 12px;
    white-space: pre-wrap;
    box-shadow: 0 0 22px rgba(0,255,240,0.10), 0 0 22px rgba(255,61,242,0.05);
  }

  /* Minimap “radar” panel */
  #minimapWrap{
    position: fixed; right: 12px; bottom: 12px;
    width: 260px; height: 180px;
    z-index: 60;
    border-radius: 16px;
    background: rgba(255,255,255,0.04);
    border: 1px solid rgba(255,255,255,0.10);
    overflow: hidden;
    box-shadow: 0 0 22px rgba(0,255,240,0.12), 0 0 22px rgba(255,61,242,0.06);
  }
  #minimapHdr{
    position:absolute; top:0; left:0; right:0;
    height: 34px;
    display:flex; align-items:center; justify-content:space-between;
    padding: 0 10px;
    background: linear-gradient(90deg, rgba(0,255,240,0.08), rgba(255,61,242,0.06));
    border-bottom: 1px solid rgba(255,255,255,0.08);
    font-size: 12px;
    color: rgba(231,236,255,0.85);
  }
  #minimap{
    position:absolute; left:0; right:0; top:34px; bottom:0;
  }
  #miniBtn{
    font-size: 11px;
    padding: 5px 8px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.06);
    color: rgba(231,236,255,0.90);
    cursor:pointer;
  }
  #miniBtn:hover{ border-color: rgba(0,255,240,0.28); }
</style>

<div id="topbar">
  <input id="q" placeholder="Search title (e.g. Berakhot / ברכות / Shabbat / שבת)"/>
  <button class="btn" id="btnSearch">Search</button>
  <button class="btn" id="btnExpand" title="Expand clicked category node">Expand Selected</button>
  <button class="btn" id="btnFocus" title="Focus clicked node">Focus</button>
  <div id="hint">
    <span class="chip">TRON NEON</span>
    <span>Click a node → Expand Selected</span>
  </div>
</div>

<div id="log">Ready.</div>

<div id="minimapWrap">
  <div id="minimapHdr">
    <span>Radar</span>
    <button id="miniBtn" title="Fit graph">FIT</button>
  </div>
  <div id="minimap"></div>
</div>

<script>
  // Provided by PyVis:
  // var nodes = new vis.DataSet(...)
  // var edges = new vis.DataSet(...)
  // var network = new vis.Network(...)

  const expanded = new Set();
  let selectedNodeId = null;

  function log(msg) {
    document.getElementById("log").textContent = msg;
  }

  async function fetchJSON(url) {
    const r = await fetch(url);
    if (!r.ok) throw new Error("HTTP " + r.status);
    return await r.json();
  }

  function addNodesAndEdges(payload) {
    const newNodes = payload.nodes || [];
    const newEdges = payload.edges || [];

    for (const n of newNodes) {
      if (!nodes.get(n.id)) nodes.add(n);
    }

    const existing = new Set(edges.get().map(e => (e.from + "->" + e.to)));
    const toAdd = [];
    for (const e of newEdges) {
      const key = e.from + "->" + e.to;
      if (!existing.has(key)) toAdd.push(e);
    }
    if (toAdd.length) edges.add(toAdd);
  }

  async function expand(nodeId) {
    if (!nodeId) return;
    if (expanded.has(nodeId)) return log("Already expanded: " + nodeId);

    log("Expanding: " + nodeId + " …");
    const payload = await fetchJSON("/children?node_id=" + encodeURIComponent(nodeId));
    addNodesAndEdges(payload);
    expanded.add(nodeId);
    log("Expanded " + nodeId + " (+" + (payload.nodes?.length || 0) + " nodes)");
  }

  async function searchTitles(q) {
    if (!q) return;
    log("Searching: " + q + " …");
    const payload = await fetchJSON("/search?query=" + encodeURIComponent(q));
    const hits = payload.hits || [];
    if (!hits.length) return log("No hits for: " + q);

    addNodesAndEdges(payload);

    const first = hits[0].id;
    network.selectNodes([first]);
    network.focus(first, { scale: 1.35, animation: { duration: 480 } });
    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  network.on("click", function(params) {
    if (params.nodes.length) {
      selectedNodeId = params.nodes[0];
      const n = nodes.get(selectedNodeId);
      log("Selected: " + (n?.label || selectedNodeId) + " (" + selectedNodeId + ")");
    }
  });

  document.getElementById("btnExpand").addEventListener("click", async () => {
    if (!selectedNodeId) return log("No node selected.");
    try { await expand(selectedNodeId); } catch (e) { log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", () => {
    if (!selectedNodeId) return log("No node selected.");
    network.focus(selectedNodeId, { scale: 1.25, animation: { duration: 360 } });
  });

  document.getElementById("btnSearch").addEventListener("click", async () => {
    const q = document.getElementById("q").value.trim();
    try { await searchTitles(q); } catch (e) { log("Search failed: " + e); }
  });

  document.getElementById("q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("btnSearch").click();
  });

  // ---------- Minimap (radar) ----------
  const miniContainer = document.getElementById("minimap");
  const miniOptions = {
    interaction: { dragView: false, zoomView: false, selectable: false, hover: false },
    physics: { enabled: false },
    nodes: { shape: "dot", size: 3, font: { size: 0 }, shadow: false },
    edges: { width: 1, smooth: false, color: { opacity: 0.35 } }
  };

  const mini = new vis.Network(miniContainer, { nodes, edges }, miniOptions);

  // Sync mini view to main view (scaled-down)
  function syncMini() {
    try {
      const pos = network.getViewPosition();
      const scale = network.getScale();
      mini.moveTo({ position: pos, scale: Math.max(0.08, Math.min(0.22, scale * 0.14)) });
    } catch (_) {}
  }

  network.on("afterDrawing", function() { syncMini(); });

  // Click minimap to jump main view
  mini.on("click", function(params) {
    const p = params.pointer?.canvas;
    if (!p) return;
    network.moveTo({ position: p, animation: { duration: 240 } });
  });

  document.getElementById("miniBtn").addEventListener("click", () => {
    network.fit({ animation: { duration: 350 } });
  });
</script>
"""
    # Put injected UI right before </body>
    return html.replace("</body>", inject + "\n</body>")


# ------------------------------------------------------------
# API endpoints
# ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return build_initial_html()


@app.get("/children")
def children(node_id: str = Query(..., description="Node id like root or Talmud>Bavli")):
    parent = NODE_INDEX.get(node_id)
    if not parent:
        return JSONResponse({"parent": node_id, "nodes": [], "edges": [], "error": "unknown node_id"}, status_code=404)

    kids = parent.get("children", []) or []
    nodes = [to_pyvis_node(k) for k in kids]
    edges = [edge_from_parent(parent, k) for k in kids]

    # IMPORTANT: pyvis expects node dict keys at top-level; include our "data" too.
    return {"parent": node_id, "nodes": nodes, "edges": edges}


def _norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    """
    Returns:
      - hits: nodes that match title/heTitle (substring match)
      - nodes/edges: minimal graph additions so the hit can be displayed
    """
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    # naive substring scan over TITLE_INDEX keys (fast enough for ~13k keys)
    keys = list(TITLE_INDEX.keys())
    hits_ids: List[str] = []
    for k in keys:
        if qn in _norm(k):
            hits_ids.extend(TITLE_INDEX[k])
            if len(hits_ids) >= 20:
                break

    # dedupe
    seen = set()
    hits_ids = [x for x in hits_ids if not (x in seen or seen.add(x))]

    hits: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    # For each hit, include: the hit node + its direct parent (if we can infer)
    # Parent inference: parent path = hit.path[:-1] (works for our id scheme)
    for nid in hits_ids[:10]:
        n = NODE_INDEX.get(nid)
        if not n:
            continue

        hit_node = to_pyvis_node(n)
        hits.append({"id": hit_node["id"], "label": hit_node["label"]})

        nodes.append(hit_node)

        path = n.get("path", [])
        if path:
            parent_path = path[:-1]
            if parent_path:
                parent_id = ">".join(parent_path)
                parent_node = NODE_INDEX.get(parent_id)
                if parent_node:
                    pn = to_pyvis_node(parent_node)
                    nodes.append(pn)
                    edges.append({"from": pn["id"], "to": hit_node["id"]})
            else:
                # top-level child of root
                edges.append({"from": "root", "to": hit_node["id"]})

    # dedupe nodes
    uniq_nodes = {}
    for n in nodes:
        uniq_nodes[n["id"]] = n

    # dedupe edges
    uniq_edges = {}
    for e in edges:
        key = e["from"] + "->" + e["to"]
        uniq_edges[key] = e

    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("tron_pyvis:app", host="127.0.0.1", port=8001, reload=True)
