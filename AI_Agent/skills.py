import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import shutil
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from math import sqrt
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import requests
from dotenv import load_dotenv
from openai import OpenAI
from PIL import Image, ImageOps

try:
    from sentence_transformers import SentenceTransformer
except Exception:  # noqa: BLE001
    SentenceTransformer = None


load_dotenv(override=True)

# pillow-heif includes native DLLs that Windows security policy can block.
# Keep that optional dependency from preventing the whole agent (including
# text-only skills) from importing.
try:
    from pillow_heif import register_heif_opener
except Exception as exc:  # noqa: BLE001
    register_heif_opener = None
    _heif_import_error = exc
else:
    _heif_import_error = None

DB_NAME = os.getenv("WIKI_DB_NAME", "wiki_knowledge.db")
_ACTIVE_DB: ContextVar[Optional[str]] = ContextVar("active_wiki_db", default=None)
_DEVICE_DB_LOCK = threading.Lock()


def _base_db_path() -> Path:
    path = Path(DB_NAME).expanduser()
    return path if path.is_absolute() else Path(__file__).resolve().parent / path


def _active_db_path() -> str:
    return _ACTIVE_DB.get() or str(_base_db_path())


@contextmanager
def use_device_database(device_id: str):
    """Route requests to a shared or per-device Wiki database."""
    # Integration mode: every client connected to this API shares wiki_knowledge.db.
    # The default remains isolated so existing deployments do not silently change behavior.
    device_mode = os.getenv("WIKI_DEVICE_MODE", "isolated").strip().lower()
    if device_mode in {"shared", "common", "team"}:
        yield
        return

    import hashlib

    db_path = _base_db_path()
    device_key = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:32]
    device_path = db_path.parent / "device_databases" / f"{device_key}.db"
    with _DEVICE_DB_LOCK:
        device_path.parent.mkdir(parents=True, exist_ok=True)
        if not device_path.exists():
            if db_path.exists():
                shutil.copy2(db_path, device_path)
            else:
                conn = sqlite3.connect(str(device_path))
                try:
                    conn.execute("CREATE TABLE IF NOT EXISTS wiki_notebooks (topic TEXT PRIMARY KEY, summary TEXT NOT NULL, content TEXT NOT NULL, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, embedding TEXT NOT NULL)")
                    conn.commit()
                finally:
                    conn.close()
    token = _ACTIVE_DB.set(str(device_path))
    try:
        # Device databases may have been copied before the graph tables were
        # introduced.  Migrate them lazily when the request enters the scope.
        init_wiki_database()
        yield
    finally:
        _ACTIVE_DB.reset(token)
@contextmanager
def use_mirror_database(device_id: str):
    """[v4] Per-phone copy of the notes the app keeps on the phone.

    The iOS app is the source of truth for its notes; it syncs a copy here only
    so the server can build a knowledge graph and rank related notes.  Each
    phone gets its own database (independent of WIKI_DEVICE_MODE) that starts
    empty, so related notes never point at notes the phone does not have.
    """
    import hashlib

    device_key = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:32]
    mirror_path = _base_db_path().parent / "mirror_databases" / f"{device_key}.db"
    with _DEVICE_DB_LOCK:
        mirror_path.parent.mkdir(parents=True, exist_ok=True)
    token = _ACTIVE_DB.set(str(mirror_path))
    try:
        init_wiki_database()
        yield
    finally:
        _ACTIVE_DB.reset(token)


DEFAULT_BASE_URL = "https://air.cgu.edu.tw/cgullmapi/v1"
DEFAULT_VISION_MODEL = "gpt-6-luna"
# MODIFIED: Use a multilingual embedding model because Wiki queries and notes
# are primarily Traditional Chinese. The model is cached in the local runtime.
WIKI_EMBED_MODEL = os.getenv(
    "WIKI_EMBED_MODEL",
    "paraphrase-multilingual-MiniLM-L12-v2",
).strip()


def build_openai_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL", DEFAULT_BASE_URL).strip()
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is missing. Put it in .env first.")
    return OpenAI(base_url=base_url, api_key=api_key)


def available_model_ids(client: OpenAI) -> List[str]:
    try:
        models = client.models.list()
        return [getattr(item, "id", str(item)) for item in models.data]
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: could not list models: {exc}")
        return []


def choose_vision_model(client: OpenAI) -> str:
    requested = os.getenv("VISION_MODEL", os.getenv("MODEL", DEFAULT_VISION_MODEL)).strip()
    models = available_model_ids(client)
    if requested in models:
        return requested

    if models:
        preferred_prefixes = ("qwen3-vl", "qwen3.5", "qwen3", "qwen")
        for prefix in preferred_prefixes:
            for model_id in models:
                if model_id.startswith(prefix):
                    print(f"WARNING: VISION_MODEL='{requested}' not found. Auto-switching to '{model_id}'.")
                    return model_id
        print(
            f"WARNING: VISION_MODEL='{requested}' not found. Auto-switching to first available model '{models[0]}'."
        )
        return models[0]

    print(f"WARNING: no models listed. Using requested model '{requested}'.")
    return requested


def init_wiki_database() -> None:
    conn = sqlite3.connect(_active_db_path())
    try:
        conn.execute(
            '''
            CREATE TABLE IF NOT EXISTS wiki_notebooks (
                topic TEXT PRIMARY KEY,
                summary TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                embedding TEXT NOT NULL
            )
            '''
        )
        conn.executescript(
            '''
            CREATE TABLE IF NOT EXISTS kg_entities (
                entity_id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_name TEXT NOT NULL UNIQUE,
                entity_type TEXT NOT NULL DEFAULT 'concept',
                description TEXT NOT NULL DEFAULT '',
                aliases_json TEXT NOT NULL DEFAULT '[]',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS kg_mentions (
                note_topic TEXT NOT NULL,
                entity_id INTEGER NOT NULL,
                mention TEXT NOT NULL,
                attributes_json TEXT NOT NULL DEFAULT '{}',
                confidence REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (note_topic, entity_id, mention),
                FOREIGN KEY(entity_id) REFERENCES kg_entities(entity_id)
            );
            CREATE TABLE IF NOT EXISTS kg_relations (
                relation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                note_topic TEXT NOT NULL,
                subject_id INTEGER NOT NULL,
                predicate TEXT NOT NULL,
                object_id INTEGER,
                object_text TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0.0,
                FOREIGN KEY(subject_id) REFERENCES kg_entities(entity_id),
                FOREIGN KEY(object_id) REFERENCES kg_entities(entity_id)
            );
            CREATE INDEX IF NOT EXISTS idx_kg_mentions_entity ON kg_mentions(entity_id);
            CREATE INDEX IF NOT EXISTS idx_kg_relations_subject ON kg_relations(subject_id);
            CREATE INDEX IF NOT EXISTS idx_kg_relations_object ON kg_relations(object_id);
            '''
        )
        conn.commit()
    finally:
        conn.close()


init_wiki_database()


@lru_cache(maxsize=1)
def _embed_model():
    if SentenceTransformer is None:
        print("WARNING: sentence-transformers is unavailable; falling back to heuristic similarity.")
        return None
    try:
        print("Loading SentenceTransformer model...")
        # MODIFIED: The previous English-focused model underperformed on
        # Chinese semantic queries.
        return SentenceTransformer(WIKI_EMBED_MODEL)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: failed to load SentenceTransformer model: {exc}")
        return None


def _path_to_data_url(image_path: str) -> str:
    path = Path(image_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")

    if path.suffix.lower() in {".heic", ".heif"}:
        if register_heif_opener is None:
            raise ValueError(
                "Cannot read HEIC/HEIF because pillow-heif could not load its Windows DLL. "
                "Windows security policy may have blocked it. Convert the image to JPG/PNG "
                "or allow pillow-heif, then retry."
            ) from _heif_import_error
        register_heif_opener()

    try:
        with Image.open(path) as image:
            image = ImageOps.exif_transpose(image).convert("RGB")
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=92, optimize=True)
    except Exception as exc:
        raise ValueError(f"Unsupported or unreadable image file: {path}") from exc

    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"

def _tokenize(text: str) -> List[str]:
    tokens: List[str] = []
    for token in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", (text or "").lower()):
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            if len(token) == 1:
                tokens.append(token)
            else:
                tokens.extend(
                    token[index : index + 2]
                    for index in range(len(token) - 1)
                )
        else:
            tokens.append(token)
    return tokens


def _heuristic_embedding(text: str, dim: int = 256) -> List[float]:
    vec = [0.0] * dim
    tokens = _tokenize(text)
    if not tokens:
        return vec
    for token in tokens:
        digest = hashlib.sha1(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[idx] += sign
    norm = sqrt(sum(v * v for v in vec))
    if norm:
        vec = [v / norm for v in vec]
    return vec


def _encode_text(text: str) -> List[float]:
    model = _embed_model()
    if model is None:
        return _heuristic_embedding(text)

    try:
        return model.encode(text, normalize_embeddings=True).tolist()
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: embedding failed, using heuristic fallback: {exc}")
        return _heuristic_embedding(text)


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sqrt(sum(x * x for x in a))
    norm_b = sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "").lower()


def _wiki_rows() -> List[tuple]:
    conn = sqlite3.connect(_active_db_path())
    try:
        rows = conn.execute(
            "SELECT topic, summary, content, embedding FROM wiki_notebooks"
        ).fetchall()
        return rows
    finally:
        conn.close()


def _candidate_text(topic: str, summary: str, content: str) -> str:
    content_snippet = content[:1800] if content else ""
    return f"{topic}\n{summary}\n{content_snippet}"


def _score_candidate(query: str, topic: str, summary: str, content: str, query_vec: List[float]) -> float:
    candidate_text = _candidate_text(topic, summary, content)
    candidate_vec = _encode_text(candidate_text)
    score = _cosine_similarity(query_vec, candidate_vec)

    norm_query = _normalize_text(query)
    norm_topic = _normalize_text(topic)
    norm_summary = _normalize_text(summary)

    if norm_query and norm_query == norm_topic:
        score += 0.35
    elif norm_topic and (norm_topic in norm_query or norm_query in norm_topic):
        score += 0.18

    query_tokens = set(_tokenize(query))
    topic_tokens = set(_tokenize(topic))
    summary_tokens = set(_tokenize(summary))
    content_tokens = set(_tokenize(content[:1800]))
    evidence_tokens = topic_tokens | summary_tokens | content_tokens
    overlap = len(query_tokens & evidence_tokens)
    if overlap:
        score += min(0.08, 0.02 * overlap)

    # [v3] The subject-evidence penalty is applied once, in search_wiki_pages,
    # after the stored-vector score is merged. Applying it here as well made
    # notes without shared words score x0.36 instead of x0.60.
    return min(score, 1.0)


def filter_local_notes(query: str, notes: List[Dict[str, Any]], target_topic: Optional[str] = None) -> List[Dict[str, Any]]:
    """Re-rank phone candidates without reading or writing SQLite."""
    query = (query or "").strip()
    vec = _encode_text(query) if query else []
    accepted = []
    for note in notes:
        if not isinstance(note, dict) or not note.get("topic"):
            continue
        topic = str(note["topic"])
        summary = str(note.get("summary") or "")
        content = str(note.get("content") or "")
        exact = bool(query and _normalize_text(query) == _normalize_text(topic))
        selected = bool(target_topic and topic == target_topic)
        score = _score_candidate(query, topic, summary, content, vec) if vec else 0.0
        overlap = set(_tokenize(query)) & set(_tokenize(topic + " " + summary + " " + content[:1800]))
        if not overlap:
            score *= 0.60
        keep = selected or exact or score >= RELATED_MIN_SCORE
        print(f"[local filter] {topic!r}: score={score:.3f}, accepted={keep}")
        if keep:
            accepted.append({**note, "score": round(score, 4)})
    accepted.sort(key=lambda n: (n["topic"] == target_topic, n["score"]), reverse=True)
    return accepted[:5]


def analyze_photo_content(image_path: str, user_request: str = "Please describe the image and list wiki-ready details.") -> str:
    print(f"DEBUG [vision] analyzing image: {image_path}")

    client = build_openai_client()
    model = choose_vision_model(client)
    data_url = _path_to_data_url(image_path)

    messages = [
        {
            "role": "system",
            "content": (
                "You are an image understanding assistant. Answer in concise Traditional Chinese. "
                "Follow only the user's stated request. Describe only information visible in the image. "
                "Do not add background knowledge, recommendations, web search results, or claims that cannot be verified from the image."
            ),
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"User request: {user_request}"},
                {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
            ],
        },
    ]

    try:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=1,
        )
        text = response.choices[0].message.content if response.choices else ""
        return text or "Image analysis failed: model returned no content."
    except Exception as exc:  # noqa: BLE001
        return f"Image analysis failed: {exc}"


def search_online_info(query: str) -> str:
    print(f"DEBUG [tavily] searching: {query}")

    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        err = "TAVILY_API_KEY is missing. Put it in .env first."
        print(f"DEBUG [tavily] {err}")
        return err

    url = os.getenv("TAVILY_API_URL", "https://api.tavily.com/search").strip()
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    project_id = os.getenv("TAVILY_PROJECT", "").strip()
    if project_id:
        headers["X-Project-ID"] = project_id

    payload = {
        "query": query,
        "search_depth": os.getenv("TAVILY_SEARCH_DEPTH", "basic").strip() or "basic",
        "max_results": int(os.getenv("TAVILY_MAX_RESULTS", "5")),
        "include_answer": os.getenv("TAVILY_INCLUDE_ANSWER", "true").strip().lower() not in {"0", "false", "no"},
        "include_raw_content": os.getenv("TAVILY_INCLUDE_RAW_CONTENT", "false").strip().lower() in {"1", "true", "yes"},
        "topic": "general",
    }

    try:
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        if response.status_code != 200:
            return f"Tavily request failed ({response.status_code}): {response.text}"

        data = response.json()
        results = data.get("results", [])
        lines = [
            "Tavily connection OK.",
            f"request_id: {data.get('request_id', '(no request_id)')}",
            f"response_time: {data.get('response_time', '(no response_time)')}",
            "",
            "Top results:",
        ]
        for i, item in enumerate(results, start=1):
            lines.append(f"{i}. {item.get('title', '')}")
            lines.append(f"   URL: {item.get('url', '')}")
            lines.append(f"   score: {item.get('score', '')}")
            lines.append(f"   content: {item.get('content', '')}")
            lines.append("")
        return "\n".join(lines).strip()
    except requests.RequestException as exc:
        return f"Tavily request error: {exc}"
    except ValueError as exc:
        return f"Tavily response is not valid JSON: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"Tavily unexpected error: {exc}"


# MODIFIED: 0.45 filters weak multilingual-model matches (for example,
# unrelated questions that otherwise receive a generic ~0.39 score).
def search_wiki_pages(query: str, top_k: int = 5, min_score: float = 0.45) -> Dict[str, Any]:
    query = (query or "").strip()
    rows = _wiki_rows()
    if not rows:
        return {"query": query, "status": "empty", "exact": None, "candidates": []}

    query_vec = _encode_text(query)
    use_stored_embedding = _embed_model() is not None
    scored: List[Dict[str, Any]] = []
    exact_match: Optional[Dict[str, Any]] = None
    norm_query = _normalize_text(query)

    for topic, summary, content, embedding_json in rows:
        stored_vec: List[float]
        try:
            stored_vec = json.loads(embedding_json)
            if not isinstance(stored_vec, list):
                stored_vec = []
        except Exception:
            stored_vec = []

        score = _score_candidate(query, topic, summary, content, query_vec)
        if (
            use_stored_embedding
            and stored_vec
            and len(stored_vec) == len(query_vec)
        ):
            score = max(score, _cosine_similarity(query_vec, stored_vec))

        # MODIFIED: Apply the subject-evidence penalty after the stored-vector
        # score too; otherwise a generic embedding match could bypass it.
        query_tokens = set(_tokenize(query))
        evidence_tokens = set(_tokenize(topic)) | set(_tokenize(summary)) | set(_tokenize(content[:1800]))
        evidence_overlap = len(query_tokens & evidence_tokens)
        if evidence_overlap == 0:
            score *= 0.60
        elif evidence_overlap == 1 and len(query_tokens) >= 3 and score < 0.70:
            score *= 0.65

        item = {
            "topic": topic,
            "summary": summary,
            "content": content,
            "score": round(score, 4),
        }
        scored.append(item)

        if norm_query and norm_query == _normalize_text(topic):
            exact_match = item

    scored.sort(key=lambda item: item["score"], reverse=True)
    candidates = [item for item in scored[:top_k] if item["score"] >= min_score]

    status = "none"
    if exact_match:
        status = "exact"
    elif candidates:
        status = "related"

    return {
        "query": query,
        "status": status,
        "exact": exact_match,
        "candidates": candidates,
    }

# 關聯筆記沒有共同實體時，語意分數至少要這麼高（和 search_wiki_pages 的預設門檻一致）
RELATED_MIN_SCORE = float(os.getenv("WIKI_RELATED_MIN_SCORE", "0.60"))


def get_related_wiki_pages(
    topic: str,
    top_k: int = 3,
    min_score: float = 0.0,
) -> Dict[str, Any]:
    rows = _wiki_rows()
    normalized_topic = _normalize_text(topic)

    current_page = next(
        (row for row in rows if _normalize_text(row[0]) == normalized_topic),
        None,
    )
    if current_page is None:
        return {
            "status": "not_found",
            "source_topic": topic,
            "candidates": [],
        }

    current_topic, summary, content, _embedding = current_page
    query = f"{current_topic}\n{summary}\n{content[:1000]}"

    result = search_wiki_pages(
        query=query,
        top_k=len(rows),
        min_score=0.0,
    )

    shared_counts: Dict[str, int] = {}
    try:
        with sqlite3.connect(_active_db_path()) as conn:
            shared_rows = conn.execute("""
                SELECT m2.note_topic, COUNT(DISTINCT m1.entity_id)
                FROM kg_mentions m1 JOIN kg_mentions m2 ON m1.entity_id=m2.entity_id
                JOIN kg_entities e ON e.entity_id=m1.entity_id
                WHERE m1.note_topic=? AND m2.note_topic<>?
                  AND e.entity_type IN ('person','organization','event','object')
                GROUP BY m2.note_topic
            """, (current_topic, current_topic)).fetchall()
        shared_counts = dict(shared_rows)
    except sqlite3.Error as exc:
        print(f"[related] graph unavailable: {exc}")
    threshold = max(min_score, RELATED_MIN_SCORE)
    candidates = []
    for item in result["candidates"]:
        if _normalize_text(item["topic"]) == normalized_topic:
            continue
        shared = shared_counts.get(item["topic"], 0)
        # Graph evidence improves ranking but never bypasses the semantic gate.
        accepted = item["score"] >= threshold
        print(f"[related] {current_topic!r} -> {item['topic']!r}: score={item['score']:.3f}, specific_shared={shared}, accepted={accepted}")
        if accepted:
            candidates.append({**item, "shared_entities": shared})
    candidates.sort(key=lambda item: item["score"] + min(0.06, 0.02 * item["shared_entities"]), reverse=True)
    candidates = candidates[:max(0, top_k)]

    return {
        "status": "related" if candidates else "none",
        "source_topic": current_topic,
        "candidates": candidates,
    }

def read_wiki_page(topic: str) -> str:
    print(f"DEBUG [wiki] reading topic: {topic}")
    result = search_wiki_pages(topic, top_k=3, min_score=0.0)

    exact = result.get("exact")
    if exact:
        return f"[{exact['topic']}]\nSummary: {exact['summary']}\n\n{exact['content']}"

    candidates = result.get("candidates", [])
    if not candidates:
        return f"No wiki record exists yet for topic: {topic}"

    lines = [f"No exact match found for topic: {topic}", "Closest notes:"]
    for item in candidates:
        lines.append(f"- {item['topic']} (similarity={item['score']:.3f}): {item['summary']}")
    return "\n".join(lines)


def resolve_wiki_target(query: str, proposed_topic: str) -> Dict[str, Any]:
    rows = _wiki_rows()
    if not rows:
        return {"status": "not_found", "candidates": []}

    topics = [row[0] for row in rows]
    norm_topics = {_normalize_text(topic): topic for topic in topics}
    norm_proposed = _normalize_text(proposed_topic)
    if norm_proposed and norm_proposed in norm_topics:
        return {"status": "matched", "topic": norm_topics[norm_proposed], "method": "exact"}

    mentioned = [topic for topic in topics if topic and topic in query]
    if len(mentioned) == 1:
        return {"status": "matched", "topic": mentioned[0], "method": "mentioned"}
    if len(mentioned) > 1:
        return {"status": "ambiguous", "candidates": mentioned}

    search = search_wiki_pages(f"{proposed_topic} {query}".strip(), top_k=3, min_score=0.0)
    candidates = search.get("candidates", [])
    if candidates:
        best = candidates[0]
        second = candidates[1]["score"] if len(candidates) > 1 else 0.0
        if best["score"] >= 0.65 and best["score"] - second >= 0.08:
            return {
                "status": "matched",
                "topic": best["topic"],
                "method": "semantic",
                "score": best["score"],
            }

    return {"status": "ambiguous", "candidates": [item["topic"] for item in candidates]}


def list_wiki_pages(limit: int = 20) -> List[Dict[str, Any]]:
    rows = _wiki_rows()
    rows.sort(key=lambda item: item[0])
    result: List[Dict[str, Any]] = []
    for topic, summary, content, _embedding in rows[:limit]:
        result.append({"topic": topic, "summary": summary, "preview": content[:200]})
    return result


def update_wiki_page(topic: str, summary: str, new_content: str, build_graph: bool = True) -> str:
    print(f"DEBUG [wiki] updating topic: {topic}")
    embedding_vector = _encode_text(new_content)

    conn = sqlite3.connect(_active_db_path())
    try:
        previous = conn.execute("SELECT summary, content FROM wiki_notebooks WHERE topic=?", (topic,)).fetchone()
        if previous and previous != (summary, new_content):
            conn.execute("DELETE FROM kg_mentions WHERE note_topic=?", (topic,))
            conn.execute("DELETE FROM kg_relations WHERE note_topic=?", (topic,))
        conn.execute(
            '''
            INSERT INTO wiki_notebooks (topic, summary, content, embedding)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(topic) DO UPDATE SET
                summary=excluded.summary,
                content=excluded.content,
                embedding=excluded.embedding,
                updated_at=CURRENT_TIMESTAMP
            ''',
            (topic, summary, new_content, json.dumps(embedding_vector)),
        )
        conn.commit()
    finally:
        conn.close()
    # Keep the flat wiki record as the source of truth, then enrich it with a
    # graph projection.  Graph extraction is best-effort so a temporary model
    # failure never prevents a note from being saved.
    # [v4] build_graph=False: the caller builds the graph later (in the background).
    if not build_graph:
        return f"Wiki page updated successfully: {topic}"
    try:
        rebuild_note_graph(topic, summary, new_content)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING [kg] note saved but graph extraction failed: {exc}")
    return f"Wiki page updated successfully: {topic}"


def _extract_json_object(text: str) -> Dict[str, Any]:
    """Parse a JSON object even when the model surrounds it with markdown."""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("模型沒有回傳有效 JSON")
        value = json.loads(raw[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("圖譜結果必須是 JSON object")
    return value


def extract_note_graph(topic: str, summary: str, content: str) -> Dict[str, Any]:
    """Extract entities and relations from one note using the configured LLM."""
    client = build_openai_client()
    model = choose_vision_model(client)
    prompt = f'''請將以下繁體中文筆記轉成知識圖譜 JSON。只能使用筆記明確提供的資訊，不要補充外部常識。
輸出格式：{{"entities":[{{"name":"實體名稱","type":"person|place|organization|event|object|concept|date|other","description":"簡短描述","aliases":["別名"]}}],"relations":[{{"subject":"實體名稱","predicate":"關係動詞","object":"實體名稱或文字","confidence":0.0}}]}}
規則：只抽取具體且對筆記主題重要的實體；不要將價格、旅遊、資訊等泛用詞或代名詞當作實體；同一實體只列一次；關係主詞與受詞優先使用 entities 中的 name；無法確認的內容不要猜；confidence 為 0 到 1。

筆記主題：{topic}
摘要：{summary}
內容：
{content[:12000]}'''
    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": "你是嚴謹的知識圖譜抽取器，只回傳 JSON。"},
            {"role": "user", "content": prompt},
        ],
        temperature=0,
    )
    text = response.choices[0].message.content if response.choices else ""
    data = _extract_json_object(text)
    data["entities"] = [e for e in data.get("entities", []) if isinstance(e, dict) and str(e.get("name", "")).strip()]
    data["relations"] = [r for r in data.get("relations", []) if isinstance(r, dict) and str(r.get("subject", "")).strip() and str(r.get("predicate", "")).strip()]
    return data


def _kg_key(value: str) -> str:
    return re.sub(r"[\s，。！？、:：;；()（）「」『』\[\]{}]", "", str(value or "")).casefold()


def rebuild_note_graph(topic: str, summary: str, content: str) -> Dict[str, Any]:
    """Replace one note's graph projection and merge entities by name/alias."""
    graph = extract_note_graph(topic, summary, content)
    conn = sqlite3.connect(_active_db_path())
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT summary, content FROM wiki_notebooks WHERE topic=?", (topic,)).fetchone()
        if current is None or tuple(current) != (summary, content):
            return {"status": "stale", "topic": topic}
        conn.execute("DELETE FROM kg_mentions WHERE note_topic = ?", (topic,))
        conn.execute("DELETE FROM kg_relations WHERE note_topic = ?", (topic,))
        names: Dict[str, int] = {}
        for item in graph["entities"]:
            name = str(item.get("name", "")).strip()
            key = _kg_key(name)
            if not key:
                continue
            aliases = [str(a).strip() for a in item.get("aliases", []) if str(a).strip()]
            row = conn.execute("SELECT entity_id, canonical_name, aliases_json FROM kg_entities WHERE canonical_name = ?", (name,)).fetchone()
            if row is None:
                rows = conn.execute("SELECT entity_id, canonical_name, aliases_json FROM kg_entities").fetchall()
                for candidate in rows:
                    old_aliases = json.loads(candidate["aliases_json"] or "[]")
                    if key == _kg_key(candidate["canonical_name"]) or key in {_kg_key(a) for a in old_aliases} or _kg_key(candidate["canonical_name"]) in {_kg_key(a) for a in aliases}:
                        row = candidate
                        break
            if row is None:
                cur = conn.execute("INSERT INTO kg_entities(canonical_name, entity_type, description, aliases_json) VALUES (?, ?, ?, ?)", (name, item.get("type", "concept"), item.get("description", ""), json.dumps(aliases, ensure_ascii=False)))
                entity_id = cur.lastrowid
            else:
                entity_id = row["entity_id"]
                merged = list(dict.fromkeys(json.loads(row["aliases_json"] or "[]") + aliases + ([name] if name != row["canonical_name"] else [])))
                conn.execute("UPDATE kg_entities SET aliases_json = ?, description = COALESCE(NULLIF(?, ''), description), updated_at = CURRENT_TIMESTAMP WHERE entity_id = ?", (json.dumps(merged, ensure_ascii=False), item.get("description", ""), entity_id))
            names[key] = entity_id
            conn.execute("INSERT OR REPLACE INTO kg_mentions(note_topic, entity_id, mention, attributes_json, confidence) VALUES (?, ?, ?, ?, ?)", (topic, entity_id, name, json.dumps({"type": item.get("type", "concept"), "description": item.get("description", "")}, ensure_ascii=False), 1.0))
            for alias in aliases:
                names[_kg_key(alias)] = entity_id

        for rel in graph["relations"]:
            subject = str(rel.get("subject", "")).strip()
            object_text = str(rel.get("object", "")).strip()
            sid = names.get(_kg_key(subject))
            oid = names.get(_kg_key(object_text)) if object_text else None
            if not sid:
                continue
            conn.execute("INSERT INTO kg_relations(note_topic, subject_id, predicate, object_id, object_text, confidence) VALUES (?, ?, ?, ?, ?, ?)", (topic, sid, str(rel.get("predicate", "")).strip(), oid, object_text, float(rel.get("confidence", 0.8) or 0.8)))
        conn.commit()
        return get_knowledge_graph(topic=topic)
    finally:
        conn.close()


def rebuild_all_note_graphs() -> Dict[str, Any]:
    """Build graph projections for every existing wiki note (migration/demo helper)."""
    rows = _wiki_rows()
    completed, failed = [], []
    for topic, summary, content, _embedding in rows:
        try:
            rebuild_note_graph(topic, summary, content)
            completed.append(topic)
        except Exception as exc:  # noqa: BLE001
            failed.append({"topic": topic, "error": str(exc)})
    graph = get_knowledge_graph()
    graph["rebuilt_notes"] = completed
    graph["failed_notes"] = failed
    return graph


def get_knowledge_graph(topic: Optional[str] = None, max_nodes: int = 500, max_edges: int = 1000) -> Dict[str, Any]:
    conn = sqlite3.connect(_active_db_path())
    conn.row_factory = sqlite3.Row
    try:
        params: List[Any] = []
        where = ""
        if topic:
            where = "WHERE m.note_topic = ?"
            params.append(topic)
        entities = conn.execute(f"SELECT DISTINCT e.entity_id, e.canonical_name AS name, e.entity_type AS type, e.description, e.aliases_json FROM kg_entities e JOIN kg_mentions m ON m.entity_id=e.entity_id {where} ORDER BY e.canonical_name LIMIT ?", (*params, max_nodes)).fetchall()
        ids = {row["entity_id"] for row in entities}
        rel_rows = conn.execute("SELECT r.*, s.canonical_name AS subject_name, o.canonical_name AS object_name FROM kg_relations r JOIN kg_entities s ON s.entity_id=r.subject_id LEFT JOIN kg_entities o ON o.entity_id=r.object_id ORDER BY r.relation_id DESC LIMIT ?", (max_edges,)).fetchall()
        relations = [{"id": r["relation_id"], "source": r["subject_id"], "target": r["object_id"], "source_name": r["subject_name"], "target_name": r["object_name"] or r["object_text"], "predicate": r["predicate"], "note_topic": r["note_topic"], "confidence": r["confidence"]} for r in rel_rows if r["subject_id"] in ids and (r["object_id"] is None or r["object_id"] in ids)]
        return {"topic": topic, "nodes": [{"id": r["entity_id"], "name": r["name"], "type": r["type"], "description": r["description"], "aliases": json.loads(r["aliases_json"] or "[]")} for r in entities], "relations": relations}
    finally:
        conn.close()


def search_knowledge_graph(query: str, limit: int = 20) -> Dict[str, Any]:
    result = search_wiki_pages(query, top_k=5, min_score=0.0)
    topics = [item["topic"] for item in result.get("candidates", [])]
    graph = get_knowledge_graph(max_nodes=500, max_edges=1000)
    if topics:
        graph["matched_notes"] = topics
    graph["query"] = query
    return graph


def get_wiki_page(topic: str) -> Optional[Dict[str, str]]:
    """[v4] One note by exact topic (no fuzzy search)."""
    conn = sqlite3.connect(_active_db_path())
    try:
        row = conn.execute("SELECT topic, summary, content FROM wiki_notebooks WHERE topic = ?", (topic,)).fetchone()
        return {"topic": row[0], "summary": row[1], "content": row[2]} if row else None
    finally:
        conn.close()


def match_notes_by_entities(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """[v4] Notes that mention an entity named in the query (name or alias).

    Pure SQL + string matching (no model call), so the app can afford it on every
    Agent turn.  Ranked by how many distinct entities of the query a note mentions.
    """
    query_key = _kg_key(query)
    if not query_key:
        return []
    conn = sqlite3.connect(_active_db_path())
    try:
        try:
            rows = conn.execute("SELECT entity_id, canonical_name, aliases_json FROM kg_entities").fetchall()
        except sqlite3.Error:
            return []
        matched: List[int] = []
        for entity_id, name, aliases_json in rows:
            keys = {_kg_key(name)} | {_kg_key(a) for a in json.loads(aliases_json or "[]")}
            # 一個字的實體（例如「我」）太容易誤中，至少兩個字
            if any(len(k) >= 2 and k in query_key for k in keys):
                matched.append(int(entity_id))
        if not matched:
            return []
        marks = ",".join("?" for _ in matched)
        hits = conn.execute(
            f"SELECT note_topic, COUNT(DISTINCT entity_id) AS n FROM kg_mentions WHERE entity_id IN ({marks}) "
            "GROUP BY note_topic ORDER BY n DESC LIMIT ?",
            (*matched, max(1, min(limit, 20))),
        ).fetchall()
        return [{"topic": str(topic), "matched": int(n)} for topic, n in hits]
    finally:
        conn.close()


def delete_all_wiki_pages() -> int:
    """[v4] Remove every note and graph row in the active database."""
    conn = sqlite3.connect(_active_db_path())
    try:
        count = conn.execute("SELECT COUNT(*) FROM wiki_notebooks").fetchone()[0]
        conn.executescript("DELETE FROM kg_relations; DELETE FROM kg_mentions; DELETE FROM kg_entities; DELETE FROM wiki_notebooks;")
        conn.commit()
        return int(count)
    finally:
        conn.close()


def delete_wiki_page(topic: str) -> str:
    conn = sqlite3.connect(_active_db_path())
    try:
        conn.execute("DELETE FROM kg_mentions WHERE note_topic = ?", (topic,))
        conn.execute("DELETE FROM kg_relations WHERE note_topic = ?", (topic,))
        cursor = conn.execute("DELETE FROM wiki_notebooks WHERE topic = ?", (topic,))
        conn.commit()
        if cursor.rowcount == 0:
            return f"Wiki page not found: {topic}"
        return f"Wiki page deleted successfully: {topic}"
    finally:
        conn.close()

