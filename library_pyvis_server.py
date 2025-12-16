"""
library_pyvis_server.py

PyVis + FastAPI Sefaria Tree Explorer with manual linking.

Fixes in this version:
✅ No more "str object is not callable" (node_id naming collision fixed)
✅ Sefaria fetch is best-effort and WILL NOT 500 on timeouts
✅ Topics parser handles more Sefaria shapes (fixes “count but none returned”)
✅ Book-level refs fetch a small SAMPLE of links (ranked), instead of skipping entirely
✅ Text preview rendering is clean (paragraphs) like your library browser panel
✅ Restored sidebar "📍 currently selected node" indicator (pinpoint + pills)

Run:
  source .venv/bin/activate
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
UPLOAD_DIR.mkdir(exist_ok=True)

LINKS_FILE = Path(__file__).with_name("document_links.json")

# Sefaria call timeouts (tight, so UI never hangs)
TEXT_TIMEOUT = 10
OPTIONAL_TIMEOUT = 4

# Hard caps to prevent explosions
MAX_LINKS_RETURN = 35
MAX_TOPICS_RETURN = 25

# When we DO try book-level links, never try to pull everything
BOOK_LINKS_FETCH_LIMIT = 200


# ------------------------------------------------------------
# Document Links Manager
# ------------------------------------------------------------
class DocumentLinksManager:
    """
    Stores:
      - documents: { doc_id: {id, filename, filepath, uploaded_at, linked_nodes: []} }
      - node_links: { node_id: {node_id, node_title, documents:[{id, filename, linked_at}]} }
    """

    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.links = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.filepath.exists():
            try:
                return json.loads(self.filepath.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"documents": {}, "node_links": {}}

    def _save(self) -> None:
        self.filepath.write_text(json.dumps(self.links, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_document(self, doc_id: str, filename: str, filepath: str, uploaded_at: str) -> None:
        self.links["documents"][doc_id] = {
            "id": doc_id,
            "filename": filename,
            "filepath": filepath,
            "uploaded_at": uploaded_at,
            "linked_nodes": [],
        }
        self._save()

    def link_document_to_node(self, doc_id: str, node_id: str, node_title: str) -> None:
        if doc_id not in self.links["documents"]:
            raise ValueError(f"Document {doc_id} not found")

        doc = self.links["documents"][doc_id]
        if node_id not in doc["linked_nodes"]:
            doc["linked_nodes"].append(node_id)

        if node_id not in self.links["node_links"]:
            self.links["node_links"][node_id] = {
                "node_id": node_id,
                "node_title": node_title,
                "documents": [],
            }

        nl = self.links["node_links"][node_id]
        if doc_id not in [d["id"] for d in nl["documents"]]:
            nl["documents"].append(
                {"id": doc_id, "filename": doc["filename"], "linked_at": datetime.now().isoformat()}
            )

        self._save()

    def unlink_document(self, doc_id: str, node_id: str) -> None:
        if doc_id in self.links["documents"]:
            doc = self.links["documents"][doc_id]
            if node_id in doc["linked_nodes"]:
                doc["linked_nodes"].remove(node_id)

        if node_id in self.links["node_links"]:
            nl = self.links["node_links"][node_id]
            nl["documents"] = [d for d in nl["documents"] if d["id"] != doc_id]

        self._save()

    def get_documents(self) -> List[Dict[str, Any]]:
        return list(self.links["documents"].values())

    def get_node_documents(self, node_id: str) -> List[Dict[str, Any]]:
        node_data = self.links["node_links"].get(node_id)
        if not node_data:
            return []
        return node_data["documents"]

    def nodes_with_docs(self) -> set[str]:
        return set(self.links.get("node_links", {}).keys())


LINKS_MANAGER = DocumentLinksManager(LINKS_FILE)

# ------------------------------------------------------------
# Normalized tree helpers
# ------------------------------------------------------------
TreeNode = Dict[str, Any]


def fetch_full_library_index(force_refresh: bool = False) -> Any:
    if CACHE_FILE.exists() and not force_refresh:
        logger.info("Loading Sefaria index from cache: %s", CACHE_FILE)
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    logger.info("Fetching full Sefaria library index from %s", SEFARIA_INDEX_URL)
    resp = requests.get(SEFARIA_INDEX_URL, timeout=20)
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
    # Category
    if "category" in raw:
        title = raw["category"]
        he_title = raw.get("heCategory")
        path = parent_path + [title]
        children_raw = raw.get("contents", []) or []
        kids: List[TreeNode] = []
        for child_raw in children_raw:
            child_node = _normalize_node(child_raw, path)
            if child_node is not None:
                kids.append(child_node)
        return _make_category_node(title, he_title, path, kids)

    # Book
    if "title" in raw:
        title = raw["title"]
        he_title = raw.get("heTitle")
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


# ------------------------------------------------------------
# ID + lookup indexes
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
# PyVis node schema
# ------------------------------------------------------------
def to_pyvis_node(n: TreeNode, has_documents: bool = False) -> Dict[str, Any]:
    nid = make_node_id(n)
    ntype = n.get("type")
    title = n.get("title", "")
    he = n.get("heTitle")
    path = n.get("path", [])

    tooltip = " > ".join(path) if path else title
    if he:
        tooltip = f"{tooltip}\n{he}"
    if has_documents:
        tooltip = f"📄 {tooltip}"

    is_category = ntype in ("root", "category")

    color = None
    if has_documents:
        color = {
            "border": "#00ffd5",
            "background": "#071b1a",
            "highlight": {"border": "#7c4dff", "background": "#0b2a28"},
            "hover": {"border": "#7c4dff", "background": "#0b2a28"},
        }

    return {
        "id": nid,
        "label": title if title else nid,
        "title": tooltip,
        "group": ntype,
        "shape": "dot" if is_category else "box",
        "size": 18 if ntype == "root" else (13 if is_category else 8),
        "color": color,
        "data": {"type": ntype, "title": title, "heTitle": he, "path": path},
    }


def edge_from_parent(parent: TreeNode, child: TreeNode) -> Dict[str, str]:
    return {"from": make_node_id(parent), "to": make_node_id(child)}


# ------------------------------------------------------------
# Sefaria helpers (SAFE + FAST)
# ------------------------------------------------------------
def _norm(s: str) -> str:
    s = s.strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _quote_ref(ref: str) -> str:
    return requests.utils.quote(ref, safe="")


def _sefaria_get_json(path: str, timeout: int, params: Optional[Dict[str, Any]] = None) -> Any:
    """
    Returns JSON or None.
    NEVER raises (caller decides).
    """
    url = f"{SEFARIA_BASE}{path}"
    try:
        r = requests.get(url, timeout=timeout, params=params)
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    try:
        return r.json()
    except Exception:
        return None


def fetch_book_metadata(title: str) -> Dict[str, Any]:
    title_url = title.replace(" ", "_")
    data = _sefaria_get_json(f"/api/v2/raw/index/{title_url}", timeout=TEXT_TIMEOUT)
    if not data:
        raise HTTPException(status_code=404, detail=f"Failed to fetch book metadata for {title}")

    schema = data.get("schema") or {}
    section_names = schema.get("sectionNames") if isinstance(schema.get("sectionNames"), list) else []
    address_types = schema.get("addressTypes") if isinstance(schema.get("addressTypes"), list) else []

    return {
        "title": data.get("title") or title,
        "heTitle": data.get("heTitle"),
        "categories": data.get("categories") if isinstance(data.get("categories"), list) else [],
        "depth": schema.get("depth"),
        "sectionNames": section_names,
        "addressTypes": address_types,
        "ref": data.get("title") or title,
    }


def _extract_text_preview(texts: Dict[str, Any]) -> Dict[str, Any]:
    he = texts.get("he")
    en = texts.get("en") or texts.get("text")

    def head(val: Any, limit: int = 4) -> Any:
        if not val:
            return None
        if isinstance(val, list):
            out = []
            for x in val:
                if x and str(x).strip():
                    out.append(x)
                if len(out) >= limit:
                    break
            return out
        return val

    return {"he": head(he), "en": head(en)}


def _is_section_ref(ref: str) -> bool:
    # Any digits or ":" usually means this is not pure book-level.
    return bool(re.search(r"\d|:", ref))


def _best_link_ref(link_obj: Dict[str, Any], chosen_ref: str) -> Optional[str]:
    refs = link_obj.get("refs")
    if isinstance(refs, list) and len(refs) >= 2:
        a = refs[0]
        b = refs[1]
        if a and b:
            if str(a) == chosen_ref:
                return str(b)
            if str(b) == chosen_ref:
                return str(a)
            return str(b)

    for k in ("ref", "textReference", "sourceRef", "anchorRef"):
        v = link_obj.get(k)
        if v and isinstance(v, str):
            return v
    return None


def rank_links(chosen_ref: str, links: List[Dict[str, Any]], limit: int = 35) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    candidates: List[Dict[str, Any]] = []

    m = re.match(r"^([^0-9:]+)", chosen_ref)
    chosen_bookish = (m.group(1).strip() if m else chosen_ref).strip()

    for l in links:
        if not isinstance(l, dict):
            continue
        target = _best_link_ref(l, chosen_ref)
        if not target or target in seen:
            continue
        seen.add(target)
        candidates.append({"ref": target})

    def score(tref: str) -> float:
        s = 0.0
        s += max(0.0, 220.0 - len(tref))
        if tref.startswith(chosen_ref):
            s += 300.0
        if chosen_bookish and chosen_bookish in tref:
            s += 80.0
        if " on " in tref:
            s += 20.0
        return s

    candidates.sort(key=lambda x: score(x["ref"]), reverse=True)
    return candidates[:limit]


def _topic_label_from_any(obj: Any) -> Optional[str]:
    """
    Tries hard to extract a human label from whatever Sefaria returns.
    Handles common shapes from /api/ref-topic-links/{ref}.
    """
    if not obj:
        return None

    if isinstance(obj, str):
        return obj

    if not isinstance(obj, dict):
        return None

    for k in ("slug", "topicSlug", "topic_slug", "topic", "title", "en", "he", "name"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()

    topic_obj = obj.get("topic")
    if isinstance(topic_obj, dict):
        v = topic_obj.get("slug")
        if isinstance(v, str) and v.strip():
            return v.strip()

        title_obj = topic_obj.get("title")
        if isinstance(title_obj, str) and title_obj.strip():
            return title_obj.strip()
        if isinstance(title_obj, dict):
            v = title_obj.get("en") or title_obj.get("he")
            if isinstance(v, str) and v.strip():
                return v.strip()

        titles_obj = topic_obj.get("titles")
        if isinstance(titles_obj, dict):
            v = titles_obj.get("en") or titles_obj.get("he")
            if isinstance(v, str) and v.strip():
                return v.strip()

    for key in ("toTopic", "fromTopic"):
        t2 = obj.get(key)
        if isinstance(t2, dict):
            v = t2.get("slug")
            if isinstance(v, str) and v.strip():
                return v.strip()
            title_obj = t2.get("title")
            if isinstance(title_obj, dict):
                v = title_obj.get("en") or title_obj.get("he")
                if isinstance(v, str) and v.strip():
                    return v.strip()

    return None


def normalize_topics(topics: Any, limit: int = 25) -> List[str]:
    if not isinstance(topics, list):
        return []

    out: List[str] = []
    seen: set[str] = set()

    for item in topics:
        label = _topic_label_from_any(item)
        if not label:
            continue
        label = str(label)
        if label in seen:
            continue
        seen.add(label)
        out.append(label)
        if len(out) >= limit:
            break

    return out


def related_summary(related: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(related, dict):
        return {"counts": {"links": None, "sheets": None, "topics": None}, "topTopics": []}

    counts = {}
    for k in ("links", "sheets", "topics"):
        v = related.get(k)
        counts[k] = len(v) if isinstance(v, list) else None

    top_topics: List[str] = []
    topics = related.get("topics")
    if isinstance(topics, list):
        for item in topics[:20]:
            label = _topic_label_from_any(item)
            if label:
                top_topics.append(str(label))

    uniq = []
    seen = set()
    for x in top_topics:
        if x in seen:
            continue
        seen.add(x)
        uniq.append(x)

    return {"counts": counts, "topTopics": uniq[:15]}


def fetch_ref_info_safe(ref: str) -> Dict[str, Any]:
    qref = _quote_ref(ref)

    texts = _sefaria_get_json(f"/api/v3/texts/{qref}", timeout=TEXT_TIMEOUT) or {}
    he = texts.get("he")
    en = texts.get("en") or texts.get("text")

    if not he and not en:
        legacy = _sefaria_get_json(f"/api/texts/{qref}", timeout=TEXT_TIMEOUT)
        if isinstance(legacy, dict):
            he2 = legacy.get("he")
            en2 = legacy.get("text") or legacy.get("en")
            if he2 or en2:
                texts["he"] = he2
                texts["en"] = en2

    preview = _extract_text_preview(texts)
    is_book_level = not preview.get("he") and not preview.get("en")

    topics_raw = _sefaria_get_json(f"/api/ref-topic-links/{qref}", timeout=OPTIONAL_TIMEOUT)
    topics_raw = topics_raw if isinstance(topics_raw, list) else []
    topics_top = normalize_topics(topics_raw, limit=MAX_TOPICS_RETURN)

    related_raw = _sefaria_get_json(f"/api/related/{qref}", timeout=OPTIONAL_TIMEOUT)
    related_raw = related_raw if isinstance(related_raw, dict) else {}
    rel_summary = related_summary(related_raw)

    links_raw: List[Dict[str, Any]] = []
    links_top: List[Dict[str, Any]] = []
    links_count: Optional[int] = None
    links_sampled: bool = False

    if _is_section_ref(ref):
        links_resp = _sefaria_get_json(f"/api/links/{qref}", timeout=OPTIONAL_TIMEOUT)
        links_raw = links_resp if isinstance(links_resp, list) else []
        links_count = len(links_raw)
        links_top = rank_links(ref, links_raw, limit=MAX_LINKS_RETURN)
    else:
        links_resp = _sefaria_get_json(
            f"/api/links/{qref}",
            timeout=OPTIONAL_TIMEOUT,
            params={"with_text": 0, "skip": 0, "limit": BOOK_LINKS_FETCH_LIMIT},
        )
        if isinstance(links_resp, list):
            links_raw = links_resp
            links_count = len(links_raw)
            links_sampled = True
            links_top = rank_links(ref, links_raw, limit=MAX_LINKS_RETURN)
        else:
            links_count = None
            links_top = []

    return {
        "ref": ref,
        "isBookLevel": is_book_level,
        "textPreview": preview,
        "linksCount": links_count,
        "linksSampled": links_sampled,
        "linksTop": links_top,
        "topicsCount": len(topics_raw),
        "topicsTop": topics_top,
        "relatedSummary": rel_summary,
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
        bgcolor="#070b18",
        font_color="#e7ecff",
        cdn_resources="in_line",
    )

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
            "stabilization": { "iterations": 120, "fit": true },
            "barnesHut": { "gravitationalConstant": -11000, "springLength": 120, "springConstant": 0.055, "damping": 0.16 }
          },
          "edges": {
            "arrows": { "to": { "enabled": true, "scaleFactor": 0.55 } },
            "smooth": { "type": "dynamic" },
            "color": { "color": "rgba(120, 200, 255, 0.35)", "highlight": "#7c4dff", "hover": "#00ffd5" },
            "width": 1.2
          },
          "nodes": {
            "borderWidth": 1,
            "font": { "face": "ui-sans-serif, system-ui", "size": 14, "color": "#e7ecff" }
          },
          "groups": {
            "root":     { "shape": "dot", "color": { "border": "#7c4dff", "background": "#0a0f22" } },
            "category": { "shape": "dot", "color": { "border": "#00ffd5", "background": "#081a24" } },
            "book":     { "shape": "box", "color": { "border": "rgba(255,255,255,0.20)", "background": "rgba(255,255,255,0.05)" } }
          }
        }
        """
    )

    nodes_with_docs = LINKS_MANAGER.nodes_with_docs()

    root_node = to_pyvis_node(LIB_TREE, has_documents=("root" in nodes_with_docs))
    net.add_node(root_node["id"], **{k: v for k, v in root_node.items() if k not in ("id", "data")})
    net.nodes[-1]["data"] = root_node["data"]

    for child in LIB_TREE.get("children", []):
        cid = make_node_id(child)
        cn = to_pyvis_node(child, has_documents=(cid in nodes_with_docs))
        net.add_node(cn["id"], **{k: v for k, v in cn.items() if k not in ("id", "data")})
        net.nodes[-1]["data"] = cn["data"]
        e = edge_from_parent(LIB_TREE, child)
        net.add_edge(e["from"], e["to"])

    html = net.generate_html()

    inject = r"""
<style>
  :root{
    --bg: #070b18;
    --border: rgba(255,255,255,0.10);
    --muted: rgba(231,236,255,0.72);
    --text: #e7ecff;
  }
  body { margin: 0; background: var(--bg); font-family: ui-sans-serif, system-ui; }
  #topbar{
    position: fixed; top:0; left:0; right:0; z-index:10;
    display:flex; gap:10px; align-items:center;
    padding: 10px 12px;
    background: linear-gradient(180deg, rgba(10,14,34,0.90), rgba(10,14,34,0.55));
    backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--border);
  }
  #q{
    width: 420px; max-width: 50vw;
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: rgba(255,255,255,0.06);
    color: var(--text);
    outline: none;
  }
  .btn{
    padding: 10px 12px;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: rgba(255,255,255,0.07);
    color: var(--text);
    cursor: pointer;
    transition: transform .06s ease, box-shadow .18s ease, background .18s ease;
    user-select:none;
  }
  .btn:hover{ background: rgba(255,255,255,0.10); }
  .btn:active{ transform: translateY(1px); }

  #hint{ color: var(--muted); font-size: 12px; margin-left:auto; }

  #sidebar{
    position: fixed; right:0; top:0; bottom:0;
    width: 420px; max-width: 92vw;
    padding: 70px 14px 14px;
    background: rgba(10, 14, 34, 0.92);
    backdrop-filter: blur(12px);
    border-left: 1px solid var(--border);
    transform: translateX(104%);
    transition: transform .28s ease;
    z-index: 9;
    overflow-y: auto;
  }
  #sidebar.open{ transform: translateX(0); }

  .card{
    margin-bottom: 12px;
    padding: 14px;
    border-radius: 16px;
    background: rgba(255,255,255,0.05);
    border: 1px solid var(--border);
  }
  .card h3{ margin: 0 0 10px; font-size: 14px; letter-spacing: 0.5px; color: var(--text); }
  .muted{ color: var(--muted); font-size: 12px; line-height: 1.35; }

  .row{ display:flex; gap:8px; align-items:center; flex-wrap:wrap; }

  #uploadArea{
    border: 2px dashed rgba(255,255,255,0.18);
    border-radius: 16px;
    padding: 22px;
    text-align:center;
    cursor:pointer;
    transition: all .16s ease;
  }
  #uploadArea:hover{ border-color: rgba(0,255,213,0.35); background: rgba(0,255,213,0.05); }
  #uploadArea.dragover{ border-color: #7c4dff; background: rgba(124,77,255,0.10); }

  .doc-item{
    padding: 10px;
    margin: 8px 0;
    border-radius: 12px;
    background: rgba(255,255,255,0.06);
    border: 1px solid rgba(255,255,255,0.10);
    display:flex; align-items:center; gap: 10px;
  }
  .doc-name{ flex:1; color: var(--text); font-size: 12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }

  .pill{
    display:inline-flex; align-items:center; gap:6px;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid rgba(0,255,213,0.22);
    background: rgba(0,255,213,0.06);
    color: var(--text);
    font-size: 11px;
    max-width: 100%;
  }
  .pill.dim{
    border-color: rgba(255,255,255,0.14);
    background: rgba(255,255,255,0.06);
  }

  .section-title{
    margin: 12px 0 6px;
    font-size: 11px;
    letter-spacing: 1px;
    color: rgba(231,236,255,0.78);
  }
  .text-block{
    padding: 12px;
    border-radius: 14px;
    background: rgba(0,0,0,0.18);
    border: 1px solid rgba(255,255,255,0.08);
  }
  .text-block p{ margin: 0 0 10px; }
  .text-block p:last-child{ margin-bottom: 0; }

  .list{ margin: 0; padding-left: 18px; color: var(--text); font-size: 12px; }
  .list li{ margin: 6px 0; }

  .link-btn{
    border:none; background:none; padding:0; margin:0;
    cursor:pointer; text-align:left;
    color: #8ab4ff;
    font-size: 12px;
  }
  .link-btn:hover{ color: #c6d8ff; text-decoration: underline; }

  #log{
    position: fixed; bottom: 12px; left: 12px; z-index: 10;
    max-width: 540px;
    padding: 10px 12px;
    border-radius: 16px;
    background: rgba(255,255,255,0.06);
    border: 1px solid var(--border);
    color: rgba(231,236,255,0.85);
    font-size: 12px;
    white-space: pre-wrap;
  }
</style>

<div id="topbar">
  <input id="q" placeholder="Search title (Berakhot / ברכות / Shabbat / שבת)"/>
  <button class="btn" id="btnSearch">Search</button>
  <button class="btn" id="btnExpand" title="Expand the selected node">Expand Selected</button>
  <button class="btn" id="btnFocus" title="Focus selected node">Focus</button>
  <button class="btn" id="btnSidebar" title="Toggle panel">Panel</button>
  <div id="hint">Click node → Expand / Link / Fetch</div>
</div>

<div id="sidebar">
  <div class="card">
    <h3>📍 Selected Node</h3>

    <!-- Restored: pinpoint indicator + pills (like old iteration) -->
    <div id="selTitle" style="color:var(--text); font-size:13px; margin-bottom:8px;">📍 Nothing selected yet.</div>

    <div class="row" style="margin-bottom:8px;">
      <span class="pill dim" id="selTypePill" style="display:none;"></span>
      <span class="pill" id="selIdPill" style="display:none; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"></span>
    </div>

    <div class="muted" id="selInfo">Click a node to see its details here.</div>
  </div>

  <div class="card">
    <h3>📤 Upload</h3>
    <div id="uploadArea">
      <div class="muted">Drag & drop here<br/>or click to browse</div>
      <input type="file" id="fileInput" style="display:none" />
    </div>
  </div>

  <div class="card">
    <h3>📚 My Documents</h3>
    <div class="muted" id="docsEmpty" style="display:none;">No documents yet.</div>
    <div id="documentsList"></div>
  </div>

  <div class="card" id="nodeDocsCard" style="display:none;">
    <h3>🔗 Linked to this node</h3>
    <div id="nodeDocuments"></div>
  </div>

  <div class="card" id="bookMetaCard" style="display:none;">
    <h3>📘 Book Metadata</h3>
    <div class="muted" id="bookMetaBody"></div>
    <div style="margin-top:10px;">
      <button class="btn" id="btnFetchSefaria" style="width:100%;">Fetch Sefaria Data</button>
    </div>
  </div>

  <div class="card" id="sefariaCard" style="display:none;">
    <h3>🧠 Sefaria Data</h3>
    <div class="muted" id="sefariaBody"></div>
  </div>
</div>

<div id="log">Ready.</div>

<script>
  const expanded = new Set();
  let selectedNodeId = null;
  let selectedNode = null;

  function log(msg){ document.getElementById("log").textContent = msg; }

  async function fetchJSON(url, opts={}){
    const r = await fetch(url, opts);
    if(!r.ok){
      const t = await r.text().catch(()=> "");
      throw new Error("HTTP " + r.status + (t ? (" " + t) : ""));
    }
    return await r.json();
  }

  // --- Restored: sidebar selected node indicator (pinpoint + pills)
  function updateSelectedSidebar(nodeId, nodeObj){
    const titleEl = document.getElementById("selTitle");
    const infoEl  = document.getElementById("selInfo");
    const typeEl  = document.getElementById("selTypePill");
    const idEl    = document.getElementById("selIdPill");

    if(!nodeId){
      titleEl.textContent = "📍 Nothing selected yet.";
      infoEl.textContent = "Click a node to see its details here.";
      typeEl.style.display = "none";
      idEl.style.display = "none";
      return;
    }

    const label = (nodeObj && nodeObj.label) ? nodeObj.label : nodeId;
    const t = (nodeObj && nodeObj.data && nodeObj.data.type) ? nodeObj.data.type : (nodeObj && nodeObj.group ? nodeObj.group : "node");

    titleEl.textContent = "📍 " + label;
    infoEl.textContent = "ID: " + nodeId;

    typeEl.textContent = t;
    typeEl.style.display = "inline-flex";

    idEl.textContent = nodeId;
    idEl.style.display = "inline-flex";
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

  async function expandNode(id){
    if(!id) return;
    if(expanded.has(id)) return log("Already expanded: " + id);

    log("Expanding: " + id + " …");
    const payload = await fetchJSON("/children?node_id=" + encodeURIComponent(id));
    addNodesAndEdges(payload);
    expanded.add(id);
    log("Expanded " + id + " (+" + (payload.nodes?.length || 0) + " nodes)");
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
    network.focus(first, { scale: 1.3, animation: { duration: 450 } });
    log("Found " + hits.length + " hit(s). Focused: " + hits[0].label);
  }

  async function loadDocuments(){
    const data = await fetchJSON("/documents");
    const docs = data.documents || [];
    const list = document.getElementById("documentsList");
    const empty = document.getElementById("docsEmpty");
    empty.style.display = docs.length ? "none" : "block";

    list.innerHTML = docs.map(doc => `
      <div class="doc-item">
        <div class="doc-name" title="${doc.filename}">${doc.filename}</div>
        <button class="btn" style="padding:6px 10px; border-radius:12px;" onclick="linkDocument('${doc.id}')">Link</button>
      </div>
    `).join("");
  }

  async function loadNodeDocuments(nodeId){
    const data = await fetchJSON("/node-documents?node_id=" + encodeURIComponent(nodeId));
    const docs = data.documents || [];
    const card = document.getElementById("nodeDocsCard");
    const container = document.getElementById("nodeDocuments");
    card.style.display = "block";

    if(!docs.length){
      container.innerHTML = `<div class="muted">No documents linked.</div>`;
      return;
    }

    container.innerHTML = docs.map(d => `
      <div class="doc-item">
        <div class="doc-name">📄 ${d.filename}</div>
        <button class="btn" style="padding:6px 10px; border-radius:12px;" onclick="unlinkDocument('${d.id}', '${nodeId}')">Unlink</button>
      </div>
    `).join("");
  }

  async function uploadFile(file){
    const fd = new FormData();
    fd.append("file", file);
    log("Uploading " + file.name + " …");
    await fetchJSON("/upload", { method:"POST", body: fd });
    log("✓ Uploaded: " + file.name);
    await loadDocuments();
  }

  async function linkDocument(docId){
    if(!selectedNodeId) return log("Select a node first.");
    const fd = new FormData();
    fd.append("doc_id", docId);
    fd.append("node_id", selectedNodeId);
    fd.append("node_title", selectedNode?.label || selectedNodeId);

    log("Linking …");
    await fetchJSON("/link", { method:"POST", body: fd });
    log("✓ Linked.");

    const n = nodes.get(selectedNodeId);
    if(n){
      nodes.update({ id: selectedNodeId, color: {
        border:"#00ffd5", background:"#071b1a",
        highlight:{border:"#7c4dff", background:"#0b2a28"},
        hover:{border:"#7c4dff", background:"#0b2a28"}
      }});
    }
    await loadNodeDocuments(selectedNodeId);
  }

  async function unlinkDocument(docId, nodeId){
    log("Unlinking …");
    await fetchJSON("/unlink?doc_id=" + encodeURIComponent(docId) + "&node_id=" + encodeURIComponent(nodeId), { method:"DELETE" });
    log("✓ Unlinked.");
    await loadNodeDocuments(nodeId);
  }

  function normalizeText(val){
    if(!val) return "";
    if(Array.isArray(val)){
      return val
        .filter(x => x && String(x).trim().length)
        .map(x => `<p>${x}</p>`)
        .join("");
    }
    return `<p>${String(val)}</p>`;
  }

  function renderBookMeta(meta){
    const card = document.getElementById("bookMetaCard");
    const body = document.getElementById("bookMetaBody");
    card.style.display = "block";

    const cats = (meta.categories || []).join(" » ");
    const sect = (meta.sectionNames || []).join(" | ");
    const addr = (meta.addressTypes || []).join(" | ");

    body.innerHTML = `
      <div><span class="pill">Title</span> <span style="margin-left:8px; color:var(--text);">${meta.title || ""}</span></div>
      ${cats ? `<div style="margin-top:8px;"><span class="pill">Categories</span> <span style="margin-left:8px; color:var(--text);">${cats}</span></div>` : ""}
      <div style="margin-top:8px;"><span class="pill">Depth</span> <span style="margin-left:8px; color:var(--text);">${meta.depth ?? "?"}</span></div>
      ${sect ? `<div style="margin-top:8px;"><span class="pill">Section Names</span> <span style="margin-left:8px; color:var(--text);">${sect}</span></div>` : ""}
      ${addr ? `<div style="margin-top:8px;"><span class="pill">Address Types</span> <span style="margin-left:8px; color:var(--text);">${addr}</span></div>` : ""}
      <div style="margin-top:10px;" class="muted">Ref: <span style="color:var(--text)">${meta.ref || meta.title}</span></div>
    `;
  }

  function renderSefariaData(payload){
    const card = document.getElementById("sefariaCard");
    const body = document.getElementById("sefariaBody");
    card.style.display = "block";

    const ref = payload.ref;
    const preview = payload.textPreview || {};
    const heHTML = normalizeText(preview.he);
    const enHTML = normalizeText(preview.en);
    const hasAnyText = (preview.he || preview.en);

    const links = payload.linksTop || [];
    const topics = payload.topicsTop || [];
    const rel = payload.relatedSummary || {counts:{}, topTopics:[]};

    const linksCount = payload.linksCount;
    const sampled = !!payload.linksSampled;

    const linksLine =
      (linksCount === null || linksCount === undefined)
        ? `<span class="muted">(failed / timed out)</span>`
        : `<b style="color:var(--text);">${linksCount}</b>${sampled ? ` <span class="muted">(sample)</span>` : ""}`;

    body.innerHTML = `
      <div class="muted"><span class="pill">Ref</span> <span style="margin-left:8px; color:var(--text)">${ref}</span></div>

      <div class="section-title">TEXT PREVIEW</div>
      <div class="text-block">
        <div class="muted" style="margin-bottom:6px;">HEBREW</div>
        <div>${preview.he ? heHTML : "<span class='muted'>No Hebrew text for this ref.</span>"}</div>
        <div class="muted" style="margin:10px 0 6px;">ENGLISH</div>
        <div>${preview.en ? enHTML : "<span class='muted'>No English text for this ref.</span>"}</div>
      </div>

      ${(!hasAnyText && payload.isBookLevel) ? `
        <div class="section-title">NOTE</div>
        <div class="text-block">
          <div class="muted">
            This is a <b>book-level</b> reference. Links/topics still exist, but text usually appears once you drill down to a section ref (chapter/daf/halakhah).
          </div>
        </div>
      ` : ""}

      <div class="section-title">LINKS</div>
      <div class="text-block">
        <div class="muted">Links count: ${linksLine}</div>
        ${links.length ? `
          <ul class="list">
            ${links.map(x => `
              <li><button class="link-btn" onclick="jumpRef('${x.ref.replaceAll("'", "\\'")}')">${x.ref}</button></li>
            `).join("")}
          </ul>
        ` : `<div class="muted" style="margin-top:8px;">No link refs returned (or timed out). Try a section-level ref for better results.</div>`}
      </div>

      <div class="section-title">TOPICS</div>
      <div class="text-block">
        <div class="muted">Topics count: <b style="color:var(--text)">${payload.topicsCount ?? 0}</b></div>
        ${topics.length ? `
          <ul class="list">
            ${topics.map(t => `<li>${t}</li>`).join("")}
          </ul>
        ` : `<div class="muted" style="margin-top:8px;">We couldn’t parse topic labels for this ref (Sefaria shape varies).</div>`}
      </div>

      <div class="section-title">RELATED (BEST-EFFORT)</div>
      <div class="text-block">
        <div class="muted">counts: links=${rel.counts?.links ?? "n/a"}, sheets=${rel.counts?.sheets ?? "n/a"}, topics=${rel.counts?.topics ?? "n/a"}</div>
        ${rel.topTopics?.length ? `
          <div class="muted" style="margin-top:8px;">Top related topics:</div>
          <ul class="list">
            ${rel.topTopics.map(t => `<li>${t}</li>`).join("")}
          </ul>
        ` : ""}
      </div>
    `;
  }

  async function fetchBookMetaForSelected(){
    if(!selectedNodeId || !selectedNode) return;
    const data = selectedNode.data || {};
    if(data.type !== "book") return;

    const title = data.title || selectedNode.label || "";
    if(!title) return;

    log("Fetching book metadata …");
    const meta = await fetchJSON("/book-metadata?title=" + encodeURIComponent(title));
    renderBookMeta(meta);
    log("✓ Book metadata loaded.");
  }

  async function fetchSefariaForSelected(){
    if(!selectedNode) return;
    const data = selectedNode.data || {};
    const ref = data.title || selectedNode.label || selectedNodeId;
    if(!ref) return;

    log("Fetching Sefaria data …");
    const payload = await fetchJSON("/sefaria/ref-info?ref=" + encodeURIComponent(ref));
    renderSefariaData(payload);
    log("✓ Sefaria data loaded.");
  }

  function jumpRef(ref){
    log("Jump ref: " + ref);
    fetchJSON("/sefaria/ref-info?ref=" + encodeURIComponent(ref))
      .then(renderSefariaData)
      .catch(e => log("Jump failed: " + e));
  }
  window.jumpRef = jumpRef;
  window.linkDocument = linkDocument;
  window.unlinkDocument = unlinkDocument;

  network.on("click", async function(params){
    if(!params.nodes.length) return;

    selectedNodeId = params.nodes[0];
    selectedNode = nodes.get(selectedNodeId);

    document.getElementById("sidebar").classList.add("open");

    // Restored selected node indicator (📍 + pills)
    updateSelectedSidebar(selectedNodeId, selectedNode);

    try { await loadNodeDocuments(selectedNodeId); } catch(_) {}

    const t = selectedNode?.data?.type;
    if(t === "book"){
      document.getElementById("bookMetaCard").style.display = "block";
      document.getElementById("sefariaCard").style.display = "none";
      try { await fetchBookMetaForSelected(); } catch(e){ log("Book metadata failed: " + e); }
    }else{
      document.getElementById("bookMetaCard").style.display = "none";
      document.getElementById("sefariaCard").style.display = "none";
    }

    log("Selected: " + (selectedNode?.label || selectedNodeId));
  });

  document.getElementById("btnExpand").addEventListener("click", async ()=>{
    if(!selectedNodeId) return log("No node selected.");
    try { await expandNode(selectedNodeId); }
    catch(e){ log("Expand failed: " + e); }
  });

  document.getElementById("btnFocus").addEventListener("click", ()=>{
    if(!selectedNodeId) return log("No node selected.");
    network.focus(selectedNodeId, { scale: 1.2, animation: { duration: 350 } });
  });

  document.getElementById("btnSearch").addEventListener("click", async ()=>{
    const q = document.getElementById("q").value.trim();
    try { await searchTitles(q); } catch(e){ log("Search failed: " + e); }
  });

  document.getElementById("q").addEventListener("keydown", (e)=>{
    if(e.key === "Enter") document.getElementById("btnSearch").click();
  });

  document.getElementById("btnSidebar").addEventListener("click", ()=>{
    document.getElementById("sidebar").classList.toggle("open");
  });

  document.getElementById("btnFetchSefaria").addEventListener("click", async ()=>{
    try { await fetchSefariaForSelected(); }
    catch(e){ log("Fetch Sefaria failed: " + e); }
  });

  const uploadArea = document.getElementById("uploadArea");
  const fileInput = document.getElementById("fileInput");

  uploadArea.addEventListener("click", ()=> fileInput.click());
  uploadArea.addEventListener("dragover", (e)=>{ e.preventDefault(); uploadArea.classList.add("dragover"); });
  uploadArea.addEventListener("dragleave", ()=> uploadArea.classList.remove("dragover"));
  uploadArea.addEventListener("drop", async (e)=>{
    e.preventDefault(); uploadArea.classList.remove("dragover");
    if(e.dataTransfer.files.length){
      try { await uploadFile(e.dataTransfer.files[0]); }
      catch(err){ log("Upload failed: " + err); }
    }
  });
  fileInput.addEventListener("change", async (e)=>{
    if(e.target.files.length){
      try { await uploadFile(e.target.files[0]); }
      catch(err){ log("Upload failed: " + err); }
    }
  });

  loadDocuments().catch(()=>{});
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
def children(node_id: str = Query(..., description="Node id like root or Talmud>Bavli")):
    parent = NODE_INDEX.get(node_id)
    if not parent:
        return JSONResponse({"parent": node_id, "nodes": [], "edges": [], "error": "unknown node_id"}, status_code=404)

    kids = parent.get("children", []) or []
    nodes_with_docs = LINKS_MANAGER.nodes_with_docs()

    nodes_out = [to_pyvis_node(k, has_documents=(make_node_id(k) in nodes_with_docs)) for k in kids]
    edges_out = [edge_from_parent(parent, k) for k in kids]
    return {"parent": node_id, "nodes": nodes_out, "edges": edges_out}


@app.get("/search")
def search(query: str = Query(..., description="Title search (English or Hebrew)")):
    qn = _norm(query)
    if not qn:
        return {"hits": [], "nodes": [], "edges": []}

    hits_ids: List[str] = []
    for k in TITLE_INDEX.keys():
        if qn in _norm(k):
            hits_ids.extend(TITLE_INDEX[k])
            if len(hits_ids) >= 20:
                break

    seen = set()
    hits_ids = [x for x in hits_ids if not (x in seen or seen.add(x))]

    hits: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    nodes_with_docs = LINKS_MANAGER.nodes_with_docs()

    for nid in hits_ids[:10]:
        n = NODE_INDEX.get(nid)
        if not n:
            continue

        hit_node = to_pyvis_node(n, has_documents=(nid in nodes_with_docs))
        hits.append({"id": hit_node["id"], "label": hit_node["label"]})
        nodes.append(hit_node)

        path = n.get("path", [])
        if path:
            parent_path = path[:-1]
            if parent_path:
                parent_id = ">".join(parent_path)
                parent_node = NODE_INDEX.get(parent_id)
                if parent_node:
                    pn = to_pyvis_node(parent_node, has_documents=(parent_id in nodes_with_docs))
                    nodes.append(pn)
                    edges.append({"from": pn["id"], "to": hit_node["id"]})
            else:
                edges.append({"from": "root", "to": hit_node["id"]})

    uniq_nodes = {n["id"]: n for n in nodes}
    uniq_edges = {e["from"] + "->" + e["to"]: e for e in edges}
    return {"hits": hits, "nodes": list(uniq_nodes.values()), "edges": list(uniq_edges.values())}


@app.post("/upload")
async def upload_document(file: UploadFile = File(...)):
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty upload")

    doc_id = hashlib.sha256(content).hexdigest()[:12]
    filename = file.filename or "untitled"

    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", filename).strip("_")
    filepath = UPLOAD_DIR / f"{doc_id}_{safe_name}"
    filepath.write_bytes(content)

    LINKS_MANAGER.add_document(
        doc_id=doc_id,
        filename=filename,
        filepath=str(filepath),
        uploaded_at=datetime.now().isoformat(),
    )
    return {"id": doc_id, "filename": filename}


@app.post("/link")
async def link_document(doc_id: str = Form(...), node_id: str = Form(...), node_title: str = Form(...)):
    try:
        LINKS_MANAGER.link_document_to_node(doc_id, node_id, node_title)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"status": "linked"}


@app.delete("/unlink")
async def unlink_document(doc_id: str = Query(...), node_id: str = Query(...)):
    LINKS_MANAGER.unlink_document(doc_id, node_id)
    return {"status": "unlinked"}


@app.get("/documents")
async def get_documents():
    return {"documents": LINKS_MANAGER.get_documents()}


@app.get("/node-documents")
async def get_node_documents(node_id: str = Query(...)):
    return {"documents": LINKS_MANAGER.get_node_documents(node_id)}


@app.get("/book-metadata")
def book_metadata(title: str = Query(..., description="Sefaria index title")):
    return fetch_book_metadata(title)


@app.get("/sefaria/ref-info")
def sefaria_ref_info(ref: str = Query(..., description="Ref string to query Sefaria")):
    try:
        return fetch_ref_info_safe(ref)
    except Exception as e:
        logger.exception("Sefaria ref-info failed for %s", ref)
        return {
            "ref": ref,
            "isBookLevel": True,
            "textPreview": {"he": None, "en": None},
            "linksCount": None,
            "linksSampled": False,
            "linksTop": [],
            "topicsCount": 0,
            "topicsTop": [],
            "relatedSummary": {"counts": {"links": None, "sheets": None, "topics": None}, "topTopics": []},
            "error": str(e),
        }


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("library_pyvis_server:app", host="127.0.0.1", port=8000, reload=True)