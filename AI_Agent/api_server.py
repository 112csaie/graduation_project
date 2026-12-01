from fastapi import FastAPI, UploadFile, File, Form, Header, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from typing import Optional, Any, Dict, List
from contextlib import nullcontext
import os
import tempfile
import traceback

import my_agent
import skills
import lan_discovery
import photo_features

app = FastAPI(title="AI Wiki Agent API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# [v3] Advertise on the local network so the iOS app finds this server without a hard-coded IP.
@app.on_event("startup")
def _start_lan_discovery():
    lan_discovery.start()

@app.on_event("shutdown")
def _stop_lan_discovery():
    lan_discovery.stop()

# [v3] Lets the app check quickly that a saved/discovered address is still this server.
@app.get("/health")
def health():
    return {"status": "ok", "service": "photoai-agent", "version": "v4"}

class TurnRequest(BaseModel):
    message: str
    image_path: Optional[str] = None
    # [v3] Earlier dialogue, sent separately so keyword rules only look at the current message.
    context: Optional[str] = None
    # [v3] Image analysis already done by /image/analyze (kept out of the message text).
    image_analysis: Optional[str] = None
    # [v3] Client-store mode: the app keeps the Wiki and sends related notes
    # ([{topic, summary, content, score}]). When present (even empty) the server
    # does not read or write its own Wiki database for this turn.
    local_notes: Optional[List[Dict[str, Any]]] = None
    # [v3] The note the user chose to continue ("延續筆記"); always a valid update target.
    target_topic: Optional[str] = None

def _device_scope(device_id: Optional[str]):
    # Backward compatibility for non-iOS clients; the iOS app always sends its persistent ID.
    value = (device_id or "").strip()
    if not value:
        return nullcontext()
    if len(value) > 200:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Invalid X-Agent-Device-ID")
    return skills.use_device_database(value)

class WikiSearchRequest(BaseModel):
    query: str
    top_k: int = 5

class WikiUpdateRequest(BaseModel):
    topic: str
    summary: str
    new_content: str

class KnowledgeGraphRequest(BaseModel):
    topic: Optional[str] = None
    max_nodes: int = 500
    max_edges: int = 1000

class KnowledgeGraphSearchRequest(BaseModel):
    query: str
    limit: int = 20

class TurnResponse(BaseModel):
    reply: str
    mode: Optional[str] = None
    topic: Optional[str] = None
    summary: Optional[str] = None
    local_search: Optional[Any] = None
    web_search: Optional[str] = None
    image_analysis: Optional[str] = None
    wiki_action: Optional[str] = None
    # [v3] Client-store mode only: the decision the app should apply to its own database.
    wiki_decision: Optional[str] = None   # store / update / skip
    new_content: Optional[str] = None
    reason: Optional[str] = None

@app.post("/turn", response_model=TurnResponse)
def turn(req: TurnRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    try:
        client = my_agent.build_client()
        model = my_agent.choose_model(client)
        history = []

        turn_kwargs = dict(
            client=client,
            model=model,
            history=history,
            user_message=req.message,
            image_path=req.image_path,
            image_analysis_override=req.image_analysis,
            context=req.context,
            local_notes=req.local_notes,
            target_topic=req.target_topic,
        )
        if req.local_notes is not None:
            # Client-store mode never touches a server-side database.
            return my_agent.run_turn_api(**turn_kwargs)
        with _device_scope(device_id):
            return my_agent.run_turn_api(**turn_kwargs)
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=503, detail="Agent 暫時無法完成回答，請稍後重試。") from exc


# [v4.2] 一邊產生一邊回傳：每行一個 JSON（application/x-ndjson）
#   {"type":"stage","stage":"planning|writing"}、{"type":"delta","text":"..."}、{"type":"done","result":{...和 /turn 相同}}
#   出錯時 {"type":"error","message":"..."}。要存筆記的回合不串流文字，只在最後回傳結果（和 /turn 一樣）。
@app.post("/turn/stream")
def turn_stream(req: TurnRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    import json as _json
    from fastapi.responses import StreamingResponse

    def events():
        def line(event):
            return _json.dumps(event, ensure_ascii=False) + "\n"
        try:
            client = my_agent.build_client()
            model = my_agent.choose_model(client)
            turn_kwargs = dict(
                client=client,
                model=model,
                history=[],
                user_message=req.message,
                image_path=req.image_path,
                image_analysis_override=req.image_analysis,
                context=req.context,
                local_notes=req.local_notes,
                target_topic=req.target_topic,
                stream_reply=True,
            )

            if req.local_notes is not None:
                for event in my_agent.run_turn_api_events(**turn_kwargs):
                    yield line(event)
            else:
                # Legacy server-side Wiki: run inside the device scope without streaming text
                with _device_scope(device_id):
                    events_list = list(my_agent.run_turn_api_events(**{**turn_kwargs, "stream_reply": False}))
                for event in events_list:
                    yield line(event)
        except Exception as exc:  # noqa: BLE001
            print(f"[API /turn/stream ERROR] {type(exc).__name__}: {exc}")
            traceback.print_exc()
            yield line({"type": "error", "message": "Agent 暫時無法完成回答，請稍後重試。"})

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

# [v3] 回憶草稿：App 把相簿（旅行、演唱會）在手機上整理成文字送來，回傳要存的筆記；不讀寫伺服器資料庫
class MemoryDraftRequest(BaseModel):
    kind: str = "trip"                       # trip / concert / event / album / monthly
    title_hint: Optional[str] = None
    date_range: Optional[str] = None
    places: List[str] = []
    photo_context: str
    local_notes: List[Dict[str, Any]] = []
    user_note: Optional[str] = None

class MemoryDraftResponse(BaseModel):
    reply: str
    wiki_decision: str                       # store / update / skip
    topic: Optional[str] = None
    summary: Optional[str] = None
    new_content: Optional[str] = None
    reason: Optional[str] = None

@app.post("/draft/memory", response_model=MemoryDraftResponse)
def draft_memory(req: MemoryDraftRequest):
    client = my_agent.build_client()
    model = my_agent.choose_model(client)
    return photo_features.run_memory_draft(
        client, model, req.kind, req.title_hint, req.date_range, req.places,
        req.photo_context, req.local_notes, req.user_note,
    )

# [v3] 想去清單：從截圖辨識出的文字找出店家／景點名稱
class PlacesRequest(BaseModel):
    text: str = ""
    image_analysis: Optional[str] = None

class PlaceItem(BaseModel):
    name: str
    address: str = ""
    area: str = ""
    category: str = "其他"
    note: str = ""

class PlacesResponse(BaseModel):
    places: List[PlaceItem]

@app.post("/extract/places", response_model=PlacesResponse)
def extract_places(req: PlacesRequest):
    client = my_agent.build_client()
    model = my_agent.choose_model(client)
    return photo_features.run_extract_places(client, model, req.text, req.image_analysis)

# [v3] 購物清單：從商品截圖辨識出的文字找出想買的商品
class ProductItem(BaseModel):
    name: str
    brand: str = ""
    price: str = ""
    store: str = ""
    country_code: str = ""
    note: str = ""

class ProductsResponse(BaseModel):
    items: List[ProductItem]

@app.post("/extract/products", response_model=ProductsResponse)
def extract_products(req: PlacesRequest):
    client = my_agent.build_client()
    model = my_agent.choose_model(client)
    return photo_features.run_extract_products(client, model, req.text, req.image_analysis)

@app.post("/wiki/search")
def wiki_search(req: WikiSearchRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _device_scope(device_id):
        return skills.search_wiki_pages(query=req.query, top_k=req.top_k)

@app.post("/wiki/update")
def wiki_update(req: WikiUpdateRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _device_scope(device_id):
        return {"result": skills.update_wiki_page(req.topic, req.summary, req.new_content)}

@app.post("/image/analyze")
async def image_analyze(
    file: UploadFile = File(...),
    message: str = Form("請描述這張圖片"),
    device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID"),
):
    suffix = os.path.splitext(file.filename)[1] or ".jpg"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name

    try:
        def analyze():
            with _device_scope(device_id):
                return skills.analyze_photo_content(tmp_path, user_request=message)

        # The vision SDK is synchronous. Keep health checks and other requests responsive.
        text = await run_in_threadpool(analyze)
        return {"analysis": text}
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

@app.get("/wiki/list")
def wiki_list(limit: int = 20, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _device_scope(device_id):
        return skills.list_wiki_pages(limit=limit)

@app.get("/wiki/{topic}/related")
def wiki_related(
    topic: str,
    top_k: int = 3,
    device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID"),
):
    """Return the top related notes for a note detail page.

    The graph is used internally for ranking; the mobile UI receives note
    cards and does not need to render entity or relation edges.
    """
    with _device_scope(device_id):
        return skills.get_related_wiki_pages(topic, top_k=max(1, min(top_k, 3)))

# [v4] 手機筆記的副本：筆記以手機為準，App 同步一份過來，只用來建知識圖譜、找相關筆記。
# 每支手機一份（X-Agent-Device-ID），和 /wiki/* 的伺服器筆記（shared／isolated）分開。
class MirrorNote(BaseModel):
    topic: str
    summary: str = ""
    content: str

def _mirror_scope(device_id: Optional[str]):
    value = (device_id or "").strip()
    if not value or len(value) > 200:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Missing or invalid X-Agent-Device-ID")
    return skills.use_mirror_database(value)

def _rebuild_mirror_graph(device_id: str, topic: str, summary: str, content: str) -> None:
    """Runs after the response: extracting entities calls the model and can take a while."""
    try:
        with skills.use_mirror_database(device_id):
            # The note may have been edited or deleted again in the meantime.
            current = skills.get_wiki_page(topic)
            if not current or current.get("content") != content:
                return
            skills.rebuild_note_graph(topic, summary, content)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING [kg] mirror graph failed for {topic}: {exc}")

@app.post("/wiki/mirror/upsert")
def wiki_mirror_upsert(req: MirrorNote, background_tasks: BackgroundTasks,
                       device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """Save or replace one phone note now; build its knowledge graph in the background."""
    summary = req.summary or req.topic
    with _mirror_scope(device_id):
        result = skills.update_wiki_page(req.topic, summary, req.content, build_graph=False)
    background_tasks.add_task(_rebuild_mirror_graph, device_id.strip(), req.topic, summary, req.content)
    return {"result": result, "graph": "building"}

class MirrorMatchRequest(BaseModel):
    query: str
    limit: int = 5

@app.post("/wiki/mirror/match")
@app.post("/sync/v2/read/match")
def wiki_mirror_match(req: MirrorMatchRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """Notes that mention a person, place or thing named in the question (for the Agent's context)."""
    with _mirror_scope(device_id):
        return {"topics": skills.match_notes_by_entities(req.query, limit=req.limit)}

@app.delete("/wiki/mirror")
def wiki_mirror_delete_all(device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """The user stopped syncing: remove every copy of this phone's notes."""
    with _mirror_scope(device_id):
        return {"deleted": skills.delete_all_wiki_pages()}

@app.get("/wiki/mirror/{topic}/related")
def wiki_mirror_related(
    topic: str,
    top_k: int = 3,
    device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID"),
):
    with _mirror_scope(device_id):
        return skills.get_related_wiki_pages(topic, top_k=max(1, min(top_k, 3)))

@app.delete("/wiki/mirror/{topic}")
def wiki_mirror_delete(topic: str, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _mirror_scope(device_id):
        return {"result": skills.delete_wiki_page(topic)}

@app.delete("/wiki/{topic}")
def wiki_delete(topic: str, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _device_scope(device_id):
        return {"result": skills.delete_wiki_page(topic)}

@app.post("/knowledge-graph")
def knowledge_graph(req: KnowledgeGraphRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """Return the merged graph built from all saved notes, or one note."""
    with _device_scope(device_id):
        return skills.get_knowledge_graph(topic=req.topic, max_nodes=req.max_nodes, max_edges=req.max_edges)

@app.post("/knowledge-graph/search")
def knowledge_graph_search(req: KnowledgeGraphSearchRequest, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    with _device_scope(device_id):
        return skills.search_knowledge_graph(req.query, limit=req.limit)

@app.post("/knowledge-graph/rebuild/{topic}")
def knowledge_graph_rebuild(topic: str, device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """Re-extract a note after the prompt or model has been updated."""
    with _device_scope(device_id):
        result = skills.search_wiki_pages(topic, top_k=1, min_score=0.0)
        exact = result.get("exact")
        if not exact:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail=f"找不到筆記：{topic}")
        return skills.rebuild_note_graph(exact["topic"], exact["summary"], exact["content"])

@app.post("/knowledge-graph/rebuild-all")
def knowledge_graph_rebuild_all(device_id: Optional[str] = Header(None, alias="X-Agent-Device-ID")):
    """Migrate all existing notes into the graph; useful before the exhibition."""
    with _device_scope(device_id):
        return skills.rebuild_all_note_graphs()
