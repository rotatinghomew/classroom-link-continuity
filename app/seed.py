"""把 data/ 中的合成资料装进本地状态库，便于演练。

用法：
    python3 -m app.seed --db var/demo.sqlite3
    python3 -m app.http --db var/demo.sqlite3 --partner http://127.0.0.1:8087/packages

本脚本只装载资料（书版/印刷码、资源版本、校点、课时、送审用途），
不代替审核员发布决定，也不代替合作方受理下发。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .service import Service, build_service

DATA = Path(__file__).resolve().parents[1] / "data"


def load(name):
    return json.loads((DATA / (name + ".json")).read_text(encoding="utf-8"))


def seed(service: Service, *, actor="seed", publish=False):
    books = load("books")
    resources = load("resources")
    schools = load("schools")
    lessons = load("lessons")
    citations = load("citations")

    book_ids = {}
    for raw in books:
        record, _ = service.add_book(raw, actor=actor)
        book_ids[raw["id"]] = record["id"]
    resource_ids = {}
    for raw in resources:
        record, _ = service.add_resource(raw, actor=actor)
        resource_ids[raw["id"]] = record["id"]
    for raw in schools:
        service.add_school(raw, actor=actor)
    for raw in lessons:
        service.add_lesson({**raw, "book": book_ids.get(raw["book"], raw["book"])}, actor=actor)
    created = {}
    for raw in citations:
        record, was_new = service.submit_citation({
            "book": book_ids[raw["book"]],
            "school": raw["school"],
            "resource": resource_ids[raw["resource"]],
            "evidence": [raw["evidence"]],
        }, actor=actor)
        created[raw["id"]] = record["citation_id"]
    if publish:
        # 仅用于本地演练：由脚本代替审核员发布全部送审用途。
        for citation_id in created.values():
            try:
                service.decide({"citation": citation_id, "action": "publish",
                                "scope": "use", "evidence": ["种子演练自动发布"]},
                               actor=actor)
            except Exception as exc:  # 版本被整体停用等情形允许跳过
                print(f"skip {citation_id}: {exc}")
    return {"books": book_ids, "resources": resource_ids, "citations": created}


def main(argv=None):
    parser = argparse.ArgumentParser(description="装载合成教材资料")
    parser.add_argument("--db", default=None)
    parser.add_argument("--partner", default=None)
    parser.add_argument("--publish", action="store_true", help="同时发布全部送审用途")
    args = parser.parse_args(argv)
    service = build_service(args.db, args.partner)
    report = seed(service, publish=args.publish)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
