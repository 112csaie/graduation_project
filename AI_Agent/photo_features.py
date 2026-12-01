"""[v3] Photo-based features for the iOS app.

Both functions work in client-store mode: the phone keeps the notes and the wish list,
sends only text it prepared on the device (dates, place names, tags, scene descriptions,
recognized text) and applies the returned result itself. Nothing here reads or writes
the server-side Wiki database, and no photo is uploaded.

- run_memory_draft: turn a trip / concert album, or one month of an interest (月報), into a memory note (回憶筆記)
- run_extract_places: pull shop / place names out of a screenshot's recognized text (想去清單)
- run_extract_products: pull products to buy out of a screenshot's recognized text (購物清單)
"""
import re
from typing import Any, Dict, List, Optional

import my_agent

MEMORY_KINDS = {
    "trip": "一趟旅行",
    "concert": "一場演唱會或演出",
    "event": "一次活動",
    "album": "一本相簿",
    "monthly": "一個月的興趣紀錄（月報）",
}
MAX_PHOTO_CONTEXT_CHARS = 9000
MAX_PLACES = 10
MAX_PRODUCTS = 12
PLACE_CATEGORIES = {"餐廳", "咖啡廳", "甜點", "飲料", "酒吧", "景點", "展覽", "商店", "住宿", "其他"}


def build_memory_system_prompt() -> str:
    return (
        "You write personal memory notes (回憶筆記) for a photo album app.\n"
        "The user selected an album that the phone detected (a trip, a concert, an event). The phone sends text it prepared "
        "on the device: date range, place names, photo tags, short scene descriptions and recognized text. No photos are sent.\n"
        "Reply with exactly one JSON object and nothing else.\n\n"
        "Required JSON schema:\n"
        '{"reply":"...","topic":"...","summary":"...","new_content":"...","wiki_decision":"store|update|skip","matched_topic":"...","reason":"..."}\n\n'
        "Rules:\n"
        "- Write in Traditional Chinese.\n"
        "- topic: at most 10 characters, specific and recognizable, e.g. 台南兩天一夜, 小巨蛋演唱會, 京都賞楓. Prefer the album title when it is specific.\n"
        "- summary: one sentence under 60 characters (when, where, what).\n"
        "- new_content: Markdown. Start with the date range and places, then short sections such as ## 行程, ## 亮點, ## 吃了什麼, ## 備註 "
        "(only sections that have facts).\n"
        "- The material is grouped by day (### 第 N 天). In ## 行程 write one bullet per day that summarizes the WHOLE day: combine the day's places, "
        "the most frequent tags (the ×N counts show how often they appear) and several scene descriptions into 2–4 distinct activities, "
        "in time order when times are given. Never describe just one photo for a day.\n"
        "- Each ## 行程 bullet starts with the date, e.g. 「- 9/20（六）：…」. Never put ### headings or the material's 「### 第 N 天」 lines into the note.\n"
        "- 去過的地方 lines are place names that Apple Maps found from the photos' GPS — they are reliable. Use these real names for where the user went "
        "(e.g. 「下午到嘉義市立美術館看展」) instead of vague guesses like 「看起來像寺廟」.\n"
        "- Write naturally as what the user did (例如「上午在千葉看展、中午吃拉麵，晚上逛秋葉原的扭蛋店」), "
        "not as a list of photo records (avoid「有…照片」「有…紀錄」).\n"
        "- ## 亮點 lists 3–6 memorable things across the trip (specific shops, events, items with names from scene descriptions or recognized text).\n"
        "- Evidence strength: 已確認標籤 and scene descriptions (畫面) are reliable; 畫面像 comes from a photo-similarity model and may be wrong — "
        "use it only when it repeats several times in a day, and phrase it softly (看起來、似乎).\n"
        "- Never put photo counts, time ranges, tag counts (×N) or other statistics into the note; they are evidence for you, not content. "
        "If a day has almost no usable evidence, write a short honest line such as「這天照片較少，主要在曼谷市區」instead of numbers, "
        "and do not add a 備註 section just to state how many photos there are.\n"
        "- Use only facts in the supplied material. Do not invent names, prices, people, feelings or events. "
        "If something is uncertain, say it plainly (例如「照片看起來像…」).\n"
        "- Recognized text and scene descriptions may contain noise; keep only what is clearly meaningful.\n"
        "- wiki_decision: store for a new note. Use update only when a supplied local note is clearly about the same trip or event "
        "(same dates and place); then matched_topic must exactly equal that note's topic, and merge old and new facts without repetition.\n"
        "- Monthly interest report (相簿類型 is 一個月的興趣紀錄（月報）): the photos are one month of ONE interest "
        "(for example workouts, movies and exhibitions, live shows, cafes). Follow 月報重點 in 使用者補充. "
        "topic must equal the album title (例如 10月健身月報). Structure new_content as ## 本月概要 (2–3 sentences; you may state the 活動天數 "
        "given in 使用者補充 — the only number allowed), ## 紀錄 (one bullet per day or per item in date order, e.g. 「10/3 重訓，器材區」, "
        "「10/12 看了《…》」; names only when they appear in recognized text or scene descriptions), and ## 亮點 when there is something notable. "
        "Never comment on body shape, weight or appearance. Use update only when a supplied local note has the same title and the same month and year.\n"
        "- Use skip only when the material has almost no usable facts; explain in reason.\n"
        "- reply: one short sentence telling the user what was written.\n"
        "- No placeholders (TODO, TBD, None, null), no code fences, no text outside the JSON object.\n"
    )


def build_memory_user_prompt(
    kind: str,
    title_hint: str,
    date_range: str,
    places: List[str],
    photo_context: str,
    local_notes: List[Dict[str, Any]],
    user_note: str,
) -> str:
    notes_text = "\n\n".join(
        f"《{note.get('topic', '')}》\n摘要：{note.get('summary', '')}\n{my_agent.truncate_text(str(note.get('content', '')), 1500)}"
        for note in local_notes
        if isinstance(note, dict)
    ) or "（沒有）"
    return (
        f"相簿類型：{MEMORY_KINDS.get(kind, MEMORY_KINDS['album'])}\n"
        f"相簿標題：{title_hint or '（無）'}\n"
        f"日期：{date_range or '（未知）'}\n"
        f"地點：{'、'.join(p for p in places if p) or '（未知）'}\n"
        f"使用者補充：{user_note or '（無）'}\n\n"
        f"照片資料（手機上整理）：\n{my_agent.truncate_text(photo_context, MAX_PHOTO_CONTEXT_CHARS)}\n\n"
        f"手機上可能相關的既有筆記：\n{notes_text}\n"
    )


def run_memory_draft(
    client: Any,
    model: str,
    kind: str,
    title_hint: Optional[str],
    date_range: Optional[str],
    places: Optional[List[str]],
    photo_context: str,
    local_notes: Optional[List[Dict[str, Any]]] = None,
    user_note: Optional[str] = None,
) -> Dict[str, Any]:
    local_notes = [note for note in (local_notes or []) if isinstance(note, dict)]
    messages = my_agent.build_model_messages(
        build_memory_system_prompt(),
        build_memory_user_prompt(
            kind, (title_hint or "").strip(), (date_range or "").strip(), places or [],
            photo_context or "", local_notes, (user_note or "").strip(),
        ),
    )
    draft = my_agent.ask_json(client, model, messages, label="memory")
    proposed = str(draft.get("topic", "")).strip() or (title_hint or "").strip() or "回憶筆記"
    checked = my_agent.validate_wiki_draft(draft, proposed, local_notes)
    reply = str(draft.get("reply", "")).strip()
    if checked["status"] == "skipped":
        return {
            "reply": reply or "這本相簿的資料不夠，沒有寫成筆記。",
            "wiki_decision": "skip",
            "topic": None,
            "summary": None,
            "new_content": None,
            "reason": checked.get("reason", ""),
        }
    return {
        "reply": reply or f"已整理成《{checked['topic']}》",
        "wiki_decision": checked["status"],
        "topic": checked["topic"],
        "summary": checked["summary"],
        "new_content": checked["content"],
        "reason": checked.get("reason", ""),
    }


def build_places_system_prompt() -> str:
    return (
        "You extract places a user may want to visit from a screenshot (Instagram post, map, blog, LINE message).\n"
        "The phone sends the text recognized in the screenshot and sometimes a short image description.\n"
        "Reply with exactly one JSON object and nothing else.\n\n"
        "Required JSON schema:\n"
        '{"places":[{"name":"...","address":"...","area":"...","category":"餐廳|咖啡廳|甜點|飲料|酒吧|景點|展覽|商店|住宿|其他","note":"..."}]}\n\n'
        "Rules:\n"
        "- Only include shops, restaurants, cafes, attractions, exhibitions or venues whose name is clearly present in the text.\n"
        "- Map screenshots (Google Maps / Apple Maps): include ONLY the selected place — the name in the search box or on the place card "
        "(the one with rating, opening hours and buttons like 路線/開始/致電). Ignore the other shop labels drawn on the map.\n"
        "- name: the exact name as written (keep the original language). Do not include usernames, hashtags, prices or dish names as places.\n"
        "- address: the street address if it appears, otherwise an empty string. area: city or district if it appears, otherwise empty.\n"
        "- note: very short reason to go (recommended dish, opening hours, event dates) if it appears; otherwise empty. Traditional Chinese.\n"
        f"- At most {MAX_PLACES} places. Return an empty list when there is no clear place.\n"
        "- Do not invent addresses or places. No text outside the JSON object.\n"
    )


def _clean_place(item: Any) -> Optional[Dict[str, str]]:
    if not isinstance(item, dict):
        return None
    name = re.sub(r"\s+", " ", str(item.get("name", ""))).strip().strip("#@")
    if not name or len(name) > 40 or name in my_agent.PLACEHOLDERS:
        return None
    category = str(item.get("category", "")).strip()
    return {
        "name": name,
        "address": str(item.get("address", "")).strip()[:120],
        "area": str(item.get("area", "")).strip()[:40],
        "category": category if category in PLACE_CATEGORIES else "其他",
        "note": str(item.get("note", "")).strip()[:80],
    }


def run_extract_places(client: Any, model: str, text: str, image_analysis: Optional[str] = None) -> Dict[str, Any]:
    text = (text or "").strip()
    image_analysis = (image_analysis or "").strip()
    if not text and not image_analysis:
        return {"places": []}
    user_prompt = (
        f"截圖中的文字：\n{my_agent.truncate_text(text, 4000) or '（沒有）'}\n\n"
        f"圖片描述：\n{my_agent.truncate_text(image_analysis, 2000) or '（沒有）'}\n"
    )
    payload = my_agent.ask_json(
        client, model,
        my_agent.build_model_messages(build_places_system_prompt(), user_prompt),
        label="places",
    )
    places: List[Dict[str, str]] = []
    seen = set()
    for item in payload.get("places", []) if isinstance(payload.get("places"), list) else []:
        place = _clean_place(item)
        if not place:
            continue
        key = re.sub(r"\s+", "", place["name"]).lower()
        if key in seen:
            continue
        seen.add(key)
        places.append(place)
        if len(places) >= MAX_PLACES:
            break
    return {"places": places}


def build_products_system_prompt() -> str:
    return (
        "You extract products a user wants to buy from a screenshot (shopping post, product page, drugstore list, "
        "Instagram or Xiaohongshu post). The phone sends the text recognized in the screenshot and sometimes a short image description.\n"
        "Reply with exactly one JSON object and nothing else.\n\n"
        "Required JSON schema:\n"
        '{"items":[{"name":"...","brand":"...","price":"...","store":"...","country_code":"..","note":"..."}]}\n\n'
        "Rules:\n"
        "- Only include products whose name is clearly present in the text or the image description. One entry per distinct product.\n"
        "- Video or post screenshots (Xiaohongshu, Douyin, Instagram Reels) often show the product without writing its full name. "
        "If the brand and the product type are clear from the caption, hashtags or image description (e.g. 无印良品 + 炸毛 + a bottle of hair oil), "
        "add ONE entry named brand + product type in Traditional Chinese (e.g. 無印良品 護髮油) and put 「名稱待確認」 in note.\n"
        "- name: the product name as written (keep the original language, e.g. Japanese). Do not include usernames, hashtags or shop names as products.\n"
        "- brand: the brand if it appears, otherwise empty. price: the price with its currency as written (e.g. ¥1,980), otherwise empty.\n"
        "- store: where to buy it if the text says so (e.g. ドン・キホーテ, 松本清, a specific shop), otherwise empty. Do not guess a store.\n"
        "- country_code: ISO 3166-1 alpha-2 code of the country where the user should buy it (JP, KR, TH...) when the text makes it clear "
        "(language, currency, store, explicit mention), otherwise empty.\n"
        "- note: very short useful detail (size, color, limited edition, which floor) if it appears; otherwise empty. Traditional Chinese.\n"
        f"- At most {MAX_PRODUCTS} items. Return an empty list when there is no clear product.\n"
        "- Do not invent products, prices or stores. No text outside the JSON object.\n"
    )


def _clean_product(item: Any) -> Optional[Dict[str, str]]:
    if not isinstance(item, dict):
        return None
    name = re.sub(r"\s+", " ", str(item.get("name", ""))).strip().strip("#@")
    if not name or len(name) > 60 or name in my_agent.PLACEHOLDERS:
        return None
    code = str(item.get("country_code", "")).strip().upper()
    return {
        "name": name,
        "brand": str(item.get("brand", "")).strip()[:40],
        "price": str(item.get("price", "")).strip()[:30],
        "store": str(item.get("store", "")).strip()[:40],
        "country_code": code if re.fullmatch(r"[A-Z]{2}", code) else "",
        "note": str(item.get("note", "")).strip()[:80],
    }


def run_extract_products(client: Any, model: str, text: str, image_analysis: Optional[str] = None) -> Dict[str, Any]:
    text = (text or "").strip()
    image_analysis = (image_analysis or "").strip()
    if not text and not image_analysis:
        return {"items": []}
    user_prompt = (
        f"截圖中的文字：\n{my_agent.truncate_text(text, 4000) or '（沒有）'}\n\n"
        f"圖片描述：\n{my_agent.truncate_text(image_analysis, 2000) or '（沒有）'}\n"
    )
    payload = my_agent.ask_json(
        client, model,
        my_agent.build_model_messages(build_products_system_prompt(), user_prompt),
        label="products",
    )
    items: List[Dict[str, str]] = []
    seen = set()
    for raw in payload.get("items", []) if isinstance(payload.get("items"), list) else []:
        product = _clean_product(raw)
        if not product:
            continue
        key = re.sub(r"\s+", "", product["name"]).lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(product)
        if len(items) >= MAX_PRODUCTS:
            break
    return {"items": items}
