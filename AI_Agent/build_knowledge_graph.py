"""批次建立 Wiki 的知識圖譜。

用法（在 backend 目錄執行）：
  python build_knowledge_graph.py --existing
  python build_knowledge_graph.py --photos "..\\..\\測試集2"
  python build_knowledge_graph.py --existing --photos "..\\..\\測試集2"

既有筆記與照片最後都會通過 skills.rebuild_note_graph，因此實體合併規則
只有一份，之後 API 儲存新筆記也會使用同一套流程。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

import skills


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}


def _topic_from_photo(path: Path) -> str:
    # 保留檔名作為穩定識別；同名照片在不同資料夾時加上資料夾名稱。
    parent = path.parent.name.strip()
    stem = path.stem.strip()
    return f"照片｜{parent}｜{stem}" if parent else f"照片｜{stem}"


def _photo_rows() -> set[str]:
    rows = skills._wiki_rows()  # 這裡是本地批次工具，直接使用同一個 DB scope。
    return {topic for topic, _summary, _content, _embedding in rows}


def _make_photo_note(path: Path) -> tuple[str, str, str]:
    topic = _topic_from_photo(path)
    analysis = skills.analyze_photo_content(
        str(path),
        user_request=(
            "請把照片內容整理成可存入 Wiki 的繁體中文筆記。先寫一段摘要，再列出可直接看見的 "
            "人物、物品、文字、地點線索、事件或活動，以及它們之間可確認的關係。"
            "不要補充照片外的背景知識。"
        ),
    )
    summary = re.sub(r"\s+", " ", analysis).strip()[:160] or topic
    content = f"# {topic}\n\n{analysis.strip()}\n\n來源照片：{path.name}"
    return topic, summary, content


def process_existing() -> dict:
    rows = skills._wiki_rows()
    result = {"mode": "existing", "processed": [], "failed": []}
    for topic, summary, content, _embedding in rows:
        try:
            skills.rebuild_note_graph(topic, summary, content)
            result["processed"].append(topic)
            print(f"[OK] existing: {topic}")
        except Exception as exc:  # noqa: BLE001
            result["failed"].append({"topic": topic, "error": str(exc)})
            print(f"[FAIL] existing: {topic}: {exc}")
    return result


def process_photos(folder: Path, force: bool = False) -> dict:
    if not folder.exists():
        raise FileNotFoundError(f"找不到照片資料夾：{folder}")
    known_topics = _photo_rows()
    paths = sorted(p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS)
    result = {"mode": "photos", "folder": str(folder), "processed": [], "skipped": [], "failed": []}
    for path in paths:
        topic = _topic_from_photo(path)
        if topic in known_topics and not force:
            result["skipped"].append(topic)
            print(f"[SKIP] photo already stored: {path.name}")
            continue
        try:
            topic, summary, content = _make_photo_note(path)
            skills.update_wiki_page(topic, summary, content)
            result["processed"].append(topic)
            known_topics.add(topic)
            print(f"[OK] photo: {path.name} -> {topic}")
        except Exception as exc:  # noqa: BLE001
            result["failed"].append({"path": str(path), "topic": topic, "error": str(exc)})
            print(f"[FAIL] photo: {path.name}: {exc}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="建立 Wiki 實體、事件與關係圖譜")
    parser.add_argument("--existing", action="store_true", help="重新抽取資料庫內所有既有筆記")
    parser.add_argument("--photos", type=Path, help="掃描照片資料夾，建立新 Wiki 筆記並抽取圖譜")
    parser.add_argument("--force", action="store_true", help="照片已有同名筆記時仍重新分析")
    parser.add_argument("--report", type=Path, default=Path("knowledge_graph_build_report.json"))
    args = parser.parse_args()
    if not args.existing and not args.photos:
        parser.error("至少指定 --existing 或 --photos")

    reports = []
    if args.existing:
        reports.append(process_existing())
    if args.photos:
        reports.append(process_photos(args.photos.expanduser().resolve(), force=args.force))

    graph = skills.get_knowledge_graph()
    report = {"runs": reports, "graph": {"node_count": len(graph["nodes"]), "relation_count": len(graph["relations"])}}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完成：{report['graph']}\n報告：{args.report.resolve()}")
    return 1 if any(run["failed"] for run in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
