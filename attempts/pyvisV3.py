"""
library_pyvis_server.py

MarehMakom "Tree of Life" explorer (PyVis + FastAPI) with:
- ON-DEMAND tree expansion (so it won't choke on ~6.5k+ books)
- Cyber / Tron-glass UI styling (neon glow, glass topbar/sidebar)
- File upload + manual linking of user docs to tree nodes
- Book-level metadata panel (via /api/v2/raw/index/{title})
- "Fetch Sefaria Data" button at book-level:
    - /api/v3/texts/{ref}
    - /api/links/{ref}
    - /api/related/{ref}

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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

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
SEFARIA_BASE = "https://www.sefaria.org"
SEFARIA_INDEX_URL = f"{SEFARIA_BASE}/api/index"
CACHE_FILE = Path(__file__).with_name("sefaria_index.json")

UPLOAD_DIR = Path(__file__).with_name("uploads")
LINKS_FILE = Path(__file__).with_name("document_links.json")
UPLOAD_DIR.mkdir(exist_ok=True)

REQ_TIMEOUT = 30

# ------------------------------------------------------------
# Normalized Tree
# ------------------------------------------------------------
TreeNode = Dict[str, Any]


def fetch_full_library_index(force_refresh: bool = False) -> Any:
    if CACHE_FILE.exists() and not force_refresh:
        logger.info("Loading Sefaria index from cache: %s", CACHE_FILE)
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    logger.info("Fetching full Sefaria library index from %s", SEFARIA_INDEX_URL)
    resp = requests.get(SEFARIA_INDEX_URL, timeout=REQ_TIMEOUT)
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
            # ✅ important: include title so IDs are unique & expandable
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
def make_node_id(node: TreeNode) -> str:
    if node.get("type") == "root":
        return "root"
    path = node.get("path") or []
    return ">".join(path) if path else (node.get("title") or "")


def build_node_index(root: TreeNode) -> Dict[str, TreeNode]:
    idx: Dict[str, TreeNode] = {}

    def walk(n: TreeNode) -> None:
        idx[make_node_id(n)] = n
        for c in n.get("children", []):
            walk(c)

    walk(root)
    return idx


def build_title_index(root: TreeNode) -> Dict[str, List[str]]:
    """
    title/heTitle -> list[node_id]
    (some titles can collide; keep list)
    """
    t: Dict[str, List[str]] = {}

    def add(key: Optional[str], nid: str) -> None:
        if not key:
            return
        t.setdefault(key, []).append(nid)

    def walk(n: TreeNode) -> None:
        nid = make_node_id(n)
        add(n.get("title"), nid)
        add(n.get("heTitle"), nid)
        for c in n.get("children", []):
            walk(c)

    walk(root)
    return t


# ------------------------------------------------------------
# Minimal PyVis node/edge schema
# ------------------------------------------------------------
def to_pyvis_node(n: TreeNode, has_docs: bool = False) -> Dict[str, Any]:
    nid = make_node_id(n)
    ntype = n.get("type")
    title = n.get("title", "")
    he = n.get("heTitle")
    path = n.get("path", [])

    tooltip = " > ".join(path) if path else title
    if he:
        tooltip = f"{tooltip}\n{he}"
    if has_docs:
        tooltip = f"📎 Linked: {tooltip}"

    is_category = ntype in ("root", "category")

    # Cyber neon palette (subtle until selected)
    base_color = {
        "root": "#7cf6ff",
        "category": "#6b9eff",
        "book": "#b6c2ff",
    }.get(ntype, "#b6c2ff")

    doc_ring = "#ff4fd8"  # magenta highlight for linked nodes

    node_obj: Dict[str, Any] = {
        "id": nid,
        "label": title if title else nid,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 18 if ntype == "root" else (13 if is_category else 8),
        "font": {"face": "ui-sans-serif", "size": 14 if is_category else 12, "color": "#e7ecff"},
        "color": {
            "border": doc_ring if has_docs else base_color,
            "background": "rgba(255,255,255,0.06)" if is_category else "rgba(255,255,255,0.04)",
            "highlight": {"border": "#ffffff", "background": "rgba(124,246,255,0.12)"},
        },
        "shadow": {"enabled": True, "color": "rgba(124,246,255,0.25)", "size": 12, "x": 0, "y": 0},
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }

    return node_obj


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, Any]:
    return {
        "from": make_node_id(parent),
        "to": make_node_id(child),
        "arrows": "to",
    }


# ------------------------------------------------------------
# Document Links Manager
# ------------------------------------------------------------
@dataclass
class StoredDoc:
    id: str
    filename: str
    uploaded_at: str
    linked_nodes: List[str]


class DocumentLinksManager:
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.state = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.filepath.exists():
            try:
                return json.loads(self.filepath.read_text(encoding="utf-8"))
            except Exception:
                logger.exception("Failed reading %s, recreating empty state.", self.filepath)
        return {"documents": {}, "node_links": {}}

    def _save(self) -> None:
        self.filepath.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_document(self, doc_id: str, filename: str, uploaded_at: str) -> None:
        if doc_id not in self.state["documents"]:
            self.state["documents"][doc_id] = {
                "id": doc_id,
                "filename": filename,
                "uploaded_at": uploaded_at,
                "linked_nodes": [],
            }
            self._save()

    def get_documents(self) -> List[Dict[str, Any]]:
        docs = list(self.state["documents"].values())
        # newest first
        docs.sort(key=lambda d: d.get("uploaded_at", ""), reverse=True)
        return docs

    def link_document_to_node(self, doc_id: str, node_id: str, node_title: str) -> None:
        doc = self.state["documents"].get(doc_id)
        if not doc:
            raise ValueError(f"Unknown doc id: {doc_id}")

        if node_id not in doc["linked_nodes"]:
            doc["linked_nodes"].append(node_id)

        nl = self.state["node_links"].setdefault(
            node_id,
            {"node_id": node_id, "node_title": node_title, "documents": []},
        )

        if doc_id not in [d["id"] for d in nl["documents"]]:
            nl["documents"].append(
                {"id": doc_id, "filename": doc["filename"], "linked_at": datetime.now().isoformat()}
            )

        self._save()

    def unlink_document(self, doc_id: str, node_id: str) -> None:
        doc = self.state["documents"].get(doc_id)
        if doc and node_id in doc.get("linked_nodes", []):
            doc["linked_nodes"].remove(node_id)

        nl = self.state["node_links"].get(node_id)
        if nl:
            nl["documents"] = [d for d in nl.get("documents", []) if d.get("id") != doc_id]
            # if empty, delete node entry (optional, keeps clean)
            if not nl["documents"]:
                self.state["node_links"].pop(node_id, None)

        self._save()

    def node_has_docs(self, node_id: str) -> bool:
        nl = self.state["node_links"].get(node_id)
        return bool(nl and nl.get("documents"))

    def get_node_documents(self, node_id: str) -> List[Dict[str, Any]]:
        nl = self.state["node_links"].get(node_id)
        if not nl:
            return []
        return nl.get("documents", [])


# ------------------------------------------------------------
# Sefaria helpers: book metadata + fetch bundle
# ------------------------------------------------------------
def sefaria_raw_index(title: str) -> Dict[str, Any]:
    title_url = title.replace(" ", "_")
    url = f"{SEFARIA_BASE}/api/v2/raw/index/{quote(title_url)}"
    resp = requests.get(url, timeout=REQ_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def extract_book_structure(raw_index: Dict[str, Any]) -> Dict[str, Any]:
    schema = raw_index.get("schema") or {}
    depth = schema.get("depth")
    section_names = schema.get("sectionNames")
    address_types = schema.get("addressTypes")

    if not isinstance(section_names, list):
        section_names = []
    if not isinstance(address_types, list):
        address_types = []

    return {
        "title": raw_index.get("title"),
        "heTitle": raw_index.get("heTitle"),
        "categories": raw_index.get("categories", []),
        "depth": depth,
        "sectionNames": section_names,
        "addressTypes": address_types,
        "default_struct": raw_index.get("default_struct"),
    }


def sefaria_get_json(path: str) -> Any:
    url = f"{SEFARIA_BASE}{path}"
    resp = requests.get(url, timeout=REQ_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def summarize_links(links_payload: Any, limit: int = 40) -> Dict[str, Any]:
    """
    /api/links/{tref} returns a list.
    We'll extract a compact list of refs and some metadata if present.
    """
    if not isinstance(links_payload, list):
        return {"count": 0, "items": []}

    items = []
    for x in links_payload[:limit]:
        # common shapes include "ref"/"anchorRef"/"sourceRef"/"refs" depending on version
        ref = x.get("ref") if isinstance(x, dict) else None
        refs = x.get("refs") if isinstance(x, dict) else None
        if ref:
            items.append({"ref": ref})
        elif isinstance(refs, list) and refs:
            items.append({"ref": " | ".join(refs[:2])})
    return {"count": len(links_payload), "items": items}


def summarize_related(related_payload: Any) -> Dict[str, Any]:
    """
    /api/related/{tref} returns a dict with buckets.
    We'll pick a few high-signal buckets if present.
    """
    if not isinstance(related_payload, dict):
        return {"ok": False, "note": "Unexpected related payload"}

    def take_list(key: str, limit: int = 20) -> List[Dict[str, Any]]:
        arr = related_payload.get(key)
        if not isinstance(arr, list):
            return []
        out = []
        for x in arr[:limit]:
            if isinstance(x, dict):
                # sheets often have "title"/"id"/"url", topics have "slug"/"title"
                label = x.get("title") or x.get("slug") or x.get("ref") or x.get("url")
                out.append({"label": label})
            else:
                out.append({"label": str(x)})
        return out

    return {
        "ok": True,
        "counts": {
            "links": len(related_payload.get("links", [])) if isinstance(related_payload.get("links"), list) else None,
            "sheets": len(related_payload.get("sheets", [])) if isinstance(related_payload.get("sheets"), list) else None,
            "topics": len(related_payload.get("topics", [])) if isinstance(related_payload.get("topics"), list) else None,
        },
        "top": {
            "topics": take_list("topics", 18),
            "sheets": take_list("sheets", 12),
            "links": take_list("links", 18),
        },
    }


def summarize_texts_v3(texts_payload: Any) -> Dict[str, Any]:
    """
    /api/v3/texts/{tref} returns dict with text content (varies with params).
    We'll show a tiny preview if possible.
    """
    if not isinstance(texts_payload, dict):
        return {"ok": False, "note": "Unexpected texts payload"}

    # Try common fields
    ref = texts_payload.get("ref") or texts_payload.get("heRef") or texts_payload.get("title")
    he = texts_payload.get("he")
    en = texts_payload.get("text")

    def preview(val: Any) -> Optional[str]:
        if isinstance(val, str):
            return val[:240]
        if isinstance(val, list) and val:
            # list of strings or nested
            first = val[0]
            if isinstance(first, str):
                return first[:240]
            if isinstance(first, list) and first and isinstance(first[0], str):
                return first[0][:240]
        return None

    return {
        "ok": True,
        "ref": ref,
        "preview": {
            "he": preview(he),
            "en": preview(en),
        },
    }


# ------------------------------------------------------------
# FastAPI app + global indexes
# ------------------------------------------------------------
app = FastAPI(title="MarehMakom Tree of Life (PyVis)")

LIB_TREE = build_library_tree()
NODE_INDEX = build_node_index(LIB_TREE)
TITLE_INDEX = build_title_index(LIB_TREE)
LINKS = DocumentLinksManager(LINKS_FILE)

# cache book metadata (title -> struct)
BOOK_META_CACHE: Dict[str, Dict[str, Any]] = {}


# ------------------------------------------------------------
# HTML builder
# ------------------------------------------------------------
def build_initial_html() -> str:
    net = Network(
        height="92vh",
        width="100%",
        directed=True,
        bgcolor="#070a14",
        font_color="#e7ecff",
        cdn_resources="in_line",
    )

    # Vis options: "cyber" glow, smooth edges, stable physics
    net.set_options(
        r"""
        {
          "interaction": {
            "hover": true,
            "navigationButtons": true,
            "keyboard": true,
            "multiselect": false,
            "zoomSpeed": 0.7
          },
          "physics": {
            "enabled": true,
            "stabilization": { "iterations": 160, "fit": true },
            "barnesHut": {
              "gravitationalConstant": -10500,
              "springLength": 120,
              "springConstant": 0.06,
              "damping": 0.22,
              "avoidOverlap": 0.25
            }
          },
          "edges": {
            "arrows": { "to": { "enabled": true, "scaleFactor": 0.55 } },
            "smooth": { "type": "dynamic" },
            "color": { "color": "rgba(124,246,255,0.28)", "highlight": "rgba(255,255,255,0.75)" },
            "shadow": { "enabled": true, "color": "rgba(124,246,255,0.18)", "size": 8, "x": 0, "y": 0 }
          }
        }
        """
    )

    # Root + top-level only
    root_has = LINKS.node_has_docs("root")
    root_node = to_pyvis_node(LIB_TREE, has_docs=root_has)
    net.add_node(root_node["id"], **{k: v for k, v in root_node.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = root_node["data"]

    for child in LIB_TREE.get("children", []):
        cid = make_node_id(child)
        cn = to_pyvis_node(child, has_docs=LINKS.node_has_docs(cid))
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"], **{k: v for k, v in e.items() if k not in ("from", "to")})

    html = net.generate_html()

    # Cyber/glass UI + sidebar + book panel + upload/link panel
    inject = r"""
<style>
  :root{
    --bg0:#070a14;
    --glass: rgba(10, 14, 30, 0.70);
    --glass2: rgba(10, 14, 30, 0.90);
    --line: rgba(255,255,255,0.10);
    --text: #e7ecff;
    --muted: rgba(231,236,255,0.70);
    --neon: rgba(124,246,255,0.95);
    --mag: rgba(255,79,216,0.95);
  }
  body { margin: 0; background: var(--bg0); font-family: ui-sans-serif, system-ui; }
  /* subtle animated “Tron haze” */
  body::before{
    content:"";
    position:fixed; inset:-40vh -30vw;
    background:
      radial-gradient(circle at 20% 10%, rgba(124,246,255,0.12), transparent 45%),
      radial-gradient(circle at 80% 35%, rgba(255,79,216,0.10), transparent 50%),
      radial-gradient(circle at 55% 90%, rgba(107,158,255,0.10), transparent 55%);
    filter: blur(10px);
    animation: drift 10s ease-in-out infinite alternate;
    pointer-events:none;
    z-index:0;
  }
  @keyframes drift { from { transform: translate3d(0,0,0) } to { transform: translate3d(2vw,-1vh,0) } }

  #topbar{
    position: fixed; top: 0; left: 0; right: 0; z-index: 10;
    display:flex; gap:10px; align-items:center;
    padding: 10px 12px;
    background: var(--glass);
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--line);
    box-shadow: 0 0 20px rgba(124,246,255,0.08);
  }
  #q{
    width: 380px; max-width: 46vw;
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid rgba(124,246,255,0.22);
    background: rgba(255,255,255,0.05);
    color: var(--text);
    outline: none;
    box-shadow: 0 0 14px rgba(124,246,255,0.08) inset;
  }
  button{
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid rgba(124,246,255,0.22);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    cursor:pointer;
    white-space: nowrap;
    transition: transform .08s ease, background .12s ease, box-shadow .12s ease;
  }
  button:hover{
    background: rgba(255,255,255,0.10);
    box-shadow: 0 0 16px rgba(124,246,255,0.10);
  }
  button:active{ transform: translateY(1px); }

  #hint{
    margin-left:auto;
    color: var(--muted);
    font-size: 12px;
    display:flex;
    gap:10px;
    align-items:center;
  }
  .pill{
    padding:6px 10px;
    border-radius: 999px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.04);
    color: rgba(231,236,255,0.80);
    font-size:12px;
  }

  #sidebar{
    position: fixed; right: 0; top: 0; bottom: 0;
    width: 420px;
    background: var(--glass2);
    backdrop-filter: blur(14px);
    border-left: 1px solid var(--line);
    padding: 64px 14px 14px;
    overflow-y: auto;
    z-index: 9;
    transform: translateX(102%);
    transition: transform 0.26s ease;
  }
  #sidebar.open{ transform: translateX(0); }

  .section{
    margin: 12px 0;
    padding: 14px;
    background: rgba(255,255,255,0.04);
    border: 1px solid rgba(255,255,255,0.08);
    border-radius: 16px;
    box-shadow: 0 0 18px rgba(124,246,255,0.06);
  }
  .section h3{
    margin: 0 0 10px;
    color: var(--text);
    font-size: 14px;
    letter-spacing: .3px;
    display:flex;
    justify-content: space-between;
    align-items:center;
  }
  .sub{
    color: var(--muted);
    font-size: 12px;
    line-height: 1.35;
    white-space: pre-wrap;
  }

  #uploadArea{
    border: 2px dashed rgba(124,246,255,0.22);
    border-radius: 16px;
    padding: 24px 18px;
    text-align:center;
    cursor:pointer;
    transition: all .12s ease;
    background: rgba(255,255,255,0.03);
  }
  #uploadArea:hover{
    border-color: rgba(124,246,255,0.40);
    box-shadow: 0 0 18px rgba(124,246,255,0.10);
  }
  #uploadArea.dragover{
    border-color: rgba(255,79,216,0.45);
    box-shadow: 0 0 20px rgba(255,79,216,0.12);
  }

  .doc-item{
    margin: 8px 0;
    padding: 10px;
    border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.05);
    display:flex;
    gap:10px;
    align-items:center;
  }
  .doc-name{
    flex:1;
    color: var(--text);
    font-size: 13px;
    overflow:hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .tiny{
    padding: 7px 10px;
    border-radius: 12px;
    font-size: 12px;
  }

  .list{
    margin-top:10px;
    display:flex;
    flex-direction:column;
    gap:8px;
  }
  .item{
    padding: 10px 10px;
    border-radius: 14px;
    border: 1px solid rgba(255,255,255,0.10);
    background: rgba(255,255,255,0.05);
    color: var(--text);
    font-size: 13px;
  }

  #log{
    position: fixed; bottom: 12px; left: 12px; z-index: 10;
    max-width: 560px;
    padding: 10px 12px;
    border-radius: 14px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(124,246,255,0.14);
    color: rgba(231,236,255,0.85);
    font-size: 12px;
    white-space: pre-wrap;
    box-shadow: 0 0 18px rgba(124,246,255,0.06);
  }

  a.ref{
    color: rgba(124,246,255,0.95);
    text-decoration: none;
    border-bottom: 1px solid rgba(124,246,255,0.25);
  }
  a.ref:hover{ border-bottom-color: rgba(124,246,255,0.75); }

  .divider{ height:1px; background: rgba(255,255,255,0.08); margin: 10px 0; }
</style>

<div id="topbar">
  <input id="q" placeholder="Search title (Berakhot / ברכות / Shabbat / שבת)"/>
  <button id="btnSearch">Search</button>
  <button id="btnExpand" title="Expand selected node">Expand</button>
  <button id="btnFocus" title="Focus selected node">Focus</button>
  <button id="btnFit" title="Fit all visible nodes">Fit</button>
  <button id="btnSidebar" title="Toggle panel">Panel</button>

  <div id="hint">
    <span class="pill">Vibe: Tron neon + glass</span>
    <span class="pill">Tip: select → expand / link</span>
  </div>
</div>

<div id="sidebar">
  <div class="section">
    <h3>Selected Node <span class="pill" id="nodeTypePill">—</span></h3>
    <div class="sub" id="nodeInfo">Click a node to see details.</div>
  </div>

  <div class="section">
    <h3>Upload</h3>
    <div id="uploadArea">
      <div class="sub">Drag & drop a file here<br/>or click to browse</div>
      <input type="file" id="fileInput" style="display:none" accept=".pdf,.txt,.docx,.png,.jpg,.jpeg"/>
    </div>
  </div>

  <div class="section">
    <h3>My Documents</h3>
    <div id="documentsList" class="list"></div>
  </div>

  <div class="section" id="linkSection" style="display:none;">
    <h3>Link to Selected Node</h3>
    <div class="sub">Pick a doc → “Link” attaches it to the selected node (your manual anchor).</div>
    <div class="divider"></div>
    <div class="sub" style="margin-bottom:6px;">Linked here:</div>
    <div id="nodeDocuments" class="list"></div>
  </div>

  <div class="section" id="bookMetaSection" style="display:none;">
    <h3>Book Metadata</h3>
    <div class="sub" id="bookMeta">—</div>
    <div class="divider"></div>
    <button class="tiny" id="btnFetchSefaria">Fetch Sefaria Data</button>
    <div class="sub" id="sefariaData" style="margin-top:10px;">—</div>
  </div>
</div>

<div id="log">Ready.</div>

<script>
  // Provided by PyVis HTML:
  //   var nodes = new vis.DataSet(...)
  //   var edges = new vis.DataSet(...)
  //   var network = new vis.Network(...)

  const expanded = new Set();
  let selectedNodeId = null;
  let selectedNodeData = null;

  function log(msg){
    document.getElementById("log").textContent = msg;
  }

  async function fetchJSON(url, options = {}){
    const r = await fetch(url, options);
    if(!r.ok){
      const txt = await r.text().catch(() => "");
      throw new Error("HTTP " + r.status + (txt ? (" :: " + txt) : ""));
    }
    return await r.json();
  }

  function addNodesAndEdges(payload){
    const newNodes = payload.nodes || [];
    const newEdges = payload.edges || [];

    for(const n of newNodes){
      if(!nodes.get(n.id)) nodes.add(n);
    }

    const existing = new Set(edges.get().map(e => (e.from + "->" + e.to)));
    const toAdd = [];
    for(const e of newEdges){
      const key = e.from + "->" + e.to;
      if(!existing.has(key)) toAdd.push(e);
    }
    if(toAdd.length) edges.add(toAdd);
  }

  async function expand(nodeId){
    if(!nodeId) return;
    if(expanded.has(nodeId)) return log("Already expanded: " + nodeId);
    log("Expanding: " + nodeId + " …");
    const payload = await fetchJSON("/children?node_id=" + encodeURIComponent(nodeId));
    addNodesAndEdges(payload);
    expanded.add(nodeId);
    log("Expanded " + nodeId + " (+" + (payload.nodes?.length || 0) + " nodes)");
  }

  async function searchTitles(q){
    if(!q) return;
    log("Searching: " + q + " …");
    const payload = await fetchJSON("/search?query=" + encodeURIComponent(q));
    const hits = payload.hits || [];
    if(!hits.length) return log("No hits for: " + q);

    addNodesAndEdges(payload);

    const first = hits[0].id;
    network.selectNodes([first]);
    network.focus(first, { scale: 1.35, animation: { duration: 450 } });
    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  async function loadDocuments(){
    const data = await fetchJSON("/documents");
    const docs = data.documents || [];
    const list = document.getElementById("documentsList");

    if(!docs.length){
      list.innerHTML = '<div class="sub">No documents yet.</div>';
      return;
    }

    list.innerHTML = docs.map(doc => `
      <div class="doc-item">
        <div class="doc-name" title="${doc.filename}">${doc.filename}</div>
        <button class="tiny" onclick="linkDocument('${doc.id}')">Link</button>
      </div>
    `).join("");
  }

  async function loadNodeDocuments(nodeId){
    const data = await fetchJSON("/node-documents?node_id=" + encodeURIComponent(nodeId));
    const docs = data.documents || [];
    const container = document.getElementById("nodeDocuments");

    if(!docs.length){
      container.innerHTML = '<div class="sub">No docs linked to this node.</div>';
      return;
    }

    container.innerHTML = docs.map(doc => `
      <div class="item">
        📎 ${doc.filename}
        <button class="tiny" style="float:right" onclick="unlinkDocument('${doc.id}', '${nodeId}')">Unlink</button>
      </div>
    `).join("");
  }

  async function uploadFile(file){
    const formData = new FormData();
    formData.append("file", file);
    log("Uploading: " + file.name + " …");
    await fetchJSON("/upload", { method: "POST", body: formData });
    log("✓ Uploaded: " + file.name);
    await loadDocuments();
  }

  async function linkDocument(docId){
    if(!selectedNodeId) return log("Select a node first.");

    const nodeTitle = (selectedNodeData?.title || selectedNodeId);
    const formData = new FormData();
    formData.append("doc_id", docId);
    formData.append("node_id", selectedNodeId);
    formData.append("node_title", nodeTitle);

    log("Linking doc → " + nodeTitle + " …");
    await fetchJSON("/link", { method: "POST", body: formData });
    log("✓ Linked.");

    // paint node ring
    nodes.update({
      id: selectedNodeId,
      color: {
        border: "rgba(255,79,216,0.95)",
        background: nodes.get(selectedNodeId)?.color?.background || "rgba(255,255,255,0.05)",
        highlight: { border: "#ffffff", background: "rgba(124,246,255,0.12)" }
      }
    });

    await loadNodeDocuments(selectedNodeId);
  }

  async function unlinkDocument(docId, nodeId){
    log("Unlinking …");
    await fetchJSON("/unlink?doc_id=" + encodeURIComponent(docId) + "&node_id=" + encodeURIComponent(nodeId), { method: "DELETE" });
    log("✓ Unlinked.");
    await loadNodeDocuments(nodeId);
  }

  async function loadBookMetadataIfBook(){
    const metaEl = document.getElementById("bookMeta");
    const sec = document.getElementById("bookMetaSection");
    const dataEl = document.getElementById("sefariaData");
    dataEl.textContent = "—";

    if(!selectedNodeData || selectedNodeData.type !== "book"){
      sec.style.display = "none";
      return;
    }

    sec.style.display = "block";
    metaEl.textContent = "Loading…";

    const title = selectedNodeData.title;
    try{
      const meta = await fetchJSON("/book-metadata?title=" + encodeURIComponent(title));
      const lines = [
        "Title: " + (meta.title || title),
        (meta.heTitle ? ("Heb: " + meta.heTitle) : null),
        (meta.categories?.length ? ("Categories: " + meta.categories.join(" > ")) : null),
        (meta.depth != null ? ("Depth: " + meta.depth) : null),
        (meta.sectionNames?.length ? ("Section Names: " + meta.sectionNames.join(" | ")) : null),
        (meta.addressTypes?.length ? ("Address Types: " + meta.addressTypes.join(" | ")) : null)
      ].filter(Boolean);
      metaEl.textContent = lines.join("\n");
    }catch(e){
      metaEl.textContent = "Metadata fetch failed.\n" + e;
    }
  }

  async function fetchSefariaData(){
    if(!selectedNodeData || selectedNodeData.type !== "book"){
      return log("Fetch only works for book nodes.");
    }
    const out = document.getElementById("sefariaData");
    out.textContent = "Fetching…";

    // For now: use book title as tref (works for many books; later you can refine to a specific segment)
    const ref = selectedNodeData.title;

    try{
      const payload = await fetchJSON("/sefaria-data?ref=" + encodeURIComponent(ref));

      const lines = [];
      lines.push("Ref: " + (payload.ref || ref));
      lines.push("");

      // texts v3 preview
      if(payload.texts?.ok){
        const he = payload.texts.preview?.he;
        const en = payload.texts.preview?.en;
        if(he) lines.push("Text (HE preview): " + he);
        if(en) lines.push("Text (EN preview): " + en);
        if(!he && !en) lines.push("Text preview: (none returned for this ref)");
      }else{
        lines.push("Texts: " + (payload.texts?.note || "failed"));
      }

      lines.push("");
      // links
      if(payload.links){
        lines.push("Links count: " + payload.links.count);
        const items = payload.links.items || [];
        if(items.length){
          lines.push("Top links:");
          for(const it of items.slice(0, 12)){
            const rr = it.ref || "";
            lines.push(" • " + rr);
          }
        }else{
          lines.push("(No link items in preview)");
        }
      }

      lines.push("");
      // related
      if(payload.related?.ok){
        const c = payload.related.counts || {};
        lines.push("Related counts: links=" + c.links + ", sheets=" + c.sheets + ", topics=" + c.topics);

        const topTopics = payload.related.top?.topics || [];
        if(topTopics.length){
          lines.push("Top topics:");
          for(const t of topTopics.slice(0, 10)){
            lines.push(" • " + (t.label || ""));
          }
        }
      }else{
        lines.push("Related: " + (payload.related?.note || "failed"));
      }

      out.textContent = lines.join("\n");
      log("✓ Sefaria data fetched.");
    }catch(e){
      out.textContent = "Fetch failed.\n" + e;
      log("Fetch failed.");
    }
  }

  // Upload UI wiring
  const uploadArea = document.getElementById("uploadArea");
  const fileInput = document.getElementById("fileInput");
  uploadArea.addEventListener("click", () => fileInput.click());
  uploadArea.addEventListener("dragover", (e) => { e.preventDefault(); uploadArea.classList.add("dragover"); });
  uploadArea.addEventListener("dragleave", () => uploadArea.classList.remove("dragover"));
  uploadArea.addEventListener("drop", async (e) => {
    e.preventDefault();
    uploadArea.classList.remove("dragover");
    if(e.dataTransfer.files.length){
      try{ await uploadFile(e.dataTransfer.files[0]); }
      catch(err){ log("Upload failed: " + err); }
    }
  });
  fileInput.addEventListener("change", async (e) => {
    if(e.target.files.length){
      try{ await uploadFile(e.target.files[0]); }
      catch(err){ log("Upload failed: " + err); }
    }
  });

  // Network click handling
  network.on("click", async (params) => {
    if(params.nodes.length){
      selectedNodeId = params.nodes[0];
      const n = nodes.get(selectedNodeId);
      selectedNodeData = n?.data || null;

      const label = n?.label || selectedNodeId;
      const type = selectedNodeData?.type || "—";
      document.getElementById("nodeTypePill").textContent = type;

      // pretty node info
      const path = selectedNodeData?.path ? selectedNodeData.path.join(" > ") : "";
      const he = selectedNodeData?.heTitle ? ("\nHeb: " + selectedNodeData.heTitle) : "";
      document.getElementById("nodeInfo").textContent =
        "Name: " + label + "\nType: " + type + (path ? ("\nPath: " + path) : "") + he + "\n\nTip: Expand categories, link docs anywhere, and fetch Sefaria data at book-level.";

      // show linking panel
      document.getElementById("linkSection").style.display = "block";
      await loadNodeDocuments(selectedNodeId);

      // show/hide book meta panel
      await loadBookMetadataIfBook();

      log("Selected: " + label + " (" + selectedNodeId + ")");
    }
  });

  // Buttons
  document.getElementById("btnSearch").addEventListener("click", async () => {
    const q = document.getElementById("q").value.trim();
    try{ await searchTitles(q); } catch(e){ log("Search failed: " + e); }
  });
  document.getElementById("q").addEventListener("keydown", (e) => {
    if(e.key === "Enter") document.getElementById("btnSearch").click();
  });

  document.getElementById("btnExpand").addEventListener("click", async () => {
    if(!selectedNodeId) return log("No node selected.");
    try{ await expand(selectedNodeId); } catch(e){ log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", () => {
    if(!selectedNodeId) return log("No node selected.");
    network.focus(selectedNodeId, { scale: 1.25, animation: { duration: 300 } });
  });

  document.getElementById("btnFit").addEventListener("click", () => {
    network.fit({ animation: { duration: 350 } });
  });

  document.getElementById("btnSidebar").addEventListener("click", () => {
    document.getElementById("sidebar").classList.toggle("open");
  });

  document.getElementById("btnFetchSefaria").addEventListener("click", async () => {
    await fetchSefariaData();
  });

  // Boot
  loadDocuments();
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
def children(node_id: str = Query(..., description="Node id like Tanakh or Tanakh>Torah")):
    parent = NODE_INDEX.get(node_id)
    if not parent:
        return JSONResponse({"parent": node_id, "nodes": [], "edges": [], "error": "unknown node_id"}, status_code=404)

    kids = parent.get("children", []) or []
    nodes = [to_pyvis_node(k, has_docs=LINKS.node_has_docs(make_node_id(k))) for k in kids]
    edges = [edge_from_parent(parent, k) for k in kids]
    return {"parent": node_id, "nodes": nodes, "edges": edges}


def _norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    hits_ids: List[str] = []
    for k in TITLE_INDEX.keys():
        if qn in _norm(k):
            hits_ids.extend(TITLE_INDEX[k])
            if len(hits_ids) >= 25:
                break

    # dedupe
    seen = set()
    hits_ids = [x for x in hits_ids if not (x in seen or seen.add(x))]

    hits: List[Dict[str, Any]] = []
    nodes_out: List[Dict[str, Any]] = []
    edges_out: List[Dict[str, Any]] = []

    for nid in hits_ids[:12]:
        n = NODE_INDEX.get(nid)
        if not n:
            continue

        hit_node = to_pyvis_node(n, has_docs=LINKS.node_has_docs(nid))
        hits.append({"id": hit_node["id"], "label": hit_node["label"]})
        nodes_out.append(hit_node)

        path = n.get("path", [])
        if path:
            parent_path = path[:-1]
            if parent_path:
                parent_id = ">".join(parent_path)
                parent_node = NODE_INDEX.get(parent_id)
                if parent_node:
                    pn = to_pyvis_node(parent_node, has_docs=LINKS.node_has_docs(parent_id))
                    nodes_out.append(pn)
                    edges_out.append({"from": pn["id"], "to": hit_node["id"]})
            else:
                edges_out.append({"from": "root", "to": hit_node["id"]})

    # dedupe nodes/edges
    uniq_nodes = {n["id"]: n for n in nodes_out}
    uniq_edges = {(e["from"] + "->" + e["to"]): e for e in edges_out}

    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


@app.post("/upload")
async def upload_document(file: UploadFile = File(...)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")

    doc_id = hashlib.sha256(content).hexdigest()[:12]
    filename = file.filename or "untitled"

    # store bytes locally (optional but practical if you later OCR/process server-side)
    out_path = UPLOAD_DIR / f"{doc_id}__{filename}"
    out_path.write_bytes(content)

    LINKS.add_document(doc_id=doc_id, filename=filename, uploaded_at=datetime.now().isoformat())
    return {"id": doc_id, "filename": filename}


@app.get("/documents")
def list_documents():
    return {"documents": LINKS.get_documents()}


@app.get("/node-documents")
def node_documents(node_id: str = Query(...)):
    return {"documents": LINKS.get_node_documents(node_id)}


@app.post("/link")
def link_document(doc_id: str = Form(...), node_id: str = Form(...), node_title: str = Form(...)):
    LINKS.link_document_to_node(doc_id, node_id, node_title)
    return {"status": "linked"}


@app.delete("/unlink")
def unlink_document(doc_id: str = Query(...), node_id: str = Query(...)):
    LINKS.unlink_document(doc_id, node_id)
    return {"status": "unlinked"}


@app.get("/book-metadata")
def book_metadata(title: str = Query(..., description="Index title, e.g. Berakhot, Genesis")):
    title = title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Missing title")

    if title in BOOK_META_CACHE:
        return BOOK_META_CACHE[title]

    try:
        raw = sefaria_raw_index(title)
        meta = extract_book_structure(raw)
        BOOK_META_CACHE[title] = meta
        return meta
    except requests.HTTPError as e:
        raise HTTPException(status_code=404, detail=f"Book metadata not found for '{title}': {e}") from e
    except Exception as e:
        logger.exception("Metadata error for title=%s", title)
        raise HTTPException(status_code=500, detail=f"Metadata error: {e}") from e


@app.get("/sefaria-data")
def sefaria_data(ref: str = Query(..., description="Sefaria ref (tref), e.g. Berakhot or Genesis 1")):
    ref = ref.strip()
    if not ref:
        raise HTTPException(status_code=400, detail="Missing ref")

    # Note: for many books, using title as tref works, but sometimes you’ll want a specific segment later.
    tref = ref

    # Build paths (URL-encode tref safely)
    tref_q = quote(tref, safe="")  # fully encode

    out: Dict[str, Any] = {"ref": tref}

    # Texts v3
    try:
        texts = sefaria_get_json(f"/api/v3/texts/{tref_q}")
        out["texts"] = summarize_texts_v3(texts)
    except Exception as e:
        out["texts"] = {"ok": False, "note": str(e)}

    # Links
    try:
        links = sefaria_get_json(f"/api/links/{tref_q}")
        out["links"] = summarize_links(links, limit=40)
    except Exception as e:
        out["links"] = {"count": 0, "items": [], "note": str(e)}

    # Related
    try:
        related = sefaria_get_json(f"/api/related/{tref_q}")
        out["related"] = summarize_related(related)
    except Exception as e:
        out["related"] = {"ok": False, "note": str(e)}

    return out


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("pyvisV3:app", host="127.0.0.1", port=8000, reload=True)
