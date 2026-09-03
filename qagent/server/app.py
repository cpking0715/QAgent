"""QAgent HTTP 服务：任务 API + Web + SSE 推送。"""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import re
import signal
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from qagent.config import public_llm_settings, update_local_llm
from qagent.ingest import SUPPORTED
from qagent.server.auth import authorize, configured_token
from qagent.server.feishu import handle_feishu_event
from qagent.server.jobs import JobStore, default_jobs_root
from qagent.server.service import QAgentService

logger = logging.getLogger("qagent.server.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_CACHE: tuple[int, bytes] | None = None  # (mtime_ns, html)：页面改动即时生效，无需重启
SSE_INTERVAL_SECONDS = 1.0
SSE_PING_SECONDS = 15.0    # 心跳注释帧间隔：让死连接可被探测、代理不掐空闲连接
SSE_MAX_LIFETIME = 6 * 3600.0  # 单条 SSE 连接最长时长，超时由 EventSource 自动重连
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 上传体积上限（含 multipart 开销）
_TERMINAL_STATUSES = {"ready", "failed", "cancelled", "uploaded"}


def _index_html() -> bytes:
    global _INDEX_CACHE
    candidates = [
        Path.cwd() / "qagent" / "server" / "static" / "index.html",
        STATIC_DIR / "index.html",
    ]
    for path in candidates:
        if path.is_file():
            mtime = path.stat().st_mtime_ns
            if _INDEX_CACHE is not None and _INDEX_CACHE[0] == mtime:
                return _INDEX_CACHE[1]
            _INDEX_CACHE = (mtime, path.read_bytes())
            return _INDEX_CACHE[1]
    raise FileNotFoundError("缺少 qagent/server/static/index.html，请在仓库根目录运行 qagent serve")


def _origin_allowed(headers: dict[str, str]) -> bool:
    """浏览器写请求的跨站/DNS-rebinding 防护。

    携带 Origin 的请求必须与 Host 同源；curl / 飞书回调等
    非浏览器客户端不带 Origin，直接放行。
    """
    origin = headers.get("Origin")
    if not origin:
        return True
    host = (headers.get("Host") or "").split(":")[0].strip().lower()
    try:
        origin_host = (urlparse(origin).hostname or "").lower()
    except ValueError:
        return False
    return bool(origin_host) and origin_host == host


def _json(handler: BaseHTTPRequestHandler, code: int, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _headers(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    return {k: v for k, v in handler.headers.items()}


def _read_json(handler: BaseHTTPRequestHandler) -> dict:
    length = int(handler.headers.get("Content-Length") or 0)
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else {}


def _multipart_boundary(content_type: str) -> str:
    match = re.search(r'boundary="?([^";]+)"?', content_type)
    return match.group(1) if match else ""


def _parse_multipart(body: bytes, boundary: str) -> list[dict]:
    """解析 multipart/form-data（替代 cgi.FieldStorage，兼容 Python 3.12+）。

    返回 [{"name", "filename"|"", "data"}]，解析失败返回空列表。
    """
    if not boundary:
        return []
    delim = b"--" + boundary.encode("utf-8")
    fields: list[dict] = []
    for section in body.split(delim)[1:]:
        if section[:2] == b"--":  # 结束边界
            break
        section = section.lstrip(b"\r\n")
        head, sep, content = section.partition(b"\r\n\r\n")
        if not sep:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        headers_text = head.decode("utf-8", errors="replace")
        name = ""
        filename = ""
        disposition = ""
        for line in headers_text.splitlines():
            lower = line.lower()
            if lower.startswith("content-disposition:"):
                disposition = line
        name_match = re.search(r'name="([^"]*)"', disposition)
        file_match = re.search(r'filename="([^"]*)"', disposition)
        if name_match:
            name = name_match.group(1)
        if file_match:
            filename = file_match.group(1)
        fields.append({"name": name, "filename": filename, "data": content})
    return fields


def _uploads_from_multipart(body: bytes, content_type: str) -> tuple[list[tuple[str, bytes]], list[str]]:
    """返回 (可用上传, 被忽略的文件名)。扩展名/空文件被忽略时向用户报告。"""
    uploads: list[tuple[str, bytes]] = []
    skipped: list[str] = []
    for field in _parse_multipart(body, _multipart_boundary(content_type)):
        if field["name"] not in {"files", "file"}:
            continue
        name = Path(field["filename"] or "").name
        if not name:
            continue
        if Path(name).suffix.lower() not in SUPPORTED or not field["data"]:
            skipped.append(name)
            continue
        uploads.append((name, field["data"]))
    return uploads, skipped


def create_handler(service: QAgentService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _auth(self) -> str | None:
            ok, owner = authorize(_headers(self))
            if not ok:
                _json(self, 401, {"error": "未授权"})
                return None
            return owner

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/":
                page = _index_html()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            if path == "/health":
                _json(self, 200, {"ok": True})
                return
            # 只读分享兜底：仅任务详情/产物下载/输入文档预览三个只读端点
            # 接受 share token；写操作绝不接受分享凭证。
            # 注意用 self.headers（大小写不敏感取头）
            ok, owner = authorize(_headers(self))
            shared_token = ""
            if not ok:
                parts_probe = path.split("/")
                share_token = (parse_qs(parsed.query).get("share") or [""])[0] \
                    or self.headers.get("X-QAgent-Share", "")
                shareable = (
                    len(parts_probe) == 6 and parts_probe[1:3] == ["api", "jobs"]
                    and parts_probe[4] in {"artifacts", "inputs"}
                ) or (len(parts_probe) == 4 and parts_probe[1:3] == ["api", "jobs"])
                if share_token and shareable and service.share_access(parts_probe[3], share_token):
                    owner = "__shared__"
                    shared_token = share_token
                else:
                    _json(self, 401, {"error": "未授权"})
                    return
            if path == "/api/settings":
                _json(self, 200, public_llm_settings())
                return
            if path == "/api/jobs":
                try:
                    query = parse_qs(parsed.query)
                    limit = int((query.get("limit") or ["0"])[0] or 0)
                    offset = int((query.get("offset") or ["0"])[0] or 0)
                except ValueError:
                    _json(self, 400, {"error": "limit/offset 必须是整数"})
                    return
                result = service.list_jobs(
                    owner if owner != "anonymous" else None,
                    limit=limit or None,
                    offset=max(0, offset),
                    q=(query.get("q") or [None])[0],
                )
                _json(self, 200, result)
                return
            parts = path.split("/")
            if len(parts) == 4 and parts[1:3] == ["api", "jobs"]:
                try:
                    if owner == "__shared__":
                        job = service.get_job_shared(parts[3], shared_token)
                        if job is None:
                            _json(self, 403, {"error": "分享链接无效或已撤销"})
                            return
                    else:
                        job = service.get_job(parts[3])
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except ValueError as exc:
                    _json(self, 400, {"error": str(exc)})
                else:
                    _json(self, 200, job)
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "events":
                self._sse_events(parts[3], parsed.query)
                return
            if len(parts) == 6 and parts[1:3] == ["api", "jobs"] and parts[4] == "inputs":
                # GET /api/jobs/{id}/inputs/{name} —— 输入文档预览（pdf/docx 抽取文本）
                try:
                    text = service.input_file_text(parts[3], unquote(parts[5]))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    _json(self, 400, {"error": str(exc)})
                    return
                data = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "open-with":
                # GET /api/jobs/{id}/open-with?target=&name= —— 枚举本机打开方式
                try:
                    query = parse_qs(parsed.query)
                    _json(self, 200, service.list_open_with(
                        parts[3],
                        (query.get("target") or ["artifact"])[0],
                        unquote((query.get("name") or [""])[0]),
                    ))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except (RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 6 and parts[1:3] == ["api", "jobs"] and parts[4] == "artifacts":
                try:
                    file_path = service.artifact_path(parts[3], unquote(parts[5]))
                except (FileNotFoundError, ValueError) as exc:
                    _json(self, 404, {"error": str(exc)})
                    return
                data = file_path.read_bytes()
                mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404)

        def do_POST(self):
            if not _origin_allowed(_headers(self)):
                _json(self, 403, {"error": "跨站请求被拒绝"})
                return
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            if path == "/api/feishu/event":
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_UPLOAD_BYTES:
                    _json(self, 413, {"error": "请求体过大"})
                    return
                body = self.rfile.read(length)
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    _json(self, 400, {"error": "invalid json"})
                    return
                # 处理器整体兜底：任何异常都返回 200，避免飞书按 5xx 重推造成重复消费
                try:
                    result = handle_feishu_event(service, payload, _headers(self))
                except Exception:
                    logger.exception("飞书事件处理异常")
                    result = {"ok": False, "error": "internal"}
                _json(self, 200, result)
                return
            owner = self._auth()
            if owner is None:
                return
            if path == "/api/settings":
                try:
                    body = _read_json(self)
                except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                    _json(self, 400, {"error": f"请求体不是合法 JSON: {exc}"})
                    return
                try:
                    _json(
                        self,
                        200,
                        update_local_llm(
                            api_key=body.get("api_key"),
                            model=body.get("model"),
                            base_url=body.get("base_url"),
                        ),
                    )
                except ValueError as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if path == "/api/jobs":
                self._create_job(owner)
                return
            parts = path.split("/")
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "run":
                try:
                    body = _read_json(self)
                    stop_after = body.get("stop_after") or None
                    if stop_after is not None and not isinstance(stop_after, str):
                        stop_after = None
                    _json(self, 200, service.start_run(
                        parts[3], str(body.get("from") or "requirements"), stop_after,
                    ))
                except (FileNotFoundError, RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "cancel":
                try:
                    _json(self, 200, service.cancel_job(parts[3]))
                except (FileNotFoundError, RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "chat":
                try:
                    body = _read_json(self)
                    _json(self, 200, service.start_chat(parts[3], str(body.get("message") or "")))
                except (FileNotFoundError, RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "open":
                # POST /api/jobs/{id}/open {target, name, app?} —— 本地应用打开
                try:
                    body = _read_json(self)
                    app = body.get("app")
                    _json(self, 200, service.open_file(
                        parts[3],
                        str(body.get("target") or "artifact"),
                        str(body.get("name") or ""),
                        app=str(app) if isinstance(app, str) and app else None,
                    ))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except (RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "review":
                # POST /api/jobs/{id}/review {target, name} —— AI 审阅文件
                try:
                    body = _read_json(self)
                    _json(self, 200, service.start_review(
                        parts[3],
                        str(body.get("target") or "artifact"),
                        str(body.get("name") or ""),
                    ))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except (RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "share":
                # POST /api/jobs/{id}/share —— 创建/返回只读分享 token
                try:
                    _json(self, 200, service.create_share(parts[3]))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except (RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            self.send_error(404)

        def do_PUT(self):
            if not _origin_allowed(_headers(self)):
                _json(self, 403, {"error": "跨站请求被拒绝"})
                return
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            owner = self._auth()
            if owner is None:
                return
            parts = path.split("/")
            # PUT /api/jobs/{id}/artifacts/{name} —— 人工修改产物（分阶段确认工作流）
            if len(parts) == 6 and parts[1:3] == ["api", "jobs"] and parts[4] == "artifacts":
                try:
                    body = _read_json(self)
                    _json(self, 200, service.save_artifact(
                        parts[3], parts[5], str(body.get("content") or ""),
                    ))
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                except (ValueError, RuntimeError) as exc:
                    _json(self, 400, {"error": str(exc)})
                return
            self.send_error(404)

        def do_DELETE(self):
            if not _origin_allowed(_headers(self)):
                _json(self, 403, {"error": "跨站请求被拒绝"})
                return
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            owner = self._auth()
            if owner is None:
                return
            parts = path.split("/")
            if len(parts) == 4 and parts[1:3] == ["api", "jobs"]:
                try:
                    service.delete_job(parts[3])
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    _json(self, 400, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    _json(self, 400, {"error": str(exc)})
                    return
                _json(self, 200, {"ok": True, "id": parts[3]})
                return
            if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "share":
                # DELETE /api/jobs/{id}/share —— 撤销只读分享
                try:
                    result = service.revoke_share(parts[3])
                except FileNotFoundError as exc:
                    _json(self, 404, {"error": str(exc)})
                    return
                except (RuntimeError, ValueError) as exc:
                    _json(self, 400, {"error": str(exc)})
                    return
                _json(self, 200, result | {"id": parts[3]})
                return
            self.send_error(404)

        def _sse_events(self, job_id: str, query: str) -> None:
            """SSE 推送任务状态/日志变化；EventSource 无法带 header，token 走 query。"""
            expected = configured_token()
            if expected:
                token = (parse_qs(query).get("token") or [""])[0]
                if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
                    _json(self, 401, {"error": "未授权"})
                    return
            try:
                service.get_job(job_id)
            except FileNotFoundError as exc:
                _json(self, 404, {"error": str(exc)})
                return
            except ValueError as exc:
                _json(self, 400, {"error": str(exc)})
                return
            started = time.monotonic()
            last_ping = started
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                last = ""
                while True:
                    try:
                        job = service.get_job(job_id)
                    except FileNotFoundError:
                        return  # 任务已被删除，静默结束推送
                    snapshot = json.dumps(job, ensure_ascii=False, sort_keys=True)
                    if snapshot != last:
                        last = snapshot
                        self.wfile.write(f"data: {snapshot}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    if job.get("status") in _TERMINAL_STATUSES:
                        # 显式 done 帧（载荷为最终快照）：第三方 EventSource 客户端
                        # 靠它感知流结束，不再依赖"服务端断开→自动重连→再断开"的私有约定
                        self.wfile.write(f"event: done\ndata: {snapshot}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        break
                    now = time.monotonic()
                    if now - last_ping >= SSE_PING_SECONDS:
                        # 心跳注释帧：探测死连接、保活中间代理
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = now
                    if now - started >= SSE_MAX_LIFETIME:
                        return  # 超长连接主动断开，EventSource 会自动重连
                    time.sleep(SSE_INTERVAL_SECONDS)
            except (BrokenPipeError, ConnectionResetError):
                return  # 客户端断开
            except Exception:
                logger.exception("SSE 推送异常 job=%s", job_id)

        def _create_job(self, owner: str) -> None:
            content_type = self.headers.get("Content-Type", "")
            uploads: list[tuple[str, bytes]] = []
            skipped: list[str] = []
            if "multipart/form-data" in content_type:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_UPLOAD_BYTES:
                    _json(self, 413, {"error": "上传内容过大（上限 50MB）"})
                    return
                body = self.rfile.read(length) if length else b""
                uploads, skipped = _uploads_from_multipart(body, content_type)
            if not uploads:
                _json(self, 400, {"error": "请上传 md/txt/pdf/docx 文档"})
                return
            job = service.create_job(owner, uploads)
            if skipped:
                job["ignored_uploads"] = skipped
            _json(self, 200, job)

    return Handler


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    store: JobStore | None = None,
    service: QAgentService | None = None,
) -> None:
    job_store = store or JobStore(default_jobs_root())
    owns_service = service is None
    app = service or QAgentService(job_store)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if not is_loopback and not configured_token():
        # 开放绑定 + 无口令 = 任何人可建任务/改 base_url（进而把本机 API Key
        # 发往任意地址）。拒绝启动；确需裸奔时显式设置 QAGENT_ALLOW_NO_TOKEN=1
        if os.environ.get("QAGENT_ALLOW_NO_TOKEN") != "1":
            raise SystemExit(
                "安全检查未通过：--host 非 127.0.0.1 且未配置口令。\n"
                "  方案一：export QAGENT_TOKEN=内网口令 后再启动（推荐）\n"
                "  方案二：确认网络环境可信后 export QAGENT_ALLOW_NO_TOKEN=1 跳过检查"
            )
        logger.warning("已允许无口令开放监听（QAGENT_ALLOW_NO_TOKEN=1），请自行确保网络可信")
    stale = job_store.mark_stale_on_startup()
    if stale:
        logger.warning("服务重启：%d 个中断任务已标记为 failed（可续跑）", stale)
    httpd = ThreadingHTTPServer((host, port), create_handler(app))
    url = f"http://{host}:{port}/"
    print(f"[QAgent] 服务已启动 {url}  任务目录 {job_store.root}", flush=True)
    if os.environ.get("FEISHU_WS", "").strip() == "1":
        # 飞书长连接（内网无公网部署）：出站 WebSocket 接收事件，
        # 失败只记日志不阻断 Web 服务
        from qagent.server.feishu_ws import start_ws_client

        start_ws_client(app)
    if open_browser and host in {"127.0.0.1", "localhost"}:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    def _term(_signum, _frame):
        raise KeyboardInterrupt  # SIGTERM（docker stop）与 Ctrl+C 同路径退出

    try:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _term)
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[QAgent] 已停止")
    finally:
        httpd.server_close()
        if owns_service:
            # 不等待在途 LLM 调用（最长 600s×重试），避免 Ctrl+C 后挂数分钟
            app.shutdown()
