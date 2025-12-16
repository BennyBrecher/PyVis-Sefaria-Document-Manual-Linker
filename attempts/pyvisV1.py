"""
library_pyvis_server.py

Interactive “Tree of Life” explorer for Sefaria using PyVis + FastAPI,
with ON-DEMAND expansion (so it won’t choke on ~6.5k books),
PLUS: file upload + manual linking (NO download endpoint/button).

Run:
  pip install fastapi uvicorn pyvis python-multipart requests
  python library_pyvis_server.py

Open:
  http://127.0.0.1:8000

Notes:
- Uses local sefaria_index.json cache if present, else fetches /api/index.
- Renders ONLY root + top-level categories initially.
- Click a node → Expand Selected to load its direct children.
- Upload files and link them to a selected node.
- Nodes with linked docs get a neon “hot” highlight.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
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

UPLOAD_DIR = Path(__file__).with_name("uploads")
LINKS_FILE = Path(__file__).with_name("document_links.json")
UPLOAD_DIR.mkdir(exist_ok=True)

# ------------------------------------------------------------
# Document links manager (persist to JSON)
# ------------------------------------------------------------
class DocumentLinksManager:
    """
    Stored JSON shape:
    {
      "documents": {
        "abc123...": {"id":..., "filename":..., "filepath":..., "uploaded_at":..., "linked_nodes":[...]}
      },
      "node_links": {
        "Talmud>Bavli>Seder Moed>Shabbat": {"node_id":..., "node_title":..., "documents":[{"id":..., "filename":..., "linked_at":...}]}
      }
    }
    """

    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.data = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.filepath.exists():
            try:
                return json.loads(self.filepath.read_text(encoding="utf-8"))
            except Exception:
                logger.exception("Failed to parse %s; recreating.", self.filepath)
        return {"documents": {}, "node_links": {}}

    def _save(self) -> None:
        self.filepath.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_document(self, doc_id: str, filename: str, filepath: str) -> None:
        if doc_id in self.data["documents"]:
            # already exists; keep original record
            return
        self.data["documents"][doc_id] = {
            "id": doc_id,
            "filename": filename,
            "filepath": filepath,
            "uploaded_at": datetime.now().isoformat(),
            "linked_nodes": [],
        }
        self._save()

    def get_documents(self) -> List[Dict[str, Any]]:
        # do NOT expose filepath to the browser (keep it server-side)
        docs = []
        for d in self.data["documents"].values():
            docs.append(
                {
                    "id": d["id"],
                    "filename": d["filename"],
                    "uploaded_at": d.get("uploaded_at"),
                    "linked_nodes": list(d.get("linked_nodes", [])),
                }
            )
        return docs

    def link_document_to_node(self, doc_id: str, node_key: str, node_title: str) -> None:
        if doc_id not in self.data["documents"]:
            raise ValueError(f"Document not found: {doc_id}")

        doc = self.data["documents"][doc_id]
        if node_key not in doc["linked_nodes"]:
            doc["linked_nodes"].append(node_key)

        node_links = self.data["node_links"].setdefault(
            node_key,
            {"node_id": node_key, "node_title": node_title, "documents": []},
        )

        if doc_id not in [x["id"] for x in node_links["documents"]]:
            node_links["documents"].append(
                {"id": doc_id, "filename": doc["filename"], "linked_at": datetime.now().isoformat()}
            )

        self._save()

    def unlink_document(self, doc_id: str, node_key: str) -> None:
        doc = self.data["documents"].get(doc_id)
        if doc and node_key in doc.get("linked_nodes", []):
            doc["linked_nodes"].remove(node_key)

        nl = self.data["node_links"].get(node_key)
        if nl:
            nl["documents"] = [x for x in nl.get("documents", []) if x.get("id") != doc_id]
            if not nl["documents"]:
                # if node has no docs left, drop the node entry
                self.data["node_links"].pop(node_key, None)

        self._save()

    def get_node_documents(self, node_key: str) -> List[Dict[str, Any]]:
        nl = self.data["node_links"].get(node_key)
        if not nl:
            return []
        # minimal info
        return list(nl.get("documents", []))

    def nodes_with_docs(self) -> set[str]:
        return set(self.data.get("node_links", {}).keys())


LINKS = DocumentLinksManager(LINKS_FILE)

# ------------------------------------------------------------
# Normalized tree helpers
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
            path = categories + [title]  # ✅ ensure unique book ids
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
# Minimal node/edge payload for PyVis (+ “cyber” highlight)
# ------------------------------------------------------------
def to_pyvis_node(n: TreeNode, has_docs: bool = False) -> Dict[str, Any]:
    nid = node_id(n)
    ntype = n.get("type")
    title = n.get("title", "")
    he = n.get("heTitle")
    path = n.get("path", [])

    tooltip = " > ".join(path) if path else title
    if he:
        tooltip = f"{tooltip}\n{he}"
    if has_docs:
        tooltip = "📄 " + tooltip

    is_category = ntype in ("root", "category")

    # Neon “hot” nodes when they have docs linked
    color = None
    if has_docs:
        color = {
            "border": "#ff3df2",
            "background": "#1b0f2a",
            "highlight": {"border": "#7df9ff", "background": "#23113a"},
            "hover": {"border": "#7df9ff", "background": "#23113a"},
        }

    return {
        "id": nid,
        "label": title if title else nid,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 16 if ntype == "root" else (12 if is_category else 7),
        **({"color": color} if color else {}),
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, Any]:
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
    net = Network(
        height="92vh",
        width="100%",
        directed=True,
        bgcolor="#070A12",
        font_color="#e7ecff",
        cdn_resources="in_line",
    )

    # “Cyber / Tron neon” vibe: dark background + bright edges, low-CPU physics
    net.set_options(
        r"""
        {
          "interaction": {
            "hover": true,
            "navigationButtons": true,
            "keyboard": true,
            "multiselect": false
          },
          "physics": {
            "enabled": true,
            "stabilization": { "iterations": 160 },
            "barnesHut": {
              "gravitationalConstant": -11000,
              "springLength": 130,
              "springConstant": 0.055,
              "damping": 0.22
            }
          },
          "edges": {
            "arrows": { "to": { "enabled": true, "scaleFactor": 0.6 } },
            "smooth": { "type": "dynamic" },
            "color": { "color": "#6b9eff", "highlight": "#7df9ff", "hover": "#7df9ff" },
            "width": 1.2,
            "selectionWidth": 2.2
          },
          "nodes": {
            "borderWidth": 1,
            "borderWidthSelected": 2,
            "font": { "size": 14, "color": "#e7ecff" }
          },
          "groups": {
            "root":    { "shape": "dot" , "color": { "border": "#7df9ff", "background": "#071a24" } },
            "category":{ "shape": "dot" , "color": { "border": "#6b9eff", "background": "#0b1020" } },
            "book":    { "shape": "box" , "font": { "size": 12 }, "color": { "border": "#00ffd1", "background": "#071614" } }
          }
        }
        """
    )

    nodes_with_docs = LINKS.nodes_with_docs()

    # Root + top-level categories only
    root_node = to_pyvis_node(LIB_TREE, "root" in nodes_with_docs)
    net.add_node(root_node["id"], **{k: v for k, v in root_node.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = root_node["data"]

    for child in LIB_TREE.get("children", []):
        child_key = node_id(child)
        cn = to_pyvis_node(child, child_key in nodes_with_docs)
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"])

    html = net.generate_html()

    inject = r"""
<style>
  :root{
    --bg: #070A12;
    --panel: rgba(10, 14, 30, 0.78);
    --panel2: rgba(10, 14, 30, 0.92);
    --stroke: rgba(255,255,255,0.10);
    --text: #e7ecff;
    --muted: rgba(231,236,255,0.72);
    --cyan: #7df9ff;
    --blue: #6b9eff;
    --pink: #ff3df2;
  }
  body { margin: 0; background: var(--bg); font-family: ui-sans-serif, system-ui; }

  /* subtle “grid glow” */
  body:before{
    content:"";
    position:fixed; inset:0;
    background:
      radial-gradient(circle at 15% 20%, rgba(125,249,255,0.08), transparent 30%),
      radial-gradient(circle at 85% 35%, rgba(255,61,242,0.06), transparent 35%),
      linear-gradient(rgba(125,249,255,0.05) 1px, transparent 1px),
      linear-gradient(90deg, rgba(125,249,255,0.05) 1px, transparent 1px);
    background-size: auto, auto, 44px 44px, 44px 44px;
    pointer-events:none;
    mix-blend-mode: screen;
  }

  #topbar {
    position: fixed; top: 0; left: 0; right: 0;
    z-index: 10;
    display: flex; gap: 10px; align-items: center;
    padding: 10px 12px;
    background: var(--panel);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--stroke);
  }

  #brand {
    display:flex; flex-direction:column; line-height:1.0;
    padding-right: 6px;
  }
  #brand b { color: var(--cyan); font-size: 12px; letter-spacing: 0.12em; }
  #brand span { color: var(--muted); font-size: 10px; letter-spacing: 0.10em; }

  #q {
    width: 420px; max-width: 48vw;
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.16);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    outline: none;
  }

  button {
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.16);
    background: rgba(255,255,255,0.07);
    color: var(--text);
    cursor: pointer;
    user-select:none;
  }
  button:hover { background: rgba(255,255,255,0.12); border-color: rgba(125,249,255,0.35); }
  #btnDocs { border-color: rgba(255,61,242,0.35); }
  #btnDocs:hover { border-color: rgba(255,61,242,0.65); }

  #hint { color: var(--muted); font-size: 12px; margin-left: auto; }

  #log {
    position: fixed; bottom: 12px; left: 12px;
    z-index: 10;
    max-width: 520px;
    padding: 10px 12px;
    border-radius: 14px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.10);
    color: rgba(231,236,255,0.88);
    font-size: 12px;
    white-space: pre-wrap;
    box-shadow: 0 0 0 1px rgba(125,249,255,0.06), 0 0 32px rgba(125,249,255,0.05);
  }

  #sidebar {
    position: fixed; right: 0; top: 0; bottom: 0;
    width: 380px;
    z-index: 9;
    background: var(--panel2);
    backdrop-filter: blur(12px);
    border-left: 1px solid var(--stroke);
    padding: 70px 16px 16px;
    overflow-y: auto;
    transform: translateX(100%);
    transition: transform 0.22s ease;
  }
  #sidebar.open { transform: translateX(0); }

  .card {
    margin-bottom: 14px;
    padding: 14px;
    border-radius: 14px;
    background: rgba(255,255,255,0.045);
    border: 1px solid rgba(255,255,255,0.085);
  }
  .card h3 {
    margin: 0 0 10px;
    font-size: 14px;
    color: var(--text);
    display:flex; align-items:center; gap:8px;
  }
  .subtle { color: rgba(231,236,255,0.55); font-size: 12px; }

  #uploadArea{
    border: 2px dashed rgba(125,249,255,0.22);
    border-radius: 14px;
    padding: 26px;
    text-align: center;
    cursor: pointer;
    transition: all 0.18s ease;
    box-shadow: inset 0 0 0 1px rgba(255,61,242,0.05);
  }
  #uploadArea:hover{
    border-color: rgba(125,249,255,0.55);
    background: rgba(125,249,255,0.05);
  }
  #uploadArea.dragover{
    border-color: rgba(255,61,242,0.75);
    background: rgba(255,61,242,0.06);
  }

  .doc-item{
    display:flex; gap: 10px; align-items:center;
    padding: 10px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.06);
    margin: 8px 0;
  }
  .doc-name{
    flex: 1;
    font-size: 12px;
    color: var(--text);
    overflow:hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .doc-item button{
    padding: 7px 10px;
    font-size: 12px;
    border-color: rgba(125,249,255,0.28);
  }

  .linked-doc{
    display:flex; align-items:center; gap:10px;
    padding: 10px;
    border-radius: 12px;
    border: 1px solid rgba(255,61,242,0.25);
    background: rgba(255,61,242,0.10);
    margin: 8px 0;
  }
  .linked-doc .doc-name{ font-size: 12px; }
  .linked-doc button{
    padding: 6px 10px;
    font-size: 12px;
    border-color: rgba(255,255,255,0.18);
  }

  /* fake “minimap-ish” hint: keep nav buttons visible + a tiny badge */
  #minimapHint{
    position: fixed;
    right: 12px;
    bottom: 12px;
    z-index: 11;
    padding: 8px 10px;
    border-radius: 12px;
    background: rgba(7,10,18,0.55);
    border: 1px solid rgba(125,249,255,0.18);
    color: rgba(231,236,255,0.75);
    font-size: 11px;
    pointer-events:none;
  }
  #minimapHint b{ color: var(--cyan); }
</style>

<div id="topbar">
  <div id="brand">
    <b>MAREHMAKOM</b>
    <span>Tron neon tree</span>
  </div>

  <input id="q" placeholder="Search title (e.g. Berakhot / ברכות / Shabbat / שבת)"/>
  <button id="btnSearch">Search</button>
  <button id="btnExpand" title="Expand clicked category node">Expand Selected</button>
  <button id="btnFocus" title="Focus clicked node">Focus</button>
  <button id="btnDocs" title="Open documents panel">📄 Docs</button>
  <div id="hint">Click node → upload/link</div>
</div>

<div id="sidebar">
  <div class="card">
    <h3>📤 Upload</h3>
    <div id="uploadArea">
      <div class="subtle">Drag & drop here<br/>or click to browse</div>
      <input type="file" id="fileInput" style="display:none;" accept=".pdf,.txt,.docx,.png,.jpg,.jpeg"/>
    </div>
    <div class="subtle" style="margin-top:10px;">
      Tip: pick a node first, then link the upload.
    </div>
  </div>

  <div class="card">
    <h3>🗃️ My docs</h3>
    <div id="documentsList" class="subtle">Loading…</div>
  </div>

  <div class="card" id="nodeCard" style="display:none;">
    <h3>📍 <span id="nodeTitle">No node</span></h3>
    <div id="nodeDocs" class="subtle">No documents linked.</div>
  </div>
</div>

<div id="log">Ready.</div>
<div id="minimapHint"><b>Hint:</b> use the built-in nav buttons (top-right) as your minimap/controls</div>

<script>
  // Provided by PyVis HTML:
  // var nodes = new vis.DataSet(...)
  // var edges = new vis.DataSet(...)
  // var network = new vis.Network(...)

  const expanded = new Set();
  let selectedNodeId = null;
  let selectedNodeTitle = null;

  function log(msg) {
    document.getElementById("log").textContent = msg;
  }

  async function fetchJSON(url, options = {}) {
    const r = await fetch(url, options);
    if (!r.ok) throw new Error("HTTP " + r.status);
    return await r.json();
  }

  function addNodesAndEdges(payload) {
    const newNodes = payload.nodes || [];
    const newEdges = payload.edges || [];

    for (const n of newNodes) {
      if (!nodes.get(n.id)) nodes.add(n);
      else nodes.update(n); // refresh style (e.g., “has docs” neon)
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
    const payload = await fetchJSON("/children?node_key=" + encodeURIComponent(nodeId));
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
    network.focus(first, { scale: 1.35, animation: { duration: 450 } });

    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  async function loadDocuments() {
    const payload = await fetchJSON("/documents");
    const docs = payload.documents || [];
    const el = document.getElementById("documentsList");

    if (!docs.length) {
      el.innerHTML = '<div class="subtle">No uploads yet.</div>';
      return;
    }

    el.innerHTML = docs.map(d => `
      <div class="doc-item">
        <div class="doc-name" title="${d.filename}">${d.filename}</div>
        <button onclick="linkDocument('${d.id}')">Link</button>
      </div>
    `).join("");
  }

  async function loadNodeDocs(nodeId) {
    const payload = await fetchJSON("/node-documents?node_key=" + encodeURIComponent(nodeId));
    const docs = payload.documents || [];
    const el = document.getElementById("nodeDocs");

    if (!docs.length) {
      el.innerHTML = '<div class="subtle">No documents linked.</div>';
      return;
    }

    el.innerHTML = docs.map(d => `
      <div class="linked-doc">
        <div class="doc-name" title="${d.filename}">📄 ${d.filename}</div>
        <button onclick="unlinkDocument('${d.id}', '${nodeId}')">Unlink</button>
      </div>
    `).join("");
  }

  async function uploadFile(file) {
    const fd = new FormData();
    fd.append("file", file);
    log("Uploading " + file.name + " …");
    await fetchJSON("/upload", { method: "POST", body: fd });
    log("✓ Uploaded: " + file.name);
    await loadDocuments();
  }

  async function linkDocument(docId) {
    if (!selectedNodeId) return log("Select a node first.");

    const fd = new FormData();
    fd.append("doc_id", docId);
    fd.append("node_key", selectedNodeId);
    fd.append("node_title", selectedNodeTitle || "");

    log("Linking doc → " + selectedNodeTitle + " …");
    await fetchJSON("/link", { method: "POST", body: fd });

    // mark node “hot” immediately
    const node = nodes.get(selectedNodeId);
    if (node) {
      nodes.update({
        id: selectedNodeId,
        color: {
          border: "#ff3df2",
          background: "#1b0f2a",
          highlight: { border: "#7df9ff", background: "#23113a" },
          hover: { border: "#7df9ff", background: "#23113a" }
        }
      });
    }

    log("✓ Linked.");
    await loadNodeDocs(selectedNodeId);
  }

  async function unlinkDocument(docId, nodeId) {
    await fetchJSON("/unlink?doc_id=" + encodeURIComponent(docId) + "&node_key=" + encodeURIComponent(nodeId),
                   { method: "DELETE" });
    log("✓ Unlinked.");
    await loadNodeDocs(nodeId);

    // we don’t auto-unhot on unlink (server truth will re-style on refresh/search/expand)
  }

  // Click handling (node selection)
  network.on("click", async function(params) {
    if (!params.nodes.length) return;
    selectedNodeId = params.nodes[0];
    const n = nodes.get(selectedNodeId);
    selectedNodeTitle = n?.label || selectedNodeId;

    log("Selected: " + selectedNodeTitle + " (" + selectedNodeId + ")");

    document.getElementById("nodeCard").style.display = "block";
    document.getElementById("nodeTitle").textContent = selectedNodeTitle;
    await loadNodeDocs(selectedNodeId);
  });

  // Topbar buttons
  document.getElementById("btnExpand").addEventListener("click", async () => {
    if (!selectedNodeId) return log("No node selected.");
    try { await expand(selectedNodeId); }
    catch(e) { log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", () => {
    if (!selectedNodeId) return log("No node selected.");
    network.focus(selectedNodeId, { scale: 1.2, animation: { duration: 350 } });
  });

  document.getElementById("btnSearch").addEventListener("click", async () => {
    const q = document.getElementById("q").value.trim();
    try { await searchTitles(q); }
    catch(e) { log("Search failed: " + e); }
  });

  document.getElementById("q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("btnSearch").click();
  });

  document.getElementById("btnDocs").addEventListener("click", () => {
    document.getElementById("sidebar").classList.toggle("open");
  });

  // Upload area wiring
  const uploadArea = document.getElementById("uploadArea");
  const fileInput = document.getElementById("fileInput");

  uploadArea.addEventListener("click", () => fileInput.click());
  uploadArea.addEventListener("dragover", (e) => {
    e.preventDefault();
    uploadArea.classList.add("dragover");
  });
  uploadArea.addEventListener("dragleave", () => uploadArea.classList.remove("dragover"));
  uploadArea.addEventListener("drop", async (e) => {
    e.preventDefault();
    uploadArea.classList.remove("dragover");
    const f = e.dataTransfer.files?.[0];
    if (!f) return;
    try { await uploadFile(f); }
    catch(err) { log("Upload failed: " + err); }
  });
  fileInput.addEventListener("change", async (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    try { await uploadFile(f); }
    catch(err) { log("Upload failed: " + err); }
  });

  // initial load
  loadDocuments().then(() => log("Ready. (Tip: open Docs panel → upload → select node → link)"));
</script>
"""
    return html.replace("</body>", inject + "\n</body>")


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------
def _norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


# ------------------------------------------------------------
# API endpoints
# ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return build_initial_html()


@app.get("/children")
def children(node_key: str = Query(..., description="Node id like root or Talmud>Bavli")):
    """
    NOTE: parameter is node_key (NOT node_id) to avoid shadowing the node_id() function.
    """
    parent = NODE_INDEX.get(node_key)
    if not parent:
        return JSONResponse({"parent": node_key, "nodes": [], "edges": [], "error": "unknown node_key"}, status_code=404)

    nodes_with_docs = LINKS.nodes_with_docs()
    kids = parent.get("children", []) or []
    nodes = [to_pyvis_node(k, node_id(k) in nodes_with_docs) for k in kids]
    edges = [edge_from_parent(parent, k) for k in kids]
    return {"parent": node_key, "nodes": nodes, "edges": edges}


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    # naive substring scan over TITLE_INDEX keys (~13k keys)
    hits_ids: List[str] = []
    for k in TITLE_INDEX.keys():
        if qn in _norm(k):
            hits_ids.extend(TITLE_INDEX[k])
            if len(hits_ids) >= 20:
                break

    # dedupe
    seen = set()
    hits_ids = [x for x in hits_ids if not (x in seen or seen.add(x))]

    nodes_with_docs = LINKS.nodes_with_docs()

    hits: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    for nid in hits_ids[:10]:
        n = NODE_INDEX.get(nid)
        if not n:
            continue

        hit_node = to_pyvis_node(n, nid in nodes_with_docs)
        hits.append({"id": hit_node["id"], "label": hit_node["label"]})
        nodes.append(hit_node)

        # include direct parent so graph can draw an edge
        path = n.get("path", [])
        if path:
            parent_path = path[:-1]
            if parent_path:
                parent_id = ">".join(parent_path)
                parent_node = NODE_INDEX.get(parent_id)
                if parent_node:
                    pn = to_pyvis_node(parent_node, parent_id in nodes_with_docs)
                    nodes.append(pn)
                    edges.append({"from": pn["id"], "to": hit_node["id"]})
            else:
                edges.append({"from": "root", "to": hit_node["id"]})

    # dedupe
    uniq_nodes = {n["id"]: n for n in nodes}
    uniq_edges = {(e["from"] + "->" + e["to"]): e for e in edges}

    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


@app.post("/upload")
async def upload_document(file: UploadFile = File(...)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty upload.")

    doc_id = hashlib.sha256(content).hexdigest()[:12]
    filename = file.filename or "untitled"

    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", filename).strip("_")
    if not safe_name:
        safe_name = "file"

    filepath = UPLOAD_DIR / f"{doc_id}_{safe_name}"
    filepath.write_bytes(content)

    LINKS.add_document(doc_id=doc_id, filename=filename, filepath=str(filepath))
    return {"id": doc_id, "filename": filename}


@app.get("/documents")
async def list_documents():
    return {"documents": LINKS.get_documents()}


@app.get("/node-documents")
async def node_documents(node_key: str = Query(...)):
    return {"documents": LINKS.get_node_documents(node_key)}


@app.post("/link")
async def link_document(
    doc_id: str = Form(...),
    node_key: str = Form(...),
    node_title: str = Form(...),
):
    LINKS.link_document_to_node(doc_id, node_key, node_title)
    return {"status": "linked"}


@app.delete("/unlink")
async def unlink_document(doc_id: str = Query(...), node_key: str = Query(...)):
    LINKS.unlink_document(doc_id, node_key)
    return {"status": "unlinked"}


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("pyvisV1:app", host="127.0.0.1", port=8000, reload=True)
