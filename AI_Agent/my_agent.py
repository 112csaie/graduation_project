import json
import os
import re
import shlex
import time
import threading
import httpx
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from openai import OpenAI, APIConnectionError, APIStatusError, BadRequestError

try:
    import skills
except Exception as exc:  # noqa: BLE001
    skills = None
    _skills_import_error = exc
else:
    _skills_import_error = None


load_dotenv(override=True)

DEFAULT_BASE_URL = "https://air.cgu.edu.tw/cgullmapi/v1"
DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_IMAGE_PATH = os.getenv("DEFAULT_IMAGE_PATH", "").strip()
MAX_JSON_RETRIES = 3
MAX_CONTEXT_CHARS = 12000

ALLOWED_PLAN_MODES = {"chat", "research", "store", "research_store", "clarify"}
ALLOWED_RETRIEVAL_MODES = {"none", "exact", "related", "both"}

WEB_SEARCH_PATTERNS = (
    r"(?:上網|網路|外網|google|tavily|web search|search online)",
)

WIKI_UPDATE_PATTERNS = (
    r"(?:更新wiki|寫入wiki|存入wiki|加入wiki|更新資料庫|寫進資料庫|記住|保存|儲存|存下來|生成筆記|建立筆記)",
    # [v3] App 的「生成筆記」「延續筆記」按鈕送出的句子（原本對不到，按了也不會存）
    r"(?:整理成筆記|做成筆記|寫成筆記|延續筆記|補充到.{0,30}筆記)",
    # [v4.1] 「幫我記下」「把這張存成筆記」（App 的建議問題）原本也對不到，只會反問要不要存
    r"(?:記下|記一下|記起來|存成筆記|存進筆記|存到筆記|存進wiki|存到wiki|存起來)",
    # [v4.1] 「幫我紀錄這張」「記錄下來」「做筆記」「寫下來」（「之前記錄過」是查詢，不會對到）
    r"(?:(?:幫我|請|替我|麻煩|可以)(?:把.{0,12})?(?:紀錄|記錄)|(?:紀錄|記錄)(?:下來|一下|起來|成|這))",
    r"(?:做筆記|做個筆記|寫下來|抄下來|筆記下來|存檔|收藏起來)",
)

WIKI_LOOKUP_PATTERNS = (
    r"(?:查wiki|搜尋wiki|找wiki|相關筆記|關聯檢索|wiki)",
)

PLACEHOLDERS = ("TODO", "TBD", "PLACEHOLDER", "None", "null")
MAX_WIKI_SUMMARY_CHARS = 80  # ADDED: keep card summaries concise.
MAX_WIKI_CONTENT_CHARS = 5000  # ADDED: prevent merged notes from growing forever.

@lru_cache(maxsize=1)
def build_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL", DEFAULT_BASE_URL).strip()
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is missing. Put it in .env first.")
    timeout = float(os.getenv("AGENT_API_TIMEOUT", "60"))
    return OpenAI(base_url=base_url, api_key=api_key,
                  timeout=httpx.Timeout(timeout, connect=10.0), max_retries=0)


def available_model_ids(client: OpenAI) -> List[str]:
    try:
        models = client.models.list()
        return [getattr(item, "id", str(item)) for item in models.data]
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not list models ({exc}).")
        return []


_MODEL_CACHE = {}
_MODEL_LOCK = threading.Lock()


def choose_model(client: OpenAI) -> str:
    requested = os.getenv("MODEL", DEFAULT_MODEL).strip()
    key = (str(client.base_url), requested)
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(key)
        if cached and time.monotonic() < cached:
            return requested
        models = available_model_ids(client)
        if models and requested not in models:
            print(f"[MODEL WARNING] {requested} not listed; available: {models}")
        # Keep the configured model instead of silently switching.
        _MODEL_CACHE[key] = time.monotonic() + (300 if models else 30)
        print(f"[MODEL] Selected: {requested}")
        return requested


def maybe_import_skills():
    if skills is None:
        raise RuntimeError(f"Unable to import skills.py: {_skills_import_error}")
    return skills


def call_skill(tool_name: str, **kwargs: Any) -> Any:
    module = maybe_import_skills()
    if not hasattr(module, tool_name):
        raise AttributeError(f"skills.py does not define '{tool_name}'.")
    return getattr(module, tool_name)(**kwargs)


def _matches_any(patterns: Tuple[str, ...], text: str) -> bool:
    return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in patterns)


def user_requested_web_search(user_message: str) -> bool:
    return _matches_any(WEB_SEARCH_PATTERNS, user_message)


def user_requested_wiki_update(user_message: str) -> bool:
    return _matches_any(WIKI_UPDATE_PATTERNS, user_message)


def user_requested_wiki_lookup(user_message: str) -> bool:
    return _matches_any(WIKI_LOOKUP_PATTERNS, user_message)


def apply_minimal_wiki_policy(plan: Dict[str, Any], user_message: str) -> Dict[str, Any]:
    """Apply deterministic Wiki rules after the model planner.

    # ADDED: The model may suggest an action, but these safety rules decide
    # whether local retrieval or database writes are allowed.
    """
    explicit_save = user_requested_wiki_update(user_message)
    explicit_lookup = user_requested_wiki_lookup(user_message) or _matches_any(
        (r"(?:之前|上次|過去|歷史|曾經|記錄過|找過)",),
        user_message,
    )
    # ADDED: Negative wording overrides keyword matches.
    if _matches_any((r"(?:不要|不用|不必|別|先不要).{0,12}(?:存|儲存|記住|記下|記一下|紀錄|記錄|寫入|加入|生成筆記)",), user_message):
        explicit_save = False
    if _matches_any((r"(?:不要|不用|不必|別|先不要).{0,12}(?:查|搜尋|找).{0,12}(?:wiki|筆記|記錄)",), user_message):
        explicit_lookup = False

    explicit_web = user_requested_web_search(user_message) and not _matches_any(
        (r"(?:不要|不用|不必|別).{0,12}(?:上網|網路|外網|google|web search)",), user_message)
    if explicit_save or explicit_lookup or explicit_web:
        plan["mode"] = ("research_store" if explicit_web else "store") if explicit_save else ("research" if explicit_web else "chat")
        plan["retrieval_mode"] = "both" if explicit_save or explicit_lookup else "none"
        plan["search_query"] = (plan.get("search_query") or plan.get("topic") or user_message) if explicit_web else ""
        return plan
    if plan.get("mode") in {"store", "research_store"}:
        plan["mode"] = "clarify"
        plan["clarify_question"] = "你要我把這段內容儲存成 Wiki 筆記嗎？"
    elif plan.get("mode") != "clarify":
        plan["mode"] = "chat"
    plan["retrieval_mode"] = "none"
    plan["search_query"] = ""
    return plan


def build_planner_system_prompt() -> str:
    return (
        "You are the planner for a personal AI wiki agent.\n"
        "Decide the next action and reply with exactly one JSON object.\n\n"
        "Required JSON schema:\n"
        '{"mode":"chat|research|store|research_store|clarify","topic":"...","search_query":"...","clarify_question":"...","retrieval_mode":"none|exact|related|both"}\n\n'
        "Rules:\n"
        "- Use 'chat' for normal conversation.\n"
        "- Use 'research' only when the user explicitly asks to search the web or online sources.\n"
        "- Use 'store' when the user wants to save or update the wiki without web search.\n"
        "- Use 'research_store' when the user wants both web research and wiki storage.\n"
        "- Use 'clarify' only if the request is missing a necessary detail.\n"
        "- Use retrieval_mode to control local wiki lookup.\n"
        "- Use 'exact' for direct lookup, 'related' for similar notes, 'both' for both kinds, and 'none' when no local lookup is needed.\n"
        "- If the user is asking about wiki notes, photo notes, or related entries, prefer a local lookup.\n"
        "- topic should be a short normalized Chinese noun phrase.\n"
        "- search_query should be a concrete web search string, or an empty string if not needed.\n"
        "- clarify_question should be a short Chinese question, or an empty string if not needed.\n"
        "- Do not output markdown fences, explanations, or code blocks.\n"
        "- Do not include any text outside the JSON object.\n"
    )


def build_writer_system_prompt(save_to_wiki: bool, explicit_request: bool = False) -> str:
    if save_to_wiki:
        # [v3] When the user pressed 生成筆記 / said 記住, a "not valuable enough" skip is wrong:
        # the user already decided the note is worth keeping.
        explicit_rule = (
            "- The user explicitly asked to save this as a note. Do NOT skip because it seems minor, short or uncertain: "
            "record what is known (item or place names, brand, visible details from the image analysis, the user's question and the current answer), "
            "and mark uncertain parts as 未確認. Skip only when there is literally no content; if a retrieved note covers the same subject, use update.\n"
            if explicit_request else ""
        )
        return (
            "You are the writer for a personal AI wiki agent.\n"
            "Use the provided context to generate a concise Traditional Chinese reply, decide whether the draft should be saved, and prepare its Wiki content.\n"
            "Reply with exactly one JSON object and nothing else.\n\n"
            "Required JSON schema:\n"
            '{"reply":"...","summary":"...","new_content":"...","wiki_decision":"store|update|skip","matched_topic":"...","reason":"..."}\n\n'
            "Rules:\n"
            "- reply should only confirm the current action or answer the user's question.\n"
            "- summary should be short, preferably within 50 Chinese characters.\n"
            "- new_content should be valid Markdown for the wiki database.\n"
            "- Preserve concrete names, titles, dates, locations, prices, and other visible facts.\n"
            "- Set wiki_decision to skip when the draft is empty, placeholder-only, too vague to be useful, or a duplicate that adds no facts.\n"
            "- Set wiki_decision to update only when a retrieved note is about the same entity, place, item, event, or clearly identical topic.\n"
            "- For update, matched_topic must exactly match one retrieved candidate topic; merge its old facts with new facts, remove repetition, and preserve conflicting dated observations instead of silently replacing them.\n"
            "- A merely related category or shared keyword is not enough to merge. Use store for a distinct useful topic and leave matched_topic empty.\n"
            "- Treat two notes as the same only when they describe the same identifiable entity, event, place, item, or one clearly named subject.\n"
            "- Update an old note when the new material adds facts about that same subject; create a new note when the subject is different, even if a keyword is shared.\n"
            "- Keep summary to one sentence and under 80 Chinese characters. Keep merged content under 5000 characters, use short headings/bullets, and remove repeated lines.\n"
            "- Use only the supplied user request, image analysis, and local wiki context. Do not invent facts or use web search results unless they are explicitly present.\n"
            "- If saving was requested but the information has no durable or reusable value, use skip and explain briefly in reason.\n"
            + explicit_rule +
            "- Do not use placeholders such as TODO, TBD, PLACEHOLDER, None, or null.\n"
            "- Do not output markdown fences, explanations, or code blocks.\n"
            "- Do not include any text outside the JSON object.\n"
        )

    return (
        "You are the writer for a personal AI wiki agent.\n"
        "Use the provided context to generate a concise Traditional Chinese reply.\n"
        "Reply with exactly one JSON object and nothing else.\n\n"
        "Required JSON schema:\n"
        '{"reply":"..."}\n\n'
        "Rules:\n"
        "- reply should be short, clear, and helpful.\n"
        "- Mention local note titles only when directly relevant; if none are relevant, say no matching note was found when asked. Never treat related notes as the same subject.\n"
        "- Do not output markdown fences, explanations, or code blocks.\n"
        "- Do not include any text outside the JSON object.\n"
    )


def build_model_messages(system_prompt: str, user_prompt: str) -> List[Dict[str, str]]:
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def ask_model_content(client: OpenAI, model: str, messages: List[Dict[str, Any]]) -> str:
    start = time.monotonic()
    params = dict(model=model, messages=messages,
                  temperature=float(os.getenv("AGENT_JSON_TEMPERATURE", "1")))
    if os.getenv("AGENT_JSON_MODE", "0").lower() in {"1", "true", "yes"}:
        params["response_format"] = {"type": "json_object"}
    try:
        response = client.chat.completions.create(**params)
    except BadRequestError as exc:
        if "response_format" not in params or not any(x in str(exc).lower() for x in ("response_format", "json_object")):
            raise
        params.pop("response_format")
        print("[LLM] JSON mode rejected; retrying without it")
        response = client.chat.completions.create(**params)
    print(f"[LLM] Model: {model} | Elapsed: {time.monotonic()-start:.2f}s")
    if not response.choices:
        print("[LLM] Empty choices")
        return ""
    choice = response.choices[0]
    print(f"[LLM] Finish reason: {choice.finish_reason}")
    if response.usage:
        print(f"[LLM] Tokens: {response.usage.total_tokens}")
    if choice.finish_reason not in {"stop", None}:
        return ""
    return choice.message.content or ""


def stream_model_content(client: OpenAI, model: str, messages: List[Dict[str, Any]]):
    finish_reason = None
    with client.with_options(max_retries=1).chat.completions.create(
        model=model, messages=messages, temperature=1, stream=True
    ) as stream:
        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason is not None:
                finish_reason = choice.finish_reason
            text = getattr(choice.delta, "content", None)
            if text:
                yield text
    print(f"[writer stream] Finish reason: {finish_reason}")
    if finish_reason != "stop":
        raise RuntimeError(f"Stream did not finish normally: {finish_reason}")


class _ThinkFilter:
    """[v4.2] Drop <think>...</think> blocks from streamed text (some models emit their reasoning first)."""

    def __init__(self) -> None:
        self.buffer = ""
        self.thinking = False

    def feed(self, text: str) -> str:
        self.buffer += text
        out = ""
        while self.buffer:
            if self.thinking:
                end = self.buffer.find("</think>")
                if end < 0:
                    self.buffer = self.buffer[-8:]   # keep a possible partial closing tag
                    return out
                self.buffer = self.buffer[end + len("</think>"):]
                self.thinking = False
            else:
                start = self.buffer.find("<think>")
                if start < 0:
                    # hold back a possible partial "<think" at the end
                    cut = self.buffer.rfind("<")
                    if cut >= 0 and "<think>".startswith(self.buffer[cut:]):
                        out += self.buffer[:cut]
                        self.buffer = self.buffer[cut:]
                        return out
                    out += self.buffer
                    self.buffer = ""
                    return out
                out += self.buffer[:start]
                self.buffer = self.buffer[start + len("<think>"):]
                self.thinking = True
        return out

    def flush(self) -> str:
        rest = "" if self.thinking else self.buffer
        self.buffer = ""
        return rest


def build_reply_stream_system_prompt() -> str:
    """[v4.2] Same rules as the non-saving writer, but plain text so the reply can be streamed."""
    return (
        "You are the writer for a personal AI wiki agent.\n"
        "Use the provided context to write a concise Traditional Chinese reply to the user.\n"
        "Output only the reply text itself: no JSON, no markdown code fences, no explanations about the format.\n\n"
        "Rules:\n"
        "- The reply should be short, clear, and helpful.\n"
        "- Mention local note titles only when directly relevant; if none are relevant, say no matching note was found when asked. Never treat related notes as the same subject.\n"
        "- Use only the supplied dialogue, user request, image analysis, and search results. Do not invent facts.\n"
    )


def extract_json_object(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end < start:
            raise json.JSONDecodeError("No valid JSON object found", raw, 0)
        payload = json.loads(raw[start:end+1])
    if not isinstance(payload, dict):
        raise json.JSONDecodeError("Expected JSON object", raw, 0)
    return payload


def ask_json(client: OpenAI, model: str, messages: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
    retry_messages = list(messages)
    last_error = None
    required = {"planner": {"mode", "topic", "retrieval_mode"},
                "writer": {"reply"}, "writer quality retry": {"reply", "wiki_decision", "new_content"},
                "memory": {"reply", "wiki_decision"}, "places": {"places"}, "products": {"items"}}
    for attempt in range(1, MAX_JSON_RETRIES + 1):
        try:
            print(f"[{label}] Attempt {attempt}/{MAX_JSON_RETRIES} | Model: {model}")
            raw = ask_model_content(client, model, retry_messages)

            print(f"[{label}] Raw length: {len(raw)}" )
            print(f"[{label}] Raw response: {raw[:500]!r}")
            
            result = extract_json_object(raw)
            fields = required.get(label, set())
            if label == "writer" and any('"wiki_decision"' in str(m.get("content", "")) for m in messages if m.get("role") == "system"):
                fields = fields | {"wiki_decision", "new_content"}
            if not fields.issubset(result):
                raise json.JSONDecodeError(f"Missing fields: {sorted(fields-result.keys())}", raw, 0)
            print(f"[{label}] JSON response OK")
            return result
        except json.JSONDecodeError as exc:
            last_error = exc
            print(f"[{label} parse error {attempt}/{MAX_JSON_RETRIES}] {exc}")
            retry_messages = list(messages) + [{"role": "user", "content": "Return exactly one complete JSON object with all required fields and no extra text."}]
        except APIConnectionError as exc:
            last_error = exc
            print(f"[{label} connection error {attempt}/{MAX_JSON_RETRIES}] {type(exc).__name__}: {exc}")
        except APIStatusError as exc:
            last_error = exc
            print(f"[{label} API error {attempt}/{MAX_JSON_RETRIES}] HTTP {exc.status_code}: {exc}")
            if exc.status_code not in {408, 409, 429} and exc.status_code < 500:
                raise
        if attempt < MAX_JSON_RETRIES:
            time.sleep(2 ** (attempt - 1))
    raise RuntimeError(f"{label} failed after {MAX_JSON_RETRIES} attempts: {type(last_error).__name__}: {last_error}") from last_error


def truncate_text(text: str, limit: int = MAX_CONTEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 40] + "\n...[truncated]..."


def format_recent_dialogue(history: List[Dict[str, str]], max_items: int = 6) -> str:
    if not history:
        return "(no prior dialogue)"

    lines: List[str] = []
    for item in history[-max_items:]:
        role = "User" if item["role"] == "user" else "Assistant"
        lines.append(f"{role}: {item['content']}")
    return "\n".join(lines)


def parse_user_input(raw: str) -> Tuple[Optional[str], Optional[str]]:
    text = raw.strip()
    if not text:
        return None, None

    if text.startswith("/image "):
        parts = shlex.split(text)
        if len(parts) < 3:
            print("Usage: /image <image_path> <message>")
            return None, None
        return " ".join(parts[2:]), parts[1]

    if text.startswith("/photo "):
        if not DEFAULT_IMAGE_PATH:
            print("Usage: set DEFAULT_IMAGE_PATH first, then use /photo <message>")
            return None, None
        message = text[len("/photo ") :].strip()
        if not message:
            print("Usage: /photo <message>")
            return None, None
        return message, DEFAULT_IMAGE_PATH

    return text, None


def print_banner(client: OpenAI, model: str) -> None:
    print("=== LLM-Wiki Agent (VLM + skills + SQLite) ===")
    print(f"Base URL: {os.getenv('OPENAI_BASE_URL', DEFAULT_BASE_URL).strip()}")
    print(f"Model: {model}")

    models = available_model_ids(client)
    if models:
        print("Available models: " + ", ".join(models))
    else:
        print("Available models: unavailable")

    if DEFAULT_IMAGE_PATH:
        print(f"Default photo: {DEFAULT_IMAGE_PATH}")
        print("Commands: /exit, /reset, /image <path> <message>, /photo <message>")
    else:
        print("Commands: /exit, /reset, /image <path> <message>")


def validate_plan(plan: Dict[str, Any]) -> Dict[str, Any]:
    mode = str(plan.get("mode", "chat")).strip()
    if mode not in ALLOWED_PLAN_MODES:
        mode = "chat"

    retrieval_mode = str(plan.get("retrieval_mode", "none")).strip()
    if retrieval_mode not in ALLOWED_RETRIEVAL_MODES:
        retrieval_mode = "none"

    return {
        "mode": mode,
        "topic": str(plan.get("topic", "")).strip(),
        "search_query": str(plan.get("search_query", "")).strip(),
        "clarify_question": str(plan.get("clarify_question", "")).strip(),
        "retrieval_mode": retrieval_mode,
    }


def build_planner_user_prompt(user_message: str, image_analysis: str, dialogue: str) -> str:
    sections = [
        "Recent dialogue:",
        truncate_text(dialogue, 4000),
        "",
        "Current user message:",
        user_message,
    ]
    if image_analysis:
        sections += [
            "",
            "Image analysis from VLM:",
            truncate_text(image_analysis, 4000),
        ]
    sections += [
        "",
        "Return the JSON plan only.",
    ]
    return "\n".join(sections)


def build_writer_user_prompt(
    user_message: str,
    image_analysis: str,
    local_search: str,
    web_search: str,
    existing_wiki: str,
    dialogue: str,
    save_to_wiki: bool,
) -> str:
    sections = [
        "Recent dialogue:",
        truncate_text(dialogue, 4000),
        "",
        "User request:",
        user_message,
    ]
    if image_analysis:
        sections += ["", "Image analysis from VLM:", truncate_text(image_analysis, 4000)]
    if local_search:
        sections += ["", "Local wiki search result:", truncate_text(local_search, 10000)]
    if web_search:
        sections += ["", "Web search result:", truncate_text(web_search, 4000)]
    if existing_wiki:
        sections += ["", "Existing wiki content:", truncate_text(existing_wiki, 5000)]
    sections.append("")
    sections.append("Write the final response.")
    if save_to_wiki:
        sections.append("Also produce summary and new_content for the wiki draft.")
    return "\n".join(sections)


_TOPIC_GENERIC_PREFIX = re.compile(r"^(電影|影集|動畫|關於|記錄|紀錄|筆記)[\s：:、\-｜|]*")
_TOPIC_BREAKS = " ：:、，,-｜|（(《「【/"
_TOPIC_BRACKETS = {"《": "》", "「": "」", "（": "）", "(": ")", "【": "】", "『": "』"}
_TOPIC_TRAIL = " ：:、，,-｜|/"

def shorten_wiki_topic(topic, limit=10):
    """Shorten a topic to `limit` characters at a natural break; never leave half a 《》."""
    text = re.sub(r"\s+", " ", str(topic or "")).strip()
    if len(text) <= limit or limit <= 0:
        return text[:max(limit, 0)] if limit <= 0 else text
    stripped = _TOPIC_GENERIC_PREFIX.sub("", text)
    if stripped:
        if len(stripped) <= limit:
            return stripped
        text = stripped
    m = re.search(r"《([^》]+)》", text)
    if m:
        if len(m.group(0)) <= limit:
            return m.group(0)
        if len(m.group(1)) <= limit:
            return m.group(1)
    cut = text[:limit]
    pos = max(cut.rfind(c) for c in _TOPIC_BREAKS)
    if pos >= limit // 2:
        cut = cut[:pos]
    elif cut[-1:].isascii() and cut[-1:].isalnum() and text[len(cut):len(cut) + 1].isascii() and text[len(cut):len(cut) + 1].isalnum():
        # Don't split an English word ("PLAVE與RIIZE" should not become "PLAVE與RIIZ")
        start = len(cut)
        while start > 0 and cut[start - 1].isascii() and cut[start - 1].isalnum():
            start -= 1
        if start >= limit // 2:
            cut = re.sub(r"(與|和|跟|及|×|&|\+)$", "", cut[:start].rstrip()).rstrip()
    for opening, closing in _TOPIC_BRACKETS.items():
        while cut.count(opening) > cut.count(closing):
            i = cut.rfind(opening)
            cut = cut[:i] + cut[i + 1:]
    cut = cut.rstrip(_TOPIC_TRAIL)
    cut = re.sub(r"\s+(x|X|×|&|\+)$", "", cut).rstrip(_TOPIC_TRAIL)   # "PLAVE x" -> "PLAVE"
    return cut or text[:limit]


def build_default_topic(user_message: str, image_analysis: str) -> str:
    source = user_message.strip() or (image_analysis.splitlines()[0].strip() if image_analysis else "")
    source = re.sub(r"\s+", " ", source).strip()
    source = re.sub(r"[^\w\u4e00-\u9fff\- ]+", " ", source).strip()
    return shorten_wiki_topic(source) if source else "untitled"


def limit_wiki_topic(topic: str, preserve_existing: bool = False) -> str:
    """Keep Wiki page names within 10 characters and avoid overwriting another note."""
    normalized = re.sub(r"\s+", " ", str(topic or "")).strip()
    candidate = shorten_wiki_topic(normalized) or "untitled"
    existing_pages = call_skill("list_wiki_pages", limit=100000)
    existing_topics = {str(item.get("topic", "")) for item in existing_pages}

    if preserve_existing and candidate == normalized and candidate in existing_topics:
        return candidate

    base = candidate
    suffix_number = 2
    while candidate in existing_topics:
        suffix = f"({suffix_number})"
        candidate = f"{shorten_wiki_topic(base, 10 - len(suffix))}{suffix}"
        suffix_number += 1
    return candidate


def validate_wiki_draft(
    draft: Dict[str, Any],
    proposed_topic: str,
    existing_matches: List[Dict[str, Any]],
) -> Dict[str, str]:
    """[v3] Validate the writer's decision without touching any database.

    Returns status store/update/skipped plus the cleaned topic, summary and content.
    Used by store_wiki_draft (server-side storage) and by the iOS client-store mode,
    where the phone keeps the notes and applies the decision itself.
    """
    action = str(draft.get("wiki_decision", "")).strip().lower()
    reason = str(draft.get("reason", "")).strip()
    if action == "skip":
        return {"status": "skipped", "reason": reason or "LLM judged this note unnecessary."}
    if action not in {"store", "update"}:
        return {"status": "skipped", "reason": "LLM did not return a valid Wiki decision."}

    summary = _compact_wiki_summary(str(draft.get("summary", "")).strip())
    content = _compact_wiki_content(str(draft.get("new_content", "")).strip())
    if wiki_content_needs_rewrite(content):
        return {"status": "skipped", "reason": "The Wiki draft was empty or incomplete."}

    topic = proposed_topic
    if action == "update":
        matched_topic = str(draft.get("matched_topic", "")).strip()
        candidate_topics = {
            str(item.get("topic", ""))
            for item in existing_matches
            if isinstance(item, dict)
        }
        if not matched_topic or matched_topic not in candidate_topics:
            return {"status": "skipped", "reason": "LLM selected an update target outside the retrieved Wiki results."}
        topic = matched_topic

    return {"status": action, "topic": topic, "summary": summary or topic, "content": content, "reason": reason}


def store_wiki_draft(
    draft: Dict[str, Any],
    proposed_topic: str,
    existing_matches: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Validate the writer's save decision and apply the same policy in both entry points."""
    checked = validate_wiki_draft(draft, proposed_topic, existing_matches)
    if checked["status"] == "skipped":
        return checked
    action = checked["status"]
    summary = checked["summary"]
    content = checked["content"]
    topic = checked["topic"] if action == "update" else limit_wiki_topic(checked["topic"])
    result = call_skill(
        "update_wiki_page",
        topic=topic,
        summary=summary or topic,
        new_content=content,
    )
    return {"status": action, "topic": topic, "summary": summary or topic, "content": content, "result": str(result)}


def _compact_wiki_summary(summary: str) -> str:
    """Normalize a summary before storage."""
    # ADDED: summaries should be one concise sentence, not a second content body.
    summary = re.sub(r"\s+", " ", summary).strip()
    return summary[:MAX_WIKI_SUMMARY_CHARS]


def _compact_wiki_content(content: str) -> str:
    """Remove repeated Markdown lines and cap merged content size."""
    # ADDED: identical bullets/paragraphs are not stored twice after a merge.
    seen = set()
    kept: List[str] = []
    for line in content.splitlines():
        normalized = re.sub(r"\s+", "", line).lower()
        if normalized and normalized in seen:
            continue
        if normalized:
            seen.add(normalized)
        kept.append(line.rstrip())
    compacted = "\n".join(kept).strip()
    if len(compacted) > MAX_WIKI_CONTENT_CHARS:
        compacted = compacted[: MAX_WIKI_CONTENT_CHARS - 20].rstrip() + "\n...[內容已精簡]"
    return compacted


def wiki_content_needs_rewrite(content: str) -> bool:
    if not content.strip():
        return True
    return any(marker in content for marker in PLACEHOLDERS)


def _format_local_search(result: Any) -> str:
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False, indent=2)


def _maybe_print_local_search(result: Any) -> None:
    print(f"\n[Local Wiki Search]\n{truncate_text(_format_local_search(result))}")


def run_turn(
    client: OpenAI,
    model: str,
    history: List[Dict[str, str]],
    user_message: str,
    image_path: Optional[str] = None,
) -> None:
    image_analysis = ""
    if image_path:
        image_file = Path(image_path).expanduser()
        if not image_file.is_file():
            print(f"\n[Image error] Image file not found: {image_file}")
            return
        try:
            image_analysis = call_skill(
                "analyze_photo_content",
                image_path=str(image_file),
                user_request=user_message,
            )
            print(f"\n[Image Analysis]\n{truncate_text(image_analysis)}")
        except Exception as exc:  # noqa: BLE001
            print(f"\n[Image error] {exc}")
            return

    dialogue = format_recent_dialogue(history)
    planner_prompt = build_planner_user_prompt(user_message, image_analysis, dialogue)
    planner_messages = build_model_messages(build_planner_system_prompt(), planner_prompt)

    try:
        raw_plan = ask_json(client, model, planner_messages, label="planner")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[Planner error] {exc}")
        return

    plan = validate_plan(raw_plan)
    plan = apply_minimal_wiki_policy(plan, user_message)  # MODIFIED
    if plan["mode"] in {"research", "research_store"} and not user_requested_web_search(user_message):
        print(
            "\n[Search blocked] Planner requested web search, but the user did not explicitly request online search."
        )
        if plan["mode"] == "research_store":
            plan["mode"] = "store"
        else:
            plan["mode"] = "chat"
        plan["search_query"] = ""

    print(f"\n[Plan]\n{json.dumps(plan, ensure_ascii=False, indent=2)}")

    if plan["mode"] == "clarify":
        question = plan["clarify_question"] or "Please provide a bit more detail."
        print(f"\n[Qwen]\n{question}")
        history.append({"role": "user", "content": user_message})
        history.append({"role": "assistant", "content": question})
        return

    save_to_wiki = plan["mode"] in {"store", "research_store"}
    local_query = plan["topic"] or user_message
    local_search_result: Any = None
    should_lookup_local = (
        plan["retrieval_mode"] != "none"
        or save_to_wiki
    )

    local_search = ""
    if should_lookup_local:
        try:
            local_search_result = call_skill("search_wiki_pages", query=local_query, top_k=5)
            local_search = _format_local_search(local_search_result)
            _maybe_print_local_search(local_search_result)
        except Exception as exc:  # noqa: BLE001
            local_search = f"Local wiki search failed: {exc}"
            print(f"\n[Local wiki search error]\n{local_search}")

    web_search = ""
    if plan["mode"] in {"research", "research_store"} and plan["search_query"]:
        try:
            web_search = call_skill("search_online_info", query=plan["search_query"])
            print(f"\n[Search Result]\n{truncate_text(web_search)}")
        except Exception as exc:  # noqa: BLE001
            web_search = f"Search failed: {exc}"
            print(f"\n[Search error]\n{web_search}")

    existing_wiki = ""
    wiki_existed = False
    topic = plan["topic"] or build_default_topic(user_message, image_analysis)

    if save_to_wiki:
        update_existing = user_requested_wiki_update(user_message) or plan["retrieval_mode"] in {"exact", "related", "both"}
        if update_existing:
            try:
                target = call_skill("resolve_wiki_target", query=user_message or topic, proposed_topic=topic)
            except Exception as exc:  # noqa: BLE001
                print(f"\n[Wiki resolve error] {exc}")
                target = {"status": "not_found", "candidates": []}

            if target.get("status") == "matched":
                topic = str(target.get("topic", topic))
                wiki_existed = True
            elif target.get("status") == "ambiguous":
                candidates = target.get("candidates", [])
                candidate_text = "、".join(candidates[:5])
                question = (
                    f"I found multiple possible wiki pages: {candidate_text}. "
                    "Please tell me which one to update, or provide more keywords."
                )
                print(f"\n[Qwen]\n{question}")
                history.append({"role": "user", "content": user_message})
                history.append({"role": "assistant", "content": question})
                return

        try:
            existing_wiki = call_skill("read_wiki_page", topic=topic)
            wiki_existed = wiki_existed or not existing_wiki.startswith("No wiki record")
            print(f"\n[Wiki Before]\n{truncate_text(existing_wiki)}")
        except Exception as exc:  # noqa: BLE001
            existing_wiki = f"Read wiki failed: {exc}"
            print(f"\n[Wiki read error]\n{existing_wiki}")

    writer_prompt = build_writer_user_prompt(
        user_message=user_message,
        image_analysis=image_analysis,
        local_search=local_search,
        web_search=web_search,
        existing_wiki=existing_wiki,
        dialogue=dialogue,
        save_to_wiki=save_to_wiki,
    )
    writer_messages = build_model_messages(build_writer_system_prompt(save_to_wiki, explicit_request=user_requested_wiki_update(user_message)), writer_prompt)

    try:
        draft = ask_json(client, model, writer_messages, label="writer")
    except Exception as exc:  # noqa: BLE001
        print(f"\n[Writer error] {exc}")
        return

    if save_to_wiki and wiki_content_needs_rewrite(str(draft.get("new_content", ""))):
        retry_messages = writer_messages + [
            {
                "role": "user",
                "content": (
                    "The wiki draft is incomplete or contains placeholder text. Rewrite the JSON once with concrete facts only."
                ),
            }
        ]
        try:
            draft = ask_json(client, model, retry_messages, label="writer quality retry")
        except Exception as exc:  # noqa: BLE001
            print(f"\n[Writer quality error] {exc}")
            return

    reply = str(draft.get("reply", "")).strip() or "Done."

    if save_to_wiki:
        summary = str(draft.get("summary", "")).strip() or reply[:50]
        new_content = str(draft.get("new_content", "")).strip()
        if not new_content:
            new_content = (
                f"# {topic}\n\n"
                "## User Request\n"
                f"{user_message}\n\n"
                "## Image Analysis\n"
                f"{image_analysis or 'None'}\n\n"
                "## Local Wiki Search\n"
                f"{local_search or 'None'}\n\n"
                "## Web Search\n"
                f"{web_search or 'None'}\n"
            )

        existing_matches = []
        if isinstance(local_search_result, dict):
            existing_matches = local_search_result.get("candidates", []) or []

        try:
            result = store_wiki_draft(draft, topic, existing_matches)
            if result["status"] == "skipped":
                reason = result["reason"]
                print(f"\n[DB]\nSkip storing wiki note: {reason}")
                reply = f"已略過存入 Wiki：{reason}"
            else:
                topic = result["topic"]
                wiki_existed = result["status"] == "update"
                print(f"\n[DB]\n{result['result']}")
                reply = f"{'updated' if wiki_existed else 'created'} wiki note: {topic}"
        except Exception as exc:  # noqa: BLE001
            print(f"\n[DB error] Wiki decision or save failed: {exc}")
            reply = "Wiki 判斷或存入失敗，這次沒有寫入筆記。"

    print(f"\n[Qwen]\n{reply}")
    history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": reply})

def run_turn_api(
    client: OpenAI,
    model: str,
    history: List[Dict[str, str]],
    user_message: str,
    image_path: Optional[str] = None,
    image_analysis_override: Optional[str] = None,
    context: Optional[str] = None,
    local_notes: Optional[List[Dict[str, Any]]] = None,
    target_topic: Optional[str] = None,
) -> Dict[str, Any]:
    """One API turn (returns the final result; see run_turn_api_events for the steps)."""
    result: Dict[str, Any] = {}
    for event in run_turn_api_events(
        client, model, history, user_message,
        image_path=image_path, image_analysis_override=image_analysis_override, context=context,
        local_notes=local_notes, target_topic=target_topic, stream_reply=False,
    ):
        if event.get("type") == "done":
            result = event["result"]
    return result


def run_turn_api_events(
    client: OpenAI,
    model: str,
    history: List[Dict[str, str]],
    user_message: str,
    image_path: Optional[str] = None,
    image_analysis_override: Optional[str] = None,
    context: Optional[str] = None,
    local_notes: Optional[List[Dict[str, Any]]] = None,
    target_topic: Optional[str] = None,
    stream_reply: bool = False,
):
    """[v4.2] One API turn as a sequence of events:
    {"type": "stage", "stage": "planning" | "writing"}
    {"type": "delta", "text": "..."}   (only with stream_reply, when the turn does not save a note)
    {"type": "done", "result": {...}}  (the same object /turn returns)

    Notes are never saved by the streamed text: turns that save a note use the JSON writer as before
    and only send the final result.
""" 
    """One API turn.

    [v3] Two storage modes:
    - local_notes is None: legacy server-side Wiki (search/read/write the server database).
    - local_notes is a list (even empty): client-store mode. The iOS app keeps the notes in its
      own database, sends the related notes it found, and applies the returned decision itself.
      The server never reads or writes its Wiki database in this mode.

    [v3] context carries the earlier dialogue separately from user_message, so the save/lookup
    keyword rules only look at the current message (a past "記住" no longer triggers saving).
    """
    client_store = local_notes is not None

    image_analysis = image_analysis_override or ""
    if image_path:
        image_file = Path(image_path).expanduser()
        if image_file.is_file():
            image_analysis = call_skill(
                "analyze_photo_content",
                image_path=str(image_file),
                user_request=user_message,
            )

    dialogue = context.strip() if context and context.strip() else format_recent_dialogue(history)
    yield {"type": "stage", "stage": "planning"}
    planner_prompt = build_planner_user_prompt(user_message, image_analysis, dialogue)
    planner_messages = build_model_messages(build_planner_system_prompt(), planner_prompt)
    raw_plan = ask_json(client, model, planner_messages, label="planner")
    plan = validate_plan(raw_plan)
    plan = apply_minimal_wiki_policy(plan, user_message)  # MODIFIED

    # [v3] Clarify: return the question to the app (previously ignored by the API path).
    if plan["mode"] == "clarify":
        question = plan["clarify_question"] or "可以再多說一點嗎？"
        yield {"type": "done", "result": {
            "reply": question,
            "mode": "clarify",
            "topic": plan["topic"] or None,
            "summary": None,
            "local_search": None,
            "web_search": None,
            "image_analysis": image_analysis or None,
            "wiki_action": None,
        }}
        return

    save_to_wiki = plan["mode"] in {"store", "research_store"}
    local_query = plan["topic"] or user_message

    local_search_result = None
    local_search = ""
    wants_lookup = plan["retrieval_mode"] != "none" or save_to_wiki
    if client_store:
        notes = [item for item in (local_notes or []) if isinstance(item, dict) and item.get("topic")]
        if wants_lookup:
            notes = call_skill("filter_local_notes", query=local_query, notes=notes, target_topic=target_topic)
            local_search_result = {
                "query": local_query,
                "status": "related" if notes else "none",
                "exact": None,
                "candidates": notes,
            }
            local_search = _format_local_search(local_search_result)
    elif wants_lookup:
        local_search_result = call_skill("search_wiki_pages", query=local_query, top_k=5)
        local_search = _format_local_search(local_search_result)

    web_search = ""
    if plan["mode"] in {"research", "research_store"} and plan["search_query"]:
        web_search = call_skill("search_online_info", query=plan["search_query"])

    existing_wiki = ""
    topic = (target_topic or "").strip() or plan["topic"] or build_default_topic(user_message, image_analysis)

    if save_to_wiki:
        if client_store:
            # The phone sent the candidate notes; use the exact topic (or the note the user chose to continue).
            same = next((item for item in (local_notes or []) if str(item.get("topic", "")) == topic), None)
            if same:
                existing_wiki = f"[{same.get('topic')}]\nSummary: {same.get('summary', '')}\n\n{same.get('content', '')}"
        else:
            try:
                existing_wiki = call_skill("read_wiki_page", topic=topic)
            except Exception as exc:
                existing_wiki = f"Read wiki failed: {exc}"

    writer_prompt = build_writer_user_prompt(
        user_message=user_message,
        image_analysis=image_analysis,
        local_search=local_search,
        web_search=web_search,
        existing_wiki=existing_wiki,
        dialogue=dialogue,
        save_to_wiki=save_to_wiki,
    )
    yield {"type": "stage", "stage": "writing"}
    draft = None
    if stream_reply and not save_to_wiki:
        # [v4.2] Stream the reply as plain text; fall back to the JSON writer if streaming fails before any text.
        streamed = ""
        think = _ThinkFilter()
        try:
            stream_messages = build_model_messages(build_reply_stream_system_prompt(), writer_prompt)
            for piece in stream_model_content(client, model, stream_messages):
                text = think.feed(piece)
                if text:
                    streamed += text
                    yield {"type": "delta", "text": text}
            tail = think.flush()
            if tail:
                streamed += tail
                yield {"type": "delta", "text": tail}
            if streamed.strip():
                draft = {"reply": streamed.strip()}
        except Exception as exc:  # noqa: BLE001
            print(f"[writer stream error] {type(exc).__name__}: {exc}")
            if streamed.strip():
                raise RuntimeError("Writer 串流中斷，請重新嘗試。") from exc
            print("[writer] Switching to JSON fallback")
    if draft is None:
        writer_messages = build_model_messages(build_writer_system_prompt(save_to_wiki, explicit_request=user_requested_wiki_update(user_message)), writer_prompt)
        draft = ask_json(client, model, writer_messages, label="writer")

    reply = str(draft.get("reply", "")).strip() or "Done."
    summary = str(draft.get("summary", "")).strip() if save_to_wiki else ""
    new_content = str(draft.get("new_content", "")).strip() if save_to_wiki else ""

    wiki_action = None
    wiki_decision = None
    reason = None
    if save_to_wiki:
        existing_matches = []
        if isinstance(local_search_result, dict):
            existing_matches = list(local_search_result.get("candidates", []) or [])
        if client_store and target_topic:
            # The note the user explicitly chose to continue is always a valid update target.
            existing_matches.append({"topic": target_topic})

        try:
            if client_store:
                checked = validate_wiki_draft(draft, topic, existing_matches)
                wiki_decision = "skip" if checked["status"] == "skipped" else checked["status"]
                reason = checked.get("reason")
                if checked["status"] == "skipped":
                    reply = f"已略過存入 Wiki：{checked['reason']}"
                else:
                    topic = checked["topic"]
                    summary = checked["summary"]
                    new_content = checked["content"]
                # wiki_action stays None: the phone saves the note and reports the result itself.
            else:
                result = store_wiki_draft(draft, topic, existing_matches)
                if result["status"] == "skipped":
                    wiki_action = f"skipped:{result['reason']}"
                    reply = f"已略過存入 Wiki：{result['reason']}"
                else:
                    topic = result["topic"]
                    summary = result["summary"]
                    new_content = result["content"]
                    wiki_action = "updated" if result["status"] == "update" else "created"
        except Exception as exc:  # noqa: BLE001
            wiki_action = "error:wiki_save_failed"
            wiki_decision = "skip" if client_store else None
            reply = "Wiki 判斷或存入失敗，這次沒有寫入筆記。"

    response: Dict[str, Any] = {
        "reply": reply,
        "mode": plan["mode"],
        "topic": topic,
        "summary": summary if save_to_wiki else None,
        "local_search": None if client_store else local_search_result,
        "web_search": web_search or None,
        "image_analysis": image_analysis or None,
        "wiki_action": wiki_action,
    }
    if client_store:
        response.update({
            "wiki_decision": wiki_decision,
            "new_content": new_content if wiki_decision in {"store", "update"} else None,
            "reason": reason,
        })
    yield {"type": "done", "result": response}

def main() -> None:
    client = build_client()
    model = choose_model(client)
    print_banner(client, model)

    history: List[Dict[str, str]] = []

    while True:
        try:
            raw = input("\nYou > ")
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            break

        text, image_path = parse_user_input(raw)
        if text is None:
            continue

        if text == "/exit":
            print("Bye.")
            break

        if text == "/reset":
            history = []
            print("Conversation reset.")
            continue

        run_turn(client, model, history, text, image_path=image_path)


if __name__ == "__main__":
    main()

