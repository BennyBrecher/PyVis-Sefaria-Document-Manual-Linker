"""
library_pyvis_server.py

Interactive “Tree of Life” explorer for Sefaria using PyVis + FastAPI,
with ON-DEMAND expansion (so it won’t choke on ~6.5k books),
PLUS: file upload + manual linking of uploaded docs to any node.

Run:
  pip install fastapi uvicorn pyvis python-multipart
  python library_pyvis_server.py
Then open:
  http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import logging
import re
import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
from fastapi import FastAPI, Query, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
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
# Document link persistence
# ------------------------------------------------------------
class DocumentLinksManager:
    """
    JSON schema:
      {
        "documents": {
          "<doc_id>": { id, filename, filepath, uploaded_at, linked_nodes: [node_id...] }
        },
        "node_links": {
          "<node_id>": { node_id, documents: [ {id, filename, linked_at} ... ] }
        }
      }
    """
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.links = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.filepath.exists():
            return json.loads(self.filepath.read_text(encoding="utf-8"))
        return {"documents": {}, "node_links": {}}

    def _save(self) -> None:
        self.filepath.write_text(json.dumps(self.links, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_document(self, doc_id: str, filename: str, filepath: str) -> None:
        docs = self.links["documents"]
        if doc_id not in docs:
            docs[doc_id] = {
                "id": doc_id,
                "filename": filename,
                "filepath": filepath,
                "uploaded_at": datetime.now().isoformat(),
                "linked_nodes": [],
            }
            self._save()

    def get_documents(self) -> List[Dict[str, Any]]:
        return list(self.links["documents"].values())

    def get_document(self, doc_id: str) -> Optional[Dict[str, Any]]:
        return self.links["documents"].get(doc_id)

    def link(self, doc_id: str, node_id: str) -> None:
        doc = self.links["documents"].get(doc_id)
        if not doc:
            raise ValueError("Document not found")

        if node_id not in doc["linked_nodes"]:
            doc["linked_nodes"].append(node_id)

        node_links = self.links["node_links"].setdefault(node_id, {"node_id": node_id, "documents": []})
        if doc_id not in [d["id"] for d in node_links["documents"]]:
            node_links["documents"].append(
                {"id": doc_id, "filename": doc["filename"], "linked_at": datetime.now().isoformat()}
            )

        self._save()

    def unlink(self, doc_id: str, node_id: str) -> None:
        doc = self.links["documents"].get(doc_id)
        if doc and node_id in doc["linked_nodes"]:
            doc["linked_nodes"].remove(node_id)

        node_links = self.links["node_links"].get(node_id)
        if node_links:
            node_links["documents"] = [d for d in node_links["documents"] if d["id"] != doc_id]
            if not node_links["documents"]:
                # clean empty node bucket
                self.links["node_links"].pop(node_id, None)

        self._save()

    def get_node_documents(self, node_id: str) -> List[Dict[str, Any]]:
        return (self.links["node_links"].get(node_id) or {}).get("documents", [])

    def nodes_with_docs(self) -> set[str]:
        return set(self.links["node_links"].keys())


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

        # ✅ IMPORTANT: include title so IDs don’t collide with category paths
        categories = raw.get("categories")
        if isinstance(categories, list) and categories:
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
# PyVis node payload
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
        tooltip = f"📄 {tooltip}"

    is_category = ntype in ("root", "category")

    # minimal highlight without changing your whole styling
    color = None
    if has_docs:
        color = {"background": "#ff3df2", "border": "#00fff0"} if is_category else {"background": "#1a2040", "border": "#ff3df2"}

    return {
        "id": nid,
        "label": title if title else nid,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 16 if ntype == "root" else (12 if is_category else 7),
        "color": color,
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, str]:
    return {"from": node_id(parent), "to": node_id(child)}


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
        bgcolor="#0b1020",
        font_color="#e7ecff",
        cdn_resources="in_line",
    )

    net.set_options(
        """
        {
          "interaction": { "hover": true, "navigationButtons": true, "keyboard": true },
          "physics": {
            "enabled": true,
            "stabilization": { "iterations": 150 },
            "barnesHut": { "gravitationalConstant": -12000, "springLength": 120, "springConstant": 0.06 }
          },
          "edges": {
            "arrows": { "to": { "enabled": true, "scaleFactor": 0.6 } },
            "smooth": { "type": "dynamic" }
          },
          "groups": {
            "root": { "shape": "dot" },
            "category": { "shape": "dot" },
            "book": { "shape": "box" }
          }
        }
        """
    )

    nodes_with_docs = LINKS.nodes_with_docs()

    root_node = to_pyvis_node(LIB_TREE, "root" in nodes_with_docs)
    net.add_node(root_node["id"], **{k: v for k, v in root_node.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = root_node["data"]

    for child in LIB_TREE.get("children", []):
        cn = to_pyvis_node(child, node_id(child) in nodes_with_docs)
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"])

    html = net.generate_html()

    inject = r"""
<style>
  body { margin: 0; background: #0b1020; font-family: ui-sans-serif, system-ui; }
  #topbar {
    position: fixed; top: 0; left: 0; right: 0;
    z-index: 10;
    display: flex; gap: 10px; align-items: center;
    padding: 10px 12px;
    background: rgba(10, 14, 30, 0.72);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }
  #q {
    width: 420px; max-width: 55vw;
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.06);
    color: #e7ecff;
    outline: none;
  }
  .btn {
    padding: 10px 12px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.08);
    color: #e7ecff;
    cursor: pointer;
    white-space: nowrap;
  }
  #hint {
    color: rgba(231,236,255,0.72);
    font-size: 12px;
    margin-left: auto;
  }
  #log {
    position: fixed; bottom: 12px; left: 12px;
    z-index: 10;
    max-width: 520px;
    padding: 10px 12px;
    border-radius: 14px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.10);
    color: rgba(231,236,255,0.85);
    font-size: 12px;
    white-space: pre-wrap;
  }

  /* Docs drawer (kept visually consistent with your UI) */
  #drawer {
    position: fixed; top: 0; right: 0; bottom: 0;
    width: 360px;
    transform: translateX(102%);
    transition: transform 0.22s ease;
    z-index: 11;
    background: rgba(10, 14, 30, 0.88);
    backdrop-filter: blur(10px);
    border-left: 1px solid rgba(255,255,255,0.08);
    padding: 64px 14px 14px;
    overflow-y: auto;
  }
  #drawer.open { transform: translateX(0); }
  .card {
    background: rgba(255,255,255,0.05);
    border: 1px solid rgba(255,255,255,0.10);
    border-radius: 14px;
    padding: 12px;
    margin-bottom: 12px;
  }
  .card h3 { margin: 0 0 10px; font-size: 14px; color: rgba(231,236,255,0.92); }
  #uploadZone {
    border: 2px dashed rgba(255,255,255,0.18);
    border-radius: 14px;
    padding: 18px;
    text-align: center;
    cursor: pointer;
    color: rgba(231,236,255,0.75);
  }
  #uploadZone.drag { border-color: rgba(0,255,240,0.55); background: rgba(0,255,240,0.07); }
  .docRow {
    display: flex; gap: 8px; align-items: center;
    padding: 8px 8px;
    border-radius: 12px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.04);
    margin-bottom: 8px;
  }
  .docName {
    flex: 1;
    font-size: 12px;
    color: rgba(231,236,255,0.88);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .miniBtn {
    padding: 6px 10px;
    border-radius: 10px;
    border: 1px solid rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.08);
    color: #e7ecff;
    cursor: pointer;
    font-size: 12px;
  }
  .pill {
    display:inline-block;
    padding: 4px 8px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.12);
    color: rgba(231,236,255,0.74);
    font-size: 11px;
    margin-bottom: 8px;
  }
</style>

<div id="topbar">
  <input id="q" placeholder="Search title (e.g. Berakhot / ברכות / Shabbat / שבת)"/>
  <button class="btn" id="btnSearch">Search</button>
  <button class="btn" id="btnExpand" title="Expand clicked category node">Expand Selected</button>
  <button class="btn" id="btnFocus" title="Focus clicked node">Focus</button>
  <button class="btn" id="btnDocs" title="Upload & link docs">Docs</button>
  <div id="hint">Select a node → Expand / Focus / Link a doc</div>
</div>

<div id="drawer">
  <div class="card">
    <h3>📤 Upload</h3>
    <div id="uploadZone">
      Drag & drop a file here<br/>or click to browse
      <input id="fileInput" type="file" style="display:none" />
    </div>
  </div>

  <div class="card">
    <h3>📍 Selected Node</h3>
    <div class="pill" id="selNodePill">None</div>
    <div style="font-size:12px;color:rgba(231,236,255,0.65);margin-bottom:8px;">
      Link any uploaded doc to the selected node.
    </div>
    <div id="nodeDocs"></div>
  </div>

  <div class="card">
    <h3>📚 My Documents</h3>
    <div id="docsList"></div>
  </div>
</div>

<div id="log">Ready.</div>

<script>
  const expanded = new Set();
  let selectedNodeId = null;
  let selectedNodeLabel = null;

  function log(msg) { document.getElementById("log").textContent = msg; }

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
        // allow server-driven highlight updates
        if (n.color) nodes.update({ id: n.id, color: n.color, title: n.title });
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
    network.focus(first, { scale: 1.3, animation: { duration: 450 } });
    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  // ---------------- Docs drawer ----------------
  const drawer = document.getElementById("drawer");
  document.getElementById("btnDocs").addEventListener("click", () => {
    drawer.classList.toggle("open");
  });

  function setSelected(nodeId) {
    selectedNodeId = nodeId;
    const n = nodes.get(nodeId);
    selectedNodeLabel = n?.label || nodeId;
    document.getElementById("selNodePill").textContent = selectedNodeLabel;
    loadNodeDocs();
  }

  async function loadDocsList() {
    const data = await fetchJSON("/documents");
    const docs = data.documents || [];
    const el = document.getElementById("docsList");

    if (!docs.length) {
      el.innerHTML = '<div style="color:rgba(231,236,255,0.55);font-size:12px;">No uploads yet.</div>';
      return;
    }

    el.innerHTML = docs.map(d => `
      <div class="docRow">
        <div class="docName" title="${d.filename}">${d.filename}</div>
        <button class="miniBtn" onclick="downloadDoc('${d.id}')">DL</button>
        <button class="miniBtn" onclick="linkDoc('${d.id}')">Link</button>
      </div>
    `).join("");
  }

  async function loadNodeDocs() {
    const el = document.getElementById("nodeDocs");
    if (!selectedNodeId) {
      el.innerHTML = '<div style="color:rgba(231,236,255,0.55);font-size:12px;">Select a node in the graph.</div>';
      return;
    }
    const data = await fetchJSON("/node-documents?node_id=" + encodeURIComponent(selectedNodeId));
    const docs = data.documents || [];
    if (!docs.length) {
      el.innerHTML = '<div style="color:rgba(231,236,255,0.55);font-size:12px;">No docs linked here.</div>';
      return;
    }
    el.innerHTML = docs.map(d => `
      <div class="docRow" style="border-color:rgba(255,61,242,0.22);">
        <div class="docName">📄 ${d.filename}</div>
        <button class="miniBtn" onclick="unlinkDoc('${d.id}')">Unlink</button>
      </div>
    `).join("");
  }

  window.linkDoc = async function(docId) {
    if (!selectedNodeId) return log("Select a node first, then link.");
    const fd = new FormData();
    fd.append("doc_id", docId);
    fd.append("node_id", selectedNodeId);

    log("Linking…");
    await fetchJSON("/link", { method: "POST", body: fd });
    log("Linked ✓  " + selectedNodeLabel);

    // highlight node locally (server will also do it on next fetch)
    const n = nodes.get(selectedNodeId);
    if (n) nodes.update({ id: selectedNodeId, color: { background:"#ff3df2", border:"#00fff0" }, title: "📄 " + (n.title || selectedNodeLabel) });

    await loadNodeDocs();
  }

  window.unlinkDoc = async function(docId) {
    if (!selectedNodeId) return;
    log("Unlinking…");
    await fetchJSON("/unlink?doc_id=" + encodeURIComponent(docId) + "&node_id=" + encodeURIComponent(selectedNodeId), { method:"DELETE" });
    log("Unlinked ✓");
    await loadNodeDocs();
  }

  window.downloadDoc = function(docId) {
    window.open("/download/" + encodeURIComponent(docId), "_blank");
  }

  // Upload handling
  const uploadZone = document.getElementById("uploadZone");
  const fileInput = document.getElementById("fileInput");

  uploadZone.addEventListener("click", () => fileInput.click());
  uploadZone.addEventListener("dragover", (e) => { e.preventDefault(); uploadZone.classList.add("drag"); });
  uploadZone.addEventListener("dragleave", () => uploadZone.classList.remove("drag"));
  uploadZone.addEventListener("drop", async (e) => {
    e.preventDefault();
    uploadZone.classList.remove("drag");
    if (e.dataTransfer.files?.length) await uploadFile(e.dataTransfer.files[0]);
  });
  fileInput.addEventListener("change", async (e) => {
    if (e.target.files?.length) await uploadFile(e.target.files[0]);
  });

  async function uploadFile(file) {
    const fd = new FormData();
    fd.append("file", file);
    log("Uploading: " + file.name + " …");
    await fetchJSON("/upload", { method:"POST", body: fd });
    log("Uploaded ✓  " + file.name);
    await loadDocsList();
  }

  // ---------------- Graph click / buttons ----------------
  network.on("click", function(params) {
    if (params.nodes.length) {
      setSelected(params.nodes[0]);
      log("Selected: " + selectedNodeLabel + " (" + selectedNodeId + ")");
    }
  });

  document.getElementById("btnExpand").addEventListener("click", async () => {
    if (!selectedNodeId) return log("No node selected.");
    try { await expand(selectedNodeId); } catch (e) { log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", () => {
    if (!selectedNodeId) return log("No node selected.");
    network.focus(selectedNodeId, { scale: 1.2, animation: { duration: 350 } });
  });

  document.getElementById("btnSearch").addEventListener("click", async () => {
    const q = document.getElementById("q").value.trim();
    try { await searchTitles(q); } catch (e) { log("Search failed: " + e); }
  });

  document.getElementById("q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("btnSearch").click();
  });

  // boot
  loadDocsList();
</script>
"""
    return html.replace("</body>", inject + "\n</body>")


# ------------------------------------------------------------
# API endpoints
# ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home() -> str:
    return build_initial_html()


@app.get("/children")
def children(node_key: str = Query(..., description="Node id like root or Talmud>Bavli")):
    parent = NODE_INDEX.get(node_key)
    if not parent:
        return JSONResponse({"parent": node_key, "nodes": [], "edges": [], "error": "unknown node_id"}, status_code=404)

    nodes_with_docs = LINKS.nodes_with_docs()
    kids = parent.get("children", []) or []
    nodes = [to_pyvis_node(k, node_id(k) in nodes_with_docs) for k in kids]
    edges = [edge_from_parent(parent, k) for k in kids]
    return {"parent": node_key, "nodes": nodes, "edges": edges}



def _norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    keys = list(TITLE_INDEX.keys())
    hits_ids: List[str] = []
    for k in keys:
        if qn in _norm(k):
            hits_ids.extend(TITLE_INDEX[k])
            if len(hits_ids) >= 20:
                break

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

    uniq_nodes = {n["id"]: n for n in nodes}
    uniq_edges = {(e["from"] + "->" + e["to"]): e for e in edges}
    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


# ------------------ docs endpoints ------------------
@app.post("/upload")
async def upload_document(file: UploadFile = File(...)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty upload")

    # stable ID for same content, short but collision-resistant enough for a local prototype
    doc_id = hashlib.sha256(content).hexdigest()[:12]
    filename = file.filename or "untitled"

    out_path = UPLOAD_DIR / f"{doc_id}_{filename}"
    out_path.write_bytes(content)

    LINKS.add_document(doc_id=doc_id, filename=filename, filepath=str(out_path))
    return {"id": doc_id, "filename": filename}


@app.get("/documents")
def documents():
    return {"documents": LINKS.get_documents()}


@app.get("/node-documents")
def node_documents(node_id: str = Query(...)):
    return {"documents": LINKS.get_node_documents(node_id)}


@app.post("/link")
def link_document(doc_id: str = Form(...), node_id: str = Form(...)):
    try:
        LINKS.link(doc_id, node_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"status": "linked", "node_id": node_id, "doc_id": doc_id}


@app.delete("/unlink")
def unlink_document(doc_id: str = Query(...), node_id: str = Query(...)):
    LINKS.unlink(doc_id, node_id)
    return {"status": "unlinked", "node_id": node_id, "doc_id": doc_id}


@app.get("/download/{doc_id}")
def download(doc_id: str):
    doc = LINKS.get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return FileResponse(doc["filepath"], filename=doc["filename"])


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
