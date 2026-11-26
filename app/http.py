"""供学校与出版社接入的 HTTP 服务（标准库实现）。

路由
====
POST /v1/books                 新书版 / 印刷码
POST /v1/resources             新资源版本
POST /v1/schools               新校点
POST /v1/lessons               新课时
POST /v1/citations             送审用途（附依据材料）
POST /v1/decisions             审核发布 / 停用（可带 Idempotency-Key）
GET  /v1/codes/{code}          按印刷码查公开、审核、替代、交付进展
GET  /v1/codes/{code}?school=  只看某校点
GET  /v1/schools               校点列表
POST /v1/schools/{id}/presence 网关联网 / 离线
GET  /v1/books/{id}/current?school=  当前公开结果
GET  /v1/operations            交接、回执与未完成处置
POST /v1/sync                  主动推进一轮下发/对账

所有错误统一返回 {"error": code, "message": ...}。
"""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import schema
from .schema import ValidationError
from .service import build_service

MAX_BODY = 1 << 20


class Handler(BaseHTTPRequestHandler):
    server_version = "TextbookResources/1"

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- 基础 ----------------------------------------------------------
    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, exc):
        status = getattr(exc, "status", 500)
        payload = exc.as_json() if isinstance(exc, ValidationError) else {
            "error": "internal_error", "message": "服务暂时无法处理该请求"}
        self._send(status, payload)

    def _body(self):
        length = self.headers.get("Content-Length", "0")
        try:
            length = int(length)
        except ValueError:
            raise ValidationError("Content-Length 无效")
        if not 1 <= length <= MAX_BODY:
            raise ValidationError("请求体必须为 1 字节至 1 MB 的 JSON")
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeError, ValueError):
            raise ValidationError("请求体必须是 UTF-8 JSON") from None
        if not isinstance(value, dict):
            raise ValidationError("请求体必须是 JSON 对象")
        return value

    def _query(self):
        return {key: values[-1] for key, values in parse_qs(
            urlparse(self.path).query, keep_blank_values=True).items()}

    def _route(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        return path

    # -- 方法分派 ------------------------------------------------------
    def do_POST(self):
        try:
            service = self.server.service
            path = self._route()
            body = self._body()
            actor = self.headers.get("X-Actor") or self.server.actor_default
            key = self.headers.get("Idempotency-Key")
            if path == "/v1/books":
                record, created = service.add_book(body, actor=actor,
                                                   evidence=body.get("evidence"))
                self._send(201 if created else 200, record)
            elif path == "/v1/resources":
                record, created = service.add_resource(body, actor=actor,
                                                       evidence=body.get("evidence"))
                self._send(201 if created else 200, record)
            elif path == "/v1/schools":
                record, created = service.add_school(body, actor=actor,
                                                     evidence=body.get("evidence"))
                self._send(201 if created else 200, record)
            elif path == "/v1/lessons":
                record, created = service.add_lesson(body, actor=actor,
                                                     evidence=body.get("evidence"))
                self._send(201 if created else 200, record)
            elif path == "/v1/citations":
                record, created = service.submit_citation(body, actor=actor)
                self._send(201 if created else 200, record)
            elif path == "/v1/decisions":
                record, created = service.decide(body, actor=actor, idempotency_key=key)
                self._send(201 if created else 200, record)
            elif path == "/v1/sync":
                service.sync_once()
                self._send(200, service.operations())
            else:
                match = re.fullmatch(r"/v1/schools/([A-Za-z0-9_-]{1,64})/presence", path)
                if match:
                    online = body.get("online")
                    if not isinstance(online, bool):
                        raise ValidationError("online 必须是布尔值", field="online")
                    self._send(200, service.set_presence(match.group(1), online, actor=actor))
                    return
                raise ValidationError("接口不存在", status=404, code="not_found")
        except ValidationError as exc:
            self._error(exc)
        except Exception:
            self.log_error("%s", __import__("traceback").format_exc())
            self._error(RuntimeError())

    def do_GET(self):
        try:
            service = self.server.service
            path = self._route()
            query = self._query()
            if path == "/v1/schools":
                self._send(200, {"schools": service.list_schools()})
            elif path == "/v1/lessons":
                self._send(200, {"lessons": service.list_lessons(
                    school=query.get("school"), book=query.get("book"))})
            elif path == "/v1/books":
                self._send(200, {"books": service.list_books(code=query.get("code"))})
            elif path == "/v1/operations":
                self._send(200, service.operations())
            elif path == "/v1/health":
                self._send(200, {"ok": True})
            else:
                match = re.fullmatch(r"/v1/codes/([^/]+)", path)
                if match:
                    from urllib.parse import unquote
                    records = service.resolve_code(unquote(match.group(1)),
                                                   school=query.get("school"))
                    self._send(200, {"code": unquote(match.group(1)), "records": records})
                    return
                match = re.fullmatch(r"/v1/books/([A-Za-z0-9_-]{1,64})/current", path)
                if match:
                    school = query.get("school")
                    if not school:
                        raise ValidationError("需要 school 查询参数", field="school")
                    self._send(200, service.current_publication(match.group(1), school))
                    return
                match = re.fullmatch(r"/v1/schools/([A-Za-z0-9_-]{1,64})", path)
                if match:
                    self._send(200, service.school_state_view(
                        match.group(1), book_id=query.get("book")))
                    return
                raise ValidationError("接口不存在", status=404, code="not_found")
        except ValidationError as exc:
            self._error(exc)
        except Exception:
            self.log_error("%s", __import__("traceback").format_exc())
            self._error(RuntimeError())


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, service, *, actor_default="member", verbose=False):
        self.service = service
        self.actor_default = actor_default
        self.verbose = verbose
        super().__init__(address, Handler)


def serve(host="127.0.0.1", port=8080, *, db_path=None, partner_url=None, verbose=False):
    service = build_service(db_path, partner_url)
    server = Server((host, port), service, verbose=verbose)
    return server


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="教材配套资源服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default=None)
    parser.add_argument("--partner", default=None, help="合作方服务基地址，例如 http://127.0.0.1:8087/packages")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    server = serve(args.host, args.port, db_path=args.db, partner_url=args.partner,
                   verbose=args.verbose)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
