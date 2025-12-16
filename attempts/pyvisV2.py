"""
library_pyvis_server.py

MarehMakom “Tree of Life” explorer (PyVis + FastAPI) with:
✅ On-demand expansion (won’t choke on 6.5k+ books)
✅ Search (English/Hebrew)
✅ Upload + manual linking of user files to any node (no download button)
✅ Leaf-book “metadata panel” using Sefaria raw index endpoint
✅ Cyber / Tron-ish UI polish (glow, neon accents, glassy panels)

Run:
  pip install fastapi uvicorn pyvis python-multipart requests
  python library_pyvis_server.py

Open:
  http://127.0.0.1:8000
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests
from fastapi import FastAPI, File, Form, Query, UploadFile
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
BASE = "https://www.sefaria.org"
SEFARIA_INDEX_URL = f"{BASE}/api/index"
SEFARIA_RAW_INDEX_V2 = f"{BASE}/api/v2/raw/index"

CACHE_FILE = Path(__file__).with_name("sefaria_index.json")

UPLOAD_DIR = Path(__file__).with_name("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

LINKS_FILE = Path(__file__).with_name("document_links.json")

# Tiny in-memory cache for metadata calls
BOOK_META_CACHE: Dict[str, Dict[str, Any]] = {}

# ------------------------------------------------------------
# Document Links
# ------------------------------------------------------------
class DocumentLinksManager:
    """
    Persist:
      - documents: {doc_id -> {id, filename, path, uploaded_at, linked_nodes:[node_key,...]}}
      - node_links: {node_key -> {node_key, node_title, documents:[{id, filename, linked_at}]}}
    """
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.data = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.filepath.exists():
            try:
                return json.loads(self.filepath.read_text(encoding="utf-8"))
            except Exception:
                logger.exception("Failed reading %s; recreating.", self.filepath)
        return {"documents": {}, "node_links": {}}

    def _save(self) -> None:
        self.filepath.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_document(self, doc_id: str, filename: str, filepath: str) -> None:
        if doc_id not in self.data["documents"]:
            self.data["documents"][doc_id] = {
                "id": doc_id,
                "filename": filename,
                "filepath": filepath,
                "uploaded_at": datetime.now().isoformat(),
                "linked_nodes": [],
            }
            self._save()

    def list_documents(self) -> List[Dict[str, Any]]:
        # Return stable order: newest first
        docs = list(self.data["documents"].values())
        docs.sort(key=lambda d: d.get("uploaded_at", ""), reverse=True)
        return docs

    def link(self, doc_id: str, node_key: str, node_title: str) -> None:
        if doc_id not in self.data["documents"]:
            raise ValueError("Unknown doc_id")

        doc = self.data["documents"][doc_id]
        if node_key not in doc["linked_nodes"]:
            doc["linked_nodes"].append(node_key)

        if node_key not in self.data["node_links"]:
            self.data["node_links"][node_key] = {
                "node_key": node_key,
                "node_title": node_title,
                "documents": [],
            }

        nl = self.data["node_links"][node_key]
        if doc_id not in [x["id"] for x in nl["documents"]]:
            nl["documents"].append(
                {"id": doc_id, "filename": doc["filename"], "linked_at": datetime.now().isoformat()}
            )

        self._save()

    def unlink(self, doc_id: str, node_key: str) -> None:
        doc = self.data["documents"].get(doc_id)
        if doc and node_key in doc.get("linked_nodes", []):
            doc["linked_nodes"].remove(node_key)

        nl = self.data["node_links"].get(node_key)
        if nl:
            nl["documents"] = [x for x in nl["documents"] if x.get("id") != doc_id]
            # Optional cleanup: remove empty node buckets
            if not nl["documents"]:
                self.data["node_links"].pop(node_key, None)

        self._save()

    def node_documents(self, node_key: str) -> List[Dict[str, Any]]:
        nl = self.data["node_links"].get(node_key)
        return (nl or {}).get("documents", []) or []

    def nodes_with_docs(self) -> set[str]:
        return set(self.data.get("node_links", {}).keys())


LINKS = DocumentLinksManager(LINKS_FILE)

# ------------------------------------------------------------
# Tree normalization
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
        kids_raw = raw.get("contents", []) or []
        kids: List[TreeNode] = []
        for kr in kids_raw:
            kn = _normalize_node(kr, path)
            if kn is not None:
                kids.append(kn)
        return _make_category_node(title, he_title, path, kids)

    # Book node
    if "title" in raw:
        title = raw["title"]
        he_title = raw.get("heTitle")
        categories = raw.get("categories")
        if isinstance(categories, list) and categories:
            # ✅ MUST include title in path so IDs are unique and parent inference works
            path = categories + [title]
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
# ID + indexes
# ------------------------------------------------------------
def node_key(node: TreeNode) -> str:
    if node.get("type") == "root":
        return "root"
    path = node.get("path") or []
    return ">".join(path) if path else (node.get("title") or "")


def build_node_index(root: TreeNode) -> Dict[str, TreeNode]:
    idx: Dict[str, TreeNode] = {}

    def walk(n: TreeNode) -> None:
        idx[node_key(n)] = n
        for c in n.get("children", []) or []:
            walk(c)

    walk(root)
    return idx


def build_title_index(root: TreeNode) -> Dict[str, List[str]]:
    t: Dict[str, List[str]] = {}

    def add(key: Optional[str], nk: str) -> None:
        if not key:
            return
        t.setdefault(key, []).append(nk)

    def walk(n: TreeNode) -> None:
        nk = node_key(n)
        add(n.get("title"), nk)
        add(n.get("heTitle"), nk)
        for c in n.get("children", []) or []:
            walk(c)

    walk(root)
    return t


# ------------------------------------------------------------
# PyVis node/edge payload
# ------------------------------------------------------------
def to_pyvis_node(n: TreeNode, has_docs: bool = False) -> Dict[str, Any]:
    nk = node_key(n)
    ntype = n.get("type")
    title = n.get("title", "") or nk
    he = n.get("heTitle")
    path = n.get("path", [])

    tooltip = " > ".join(path) if path else title
    if he:
        tooltip = f"{tooltip}\n{he}"
    if has_docs:
        tooltip = f"📎 Linked docs\n{tooltip}"

    is_category = ntype in ("root", "category")

    # Neon-ish node colors for “linked” nodes
    # vis.js allows color objects: {background, border, highlight, hover}
    color = None
    if has_docs:
        color = {
            "background": "rgba(255, 86, 246, 0.20)",
            "border": "rgba(255, 86, 246, 0.95)",
            "highlight": {"background": "rgba(255, 86, 246, 0.30)", "border": "rgba(255, 160, 252, 1.0)"},
            "hover": {"background": "rgba(255, 86, 246, 0.26)", "border": "rgba(255, 160, 252, 1.0)"},
        }

    return {
        "id": nk,
        "label": title,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 16 if ntype == "root" else (12 if is_category else 7),
        "color": color,
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, str]:
    return {"from": node_key(parent), "to": node_key(child)}


# ------------------------------------------------------------
# Sefaria “raw index” -> compact structure
# ------------------------------------------------------------
def get_raw_index(title: str) -> Dict[str, Any]:
    # Sefaria uses underscores in many endpoints; also quote safely.
    title_url = quote(title.replace(" ", "_"), safe="()'_,:-")
    url = f"{SEFARIA_RAW_INDEX_V2}/{title_url}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.json()


def extract_book_structure(raw_index: Dict[str, Any]) -> Dict[str, Any]:
    schema = raw_index.get("schema") or {}
    section_names = schema.get("sectionNames") if isinstance(schema.get("sectionNames"), list) else []
    address_types = schema.get("addressTypes") if isinstance(schema.get("addressTypes"), list) else []
    depth = schema.get("depth")

    # “Alternate structures” are common for Tanakh (Parasha) etc.
    alt_structs = raw_index.get("alt_structs") or raw_index.get("alternate_structures")
    has_alt_structs = bool(alt_structs)

    # Don’t ship schema.nodes tree (it can be big) — just hint existence
    has_schema_nodes = isinstance(schema.get("nodes"), list) and len(schema.get("nodes")) > 0

    return {
        "title": raw_index.get("title"),
        "heTitle": raw_index.get("heTitle"),
        "categories": raw_index.get("categories", []),
        "depth": depth,
        "sectionNames": section_names,
        "addressTypes": address_types,
        "hasAltStructs": has_alt_structs,
        "hasSchemaNodes": has_schema_nodes,
    }


# ------------------------------------------------------------
# FastAPI app + indexes
# ------------------------------------------------------------
app = FastAPI(title="MarehMakom Tree of Life (PyVis)")

LIB_TREE = build_library_tree()
NODE_INDEX = build_node_index(LIB_TREE)
TITLE_INDEX = build_title_index(LIB_TREE)


# ------------------------------------------------------------
# HTML builder
# ------------------------------------------------------------
def build_initial_html() -> str:
    net = Network(
        height="92vh",
        width="100%",
        directed=True,
        bgcolor="#070A14",
        font_color="#EAF0FF",
        cdn_resources="in_line",
    )

    # Keep physics light
    net.set_options(
        """
        {
          "interaction": {
            "hover": true,
            "navigationButtons": true,
            "keyboard": true,
            "multiselect": false
          },
          "physics": {
            "enabled": true,
            "stabilization": { "iterations": 140 },
            "barnesHut": {
              "gravitationalConstant": -11000,
              "springLength": 125,
              "springConstant": 0.055,
              "damping": 0.22,
              "avoidOverlap": 0.25
            }
          },
          "nodes": {
            "font": { "size": 14, "face": "ui-sans-serif, system-ui" },
            "borderWidth": 1
          },
          "edges": {
            "arrows": { "to": { "enabled": true, "scaleFactor": 0.55 } },
            "smooth": { "type": "dynamic" },
            "color": { "color": "rgba(120, 190, 255, 0.55)", "highlight": "rgba(170, 240, 255, 0.9)" },
            "width": 1.2
          },
          "groups": {
            "root":     { "shape": "dot" },
            "category": { "shape": "dot" },
            "book":     { "shape": "box", "font": { "size": 12 } }
          }
        }
        """
    )

    nodes_with_docs = LINKS.nodes_with_docs()

    # Root + top-level only
    rn = to_pyvis_node(LIB_TREE, has_docs=("root" in nodes_with_docs))
    net.add_node(rn["id"], **{k: v for k, v in rn.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = rn["data"]

    for child in LIB_TREE.get("children", []) or []:
        ck = node_key(child)
        cn = to_pyvis_node(child, has_docs=(ck in nodes_with_docs))
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"])

    html = net.generate_html()

    inject = r"""
<style>
  :root{
    --bg:#070A14;
    --panel: rgba(12, 18, 40, 0.70);
    --panel2: rgba(12, 18, 40, 0.88);
    --stroke: rgba(140, 190, 255, 0.18);
    --stroke2: rgba(255, 86, 246, 0.35);
    --text:#EAF0FF;
    --muted: rgba(234,240,255,0.70);
    --cyan: rgba(90, 220, 255, 0.95);
    --pink: rgba(255, 86, 246, 0.95);
    --glow: 0 0 18px rgba(90,220,255,0.22), 0 0 30px rgba(255,86,246,0.12);
  }
  body { margin: 0; background: var(--bg); font-family: ui-sans-serif, system-ui; overflow: hidden; }
  /* faint grid */
  body:before{
    content:"";
    position:fixed; inset:0;
    background:
      linear-gradient(to right, rgba(255,255,255,0.035) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(255,255,255,0.03) 1px, transparent 1px);
    background-size: 42px 42px;
    opacity: 0.25;
    pointer-events:none;
  }
  #topbar {
    position: fixed; top: 0; left: 0; right: 0;
    z-index: 10;
    display: flex; gap: 10px; align-items: center;
    padding: 10px 12px;
    background: var(--panel);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--stroke);
    box-shadow: var(--glow);
  }
  #q {
    width: 420px; max-width: 48vw;
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid var(--stroke);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    outline: none;
  }
  .btn {
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid var(--stroke);
    background: rgba(255,255,255,0.07);
    color: var(--text);
    cursor: pointer;
    transition: transform .08s ease, border-color .12s ease;
    user-select:none;
  }
  .btn:hover { border-color: rgba(90,220,255,0.45); }
  .btn:active { transform: translateY(1px); }
  #hint { color: var(--muted); font-size: 12px; margin-left: auto; }
  #log {
    position: fixed; bottom: 12px; left: 12px;
    z-index: 10;
    max-width: 560px;
    padding: 10px 12px;
    border-radius: 14px;
    background: rgba(255,255,255,0.06);
    border: 1px solid var(--stroke);
    color: rgba(234,240,255,0.86);
    font-size: 12px;
    white-space: pre-wrap;
    box-shadow: var(--glow);
  }

  /* Right “glass” drawer */
  #drawer {
    position: fixed; top: 0; right: 0; bottom: 0;
    width: 420px; max-width: 90vw;
    z-index: 9;
    background: var(--panel2);
    backdrop-filter: blur(14px);
    border-left: 1px solid var(--stroke);
    transform: translateX(100%);
    transition: transform .22s ease;
    box-shadow: var(--glow);
    display: flex;
    flex-direction: column;
  }
  #drawer.open { transform: translateX(0); }
  #drawerHeader{
    padding: 64px 16px 10px;
    border-bottom: 1px solid var(--stroke);
    display:flex; align-items:center; justify-content:space-between;
    gap: 10px;
  }
  #drawerTitle{
    font-size: 13px;
    color: var(--muted);
    letter-spacing: 0.06em;
    text-transform: uppercase;
  }
  .pill{
    padding: 6px 10px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.06);
    color: rgba(234,240,255,0.80);
    font-size: 12px;
  }

  #drawerBody{
    padding: 14px 16px 16px;
    overflow:auto;
  }

  .section{
    margin-bottom: 14px;
    padding: 12px;
    border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.05);
  }
  .section h3{
    margin: 0 0 8px;
    font-size: 14px;
    color: var(--text);
    display:flex; align-items:center; gap:8px;
  }
  .sub{
    font-size: 12px;
    color: var(--muted);
    margin: 0 0 10px;
    line-height: 1.35;
  }

  #uploadArea{
    border: 1px dashed rgba(90,220,255,0.45);
    border-radius: 14px;
    padding: 18px;
    cursor: pointer;
    text-align:center;
    color: rgba(234,240,255,0.78);
    background: rgba(90,220,255,0.05);
  }
  #uploadArea.dragover{
    border-color: rgba(255,86,246,0.65);
    background: rgba(255,86,246,0.08);
  }

  .docRow{
    display:flex; gap:10px; align-items:center;
    padding: 10px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(0,0,0,0.14);
    margin: 8px 0;
  }
  .docName{
    flex:1;
    font-size: 12px;
    color: rgba(234,240,255,0.90);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .miniBtn{
    padding: 7px 10px;
    border-radius: 10px;
    border: 1px solid rgba(255,255,255,0.12);
    background: rgba(255,255,255,0.06);
    color: rgba(234,240,255,0.92);
    cursor:pointer;
    font-size: 12px;
  }
  .miniBtn:hover{ border-color: rgba(90,220,255,0.45); }

  .metaGrid{
    display:grid;
    grid-template-columns: 1fr;
    gap: 8px;
    margin-top: 8px;
  }
  .kv{
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(0,0,0,0.14);
    padding: 10px;
    border-radius: 12px;
    font-size: 12px;
    color: rgba(234,240,255,0.86);
    line-height: 1.35;
  }
  .kv b{ color: rgba(234,240,255,0.98); }
  .warn{
    border-color: rgba(255, 190, 90, 0.40);
    background: rgba(255, 190, 90, 0.08);
  }
</style>

<div id="topbar">
  <input id="q" placeholder="Search title (e.g. Berakhot / ברכות / Shabbat / שבת)"/>
  <button class="btn" id="btnSearch">Search</button>
  <button class="btn" id="btnExpand" title="Expand selected category node">Expand</button>
  <button class="btn" id="btnFocus" title="Focus selected node">Focus</button>
  <button class="btn" id="btnDrawer" title="Upload + Link">Link Panel</button>
  <div id="hint">Click a node → Expand / Link</div>
</div>

<div id="drawer">
  <div id="drawerHeader">
    <div>
      <div id="drawerTitle">MarehMakom · Link Panel</div>
      <div class="pill" id="selPill">No node selected</div>
    </div>
    <button class="btn" id="btnCloseDrawer">Close</button>
  </div>
  <div id="drawerBody">
    <div class="section">
      <h3>📤 Upload</h3>
      <p class="sub">Drop a PDF/txt/docx. Then select a node and press “Link”.</p>
      <div id="uploadArea">
        <div style="opacity:.9;">Drag & drop here</div>
        <div style="opacity:.65; font-size:12px; margin-top:6px;">or click to browse</div>
        <input type="file" id="fileInput" style="display:none;" accept=".pdf,.txt,.docx"/>
      </div>
    </div>

    <div class="section">
      <h3>📚 My uploads</h3>
      <div id="docsList" class="sub">Loading…</div>
    </div>

    <div class="section">
      <h3>📎 Linked to selected node</h3>
      <div id="nodeDocs" class="sub">Select a node to view links.</div>
    </div>

    <div class="section">
      <h3>📘 Book metadata</h3>
      <div id="bookMeta" class="sub">Select a leaf-book node to preview structure.</div>
    </div>
  </div>
</div>

<div id="log">Ready.</div>

<script>
  // Provided by PyVis:
  //   var nodes = new vis.DataSet(...)
  //   var edges = new vis.DataSet(...)
  //   var network = new vis.Network(...)

  const expanded = new Set();
  let selectedNodeKey = null;
  let selectedNodeLabel = null;
  let selectedNodeType = null;

  function log(msg) {
    document.getElementById("log").textContent = msg;
  }

  function setSelectedUI() {
    const pill = document.getElementById("selPill");
    if (!selectedNodeKey) {
      pill.textContent = "No node selected";
      return;
    }
    pill.textContent = (selectedNodeLabel || selectedNodeKey) + "  ·  " + (selectedNodeType || "?");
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
      else {
        // keep server-authoritative color (for “has docs” neon)
        if (n.color) nodes.update({id: n.id, color: n.color});
      }
    }

    const existing = new Set(edges.get().map(e => (e.from + "->" + e.to)));
    const toAdd = [];
    for (const e of newEdges) {
      const key = e.from + "->" + e.to;
      if (!existing.has(key)) toAdd.push(e);
    }
    if (toAdd.length) edges.add(toAdd);
  }

  async function expand(nodeKey) {
    if (!nodeKey) return;
    if (expanded.has(nodeKey)) return log("Already expanded: " + nodeKey);

    log("Expanding: " + nodeKey + " …");
    const payload = await fetchJSON("/children?node_key=" + encodeURIComponent(nodeKey));
    addNodesAndEdges(payload);
    expanded.add(nodeKey);
    log("Expanded " + nodeKey + " (+" + (payload.nodes?.length || 0) + " nodes)");
  }

  function _norm(s) {
    return (s || "").trim().toLowerCase().replace(/\s+/g, " ");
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
    network.focus(first, { scale: 1.3, animation: { duration: 450 } });
    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  // ---------- Documents ----------
  async function loadDocuments() {
    const el = document.getElementById("docsList");
    const data = await fetchJSON("/documents");
    const docs = data.documents || [];
    if (!docs.length) {
      el.innerHTML = '<div class="sub">No uploads yet.</div>';
      return;
    }
    el.innerHTML = docs.map(d => `
      <div class="docRow">
        <div class="docName" title="${d.filename}">${d.filename}</div>
        <button class="miniBtn" onclick="linkDoc('${d.id}')">Link</button>
      </div>
    `).join("");
  }

  async function loadNodeDocs(nodeKey) {
    const el = document.getElementById("nodeDocs");
    if (!nodeKey) {
      el.innerHTML = '<div class="sub">Select a node to view links.</div>';
      return;
    }
    const data = await fetchJSON("/node-documents?node_key=" + encodeURIComponent(nodeKey));
    const docs = data.documents || [];
    if (!docs.length) {
      el.innerHTML = '<div class="sub">No docs linked to this node.</div>';
      return;
    }
    el.innerHTML = docs.map(d => `
      <div class="docRow">
        <div class="docName" title="${d.filename}">📎 ${d.filename}</div>
        <button class="miniBtn" onclick="unlinkDoc('${d.id}','${nodeKey}')">Unlink</button>
      </div>
    `).join("");
  }

  async function linkDoc(docId) {
    if (!selectedNodeKey) return log("Select a node first.");
    const fd = new FormData();
    fd.append("doc_id", docId);
    fd.append("node_key", selectedNodeKey);
    fd.append("node_title", selectedNodeLabel || selectedNodeKey);

    log("Linking…");
    await fetchJSON("/link", { method: "POST", body: fd });
    log("Linked ✓  " + (selectedNodeLabel || selectedNodeKey));

    await loadNodeDocs(selectedNodeKey);

    // Neon-highlight selected node locally (server will also do this on next fetch)
    const cur = nodes.get(selectedNodeKey);
    if (cur) {
      nodes.update({
        id: selectedNodeKey,
        color: {
          background: "rgba(255, 86, 246, 0.20)",
          border: "rgba(255, 86, 246, 0.95)",
          highlight: { background: "rgba(255, 86, 246, 0.30)", border: "rgba(255, 160, 252, 1.0)" },
          hover: { background: "rgba(255, 86, 246, 0.26)", border: "rgba(255, 160, 252, 1.0)" }
        }
      });
    }
  }

  async function unlinkDoc(docId, nodeKey) {
    log("Unlinking…");
    await fetchJSON("/unlink?doc_id=" + encodeURIComponent(docId) + "&node_key=" + encodeURIComponent(nodeKey), { method: "DELETE" });
    log("Unlinked ✓");
    await loadNodeDocs(nodeKey);

    // If this node now has 0 docs, clear its “linked” glow in UI (soft)
    const data = await fetchJSON("/node-documents?node_key=" + encodeURIComponent(nodeKey));
    if ((data.documents || []).length === 0) {
      const cur = nodes.get(nodeKey);
      if (cur) nodes.update({ id: nodeKey, color: null });
    }
  }

  async function uploadFile(file) {
    const fd = new FormData();
    fd.append("file", file);
    log("Uploading " + file.name + " …");
    await fetchJSON("/upload", { method: "POST", body: fd });
    log("Uploaded ✓  " + file.name);
    await loadDocuments();
  }

  // ---------- Book metadata ----------
  async function loadBookMeta(nodeKey) {
    const el = document.getElementById("bookMeta");
    el.innerHTML = '<div class="sub">Loading metadata…</div>';
    try {
      const data = await fetchJSON("/book-metadata?node_key=" + encodeURIComponent(nodeKey));
      if (data.error) {
        el.innerHTML = '<div class="sub">' + data.error + '</div>';
        return;
      }

      const cats = (data.categories || []).join(" > ");
      const depth = (data.depth === null || data.depth === undefined) ? "?" : data.depth;
      const sections = (data.sectionNames || []).join(" • ") || "(none)";
      const addrs = (data.addressTypes || []).join(" • ") || "(none)";

      const warnAlt = data.hasAltStructs ? "warn" : "";
      const warnSchema = data.hasSchemaNodes ? "warn" : "";

      el.innerHTML = `
        <div class="metaGrid">
          <div class="kv"><b>Title</b>: ${data.title || ""}<br/><b>Hebrew</b>: ${data.heTitle || ""}</div>
          <div class="kv"><b>Categories</b>: ${cats || "(none)"}</div>
          <div class="kv"><b>Depth</b>: ${depth}<br/><b>Section Names</b>: ${sections}<br/><b>Address Types</b>: ${addrs}</div>
          <div class="kv ${warnAlt}"><b>Alt Structures</b>: ${data.hasAltStructs ? "YES (special navigation exists)" : "no"}</div>
          <div class="kv ${warnSchema}"><b>Complex Schema Nodes</b>: ${data.hasSchemaNodes ? "YES (sub-schemas exist)" : "no"}</div>
        </div>
      `;
    } catch (e) {
      el.innerHTML = '<div class="sub">Metadata fetch failed: ' + e + '</div>';
    }
  }

  // ---------- Click handling ----------
  network.on("click", async function(params) {
    if (!params.nodes.length) return;
    selectedNodeKey = params.nodes[0];
    const n = nodes.get(selectedNodeKey) || {};
    selectedNodeLabel = n.label || selectedNodeKey;
    selectedNodeType = (n.data && n.data.type) ? n.data.type : n.group;

    setSelectedUI();
    await loadNodeDocs(selectedNodeKey);

    // Only show metadata for leaf-book nodes
    if (selectedNodeType === "book") await loadBookMeta(selectedNodeKey);
    else document.getElementById("bookMeta").innerHTML = '<div class="sub">Select a leaf-book node to preview structure.</div>';

    log("Selected: " + selectedNodeLabel + " (" + selectedNodeKey + ")");
  });

  // ---------- Buttons ----------
  document.getElementById("btnExpand").addEventListener("click", async () => {
    if (!selectedNodeKey) return log("No node selected.");
    try { await expand(selectedNodeKey); } catch (e) { log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", () => {
    if (!selectedNodeKey) return log("No node selected.");
    network.focus(selectedNodeKey, { scale: 1.2, animation: { duration: 350 } });
  });

  document.getElementById("btnSearch").addEventListener("click", async () => {
    const q = document.getElementById("q").value.trim();
    try { await searchTitles(q); } catch (e) { log("Search failed: " + e); }
  });

  document.getElementById("q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("btnSearch").click();
  });

  // Drawer
  function toggleDrawer(on) {
    const d = document.getElementById("drawer");
    if (on === undefined) d.classList.toggle("open");
    else d.classList.toggle("open", !!on);
  }
  document.getElementById("btnDrawer").addEventListener("click", () => toggleDrawer());
  document.getElementById("btnCloseDrawer").addEventListener("click", () => toggleDrawer(false));

  // Upload UI
  const uploadArea = document.getElementById("uploadArea");
  const fileInput = document.getElementById("fileInput");

  uploadArea.addEventListener("click", () => fileInput.click());
  uploadArea.addEventListener("dragover", (e) => { e.preventDefault(); uploadArea.classList.add("dragover"); });
  uploadArea.addEventListener("dragleave", () => uploadArea.classList.remove("dragover"));
  uploadArea.addEventListener("drop", async (e) => {
    e.preventDefault();
    uploadArea.classList.remove("dragover");
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f) return;
    try { await uploadFile(f); } catch (err) { log("Upload failed: " + err); }
  });

  fileInput.addEventListener("change", async (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    try { await uploadFile(f); } catch (err) { log("Upload failed: " + err); }
  });

  // Init
  loadDocuments();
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


def _safe_filename(name: str) -> str:
    # Keep simple: remove path separators
    name = name.replace("/", "_").replace("\\", "_").strip()
    return name or "untitled"


# ------------------------------------------------------------
# API endpoints
# ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return build_initial_html()


@app.get("/children")
def children(node_key_param: str = Query(..., alias="node_key", description="Node key like Tanakh or Tanakh>Torah")):
    parent = NODE_INDEX.get(node_key_param)
    if not parent:
        return JSONResponse(
            {"parent": node_key_param, "nodes": [], "edges": [], "error": "unknown node_key"},
            status_code=404,
        )

    nodes_with_docs = LINKS.nodes_with_docs()
    kids = parent.get("children", []) or []
    nodes = [to_pyvis_node(k, has_docs=(node_key(k) in nodes_with_docs)) for k in kids]
    edges = [edge_from_parent(parent, k) for k in kids]
    return {"parent": node_key_param, "nodes": nodes, "edges": edges}


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    # substring scan over TITLE_INDEX keys (~13k keys)
    hits_keys: List[str] = []
    for k in TITLE_INDEX.keys():
        if qn in _norm(k):
            hits_keys.extend(TITLE_INDEX[k])
            if len(hits_keys) >= 20:
                break

    # dedupe
    seen = set()
    hits_keys = [x for x in hits_keys if not (x in seen or seen.add(x))]

    nodes_with_docs = LINKS.nodes_with_docs()

    hits: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    for nk in hits_keys[:10]:
        n = NODE_INDEX.get(nk)
        if not n:
            continue

        hn = to_pyvis_node(n, has_docs=(nk in nodes_with_docs))
        hits.append({"id": hn["id"], "label": hn["label"]})
        nodes.append(hn)

        path = n.get("path", [])
        if path:
            parent_path = path[:-1]
            if parent_path:
                pk = ">".join(parent_path)
                pn = NODE_INDEX.get(pk)
                if pn:
                    pnode = to_pyvis_node(pn, has_docs=(pk in nodes_with_docs))
                    nodes.append(pnode)
                    edges.append({"from": pnode["id"], "to": hn["id"]})
            else:
                edges.append({"from": "root", "to": hn["id"]})

    # dedupe nodes/edges
    uniq_nodes = {n["id"]: n for n in nodes}
    uniq_edges = {(e["from"] + "->" + e["to"]): e for e in edges}

    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


@app.get("/book-metadata")
def book_metadata(node_key_param: str = Query(..., alias="node_key")):
    n = NODE_INDEX.get(node_key_param)
    if not n:
        return JSONResponse({"error": "unknown node_key"}, status_code=404)
    if n.get("type") != "book":
        return {"error": "node is not a book leaf"}

    title = n.get("title")
    if not title:
        return {"error": "book node missing title"}

    # Cache by title
    if title in BOOK_META_CACHE:
        return BOOK_META_CACHE[title]

    try:
        raw = get_raw_index(title)
        compact = extract_book_structure(raw)
        BOOK_META_CACHE[title] = compact
        return compact
    except requests.HTTPError as e:
        return JSONResponse({"error": f"Sefaria raw index lookup failed for '{title}': {e}"}, status_code=502)
    except Exception as e:
        logger.exception("book_metadata error")
        return JSONResponse({"error": f"metadata error: {e}"}, status_code=500)


# ---------- Manual linking ----------
@app.get("/documents")
def documents():
    return {"documents": LINKS.list_documents()}


@app.get("/node-documents")
def node_documents(node_key_param: str = Query(..., alias="node_key")):
    return {"documents": LINKS.node_documents(node_key_param)}


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    content = await file.read()
    doc_id = hashlib.sha256(content).hexdigest()[:12]
    filename = _safe_filename(file.filename or "untitled")

    out_path = UPLOAD_DIR / f"{doc_id}_{filename}"
    out_path.write_bytes(content)

    LINKS.add_document(doc_id=doc_id, filename=filename, filepath=str(out_path))
    return {"id": doc_id, "filename": filename}


@app.post("/link")
async def link(
    doc_id: str = Form(...),
    node_key_param: str = Form(..., alias="node_key"),
    node_title: str = Form(""),
):
    LINKS.link(doc_id=doc_id, node_key=node_key_param, node_title=node_title or node_key_param)
    return {"status": "linked"}


@app.delete("/unlink")
async def unlink(
    doc_id: str = Query(...),
    node_key_param: str = Query(..., alias="node_key"),
):
    LINKS.unlink(doc_id=doc_id, node_key=node_key_param)
    return {"status": "unlinked"}


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("pyvisV2:app", host="127.0.0.1", port=8000, reload=True)
