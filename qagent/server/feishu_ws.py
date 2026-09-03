"""飞书长连接事件客户端（内网无公网部署用）。

原理：由本机主动向飞书云建立 WebSocket 出站通道（无需公网 IP/域名/证书，
只需出站可达 open.feishu.cn），事件从通道推下后转交与 HTTP 回调完全相同的
handle_feishu_event 处理——文件建任务、文本对话修订、message_id 去重、
文件类型过滤全部复用。回复/下载仍是服务端主动调用，同样出站。

使用：环境变量 FEISHU_WS=1 且配置 FEISHU_APP_ID/FEISHU_APP_SECRET 后，
qagent serve 启动时自动拉起（守护线程，自动重连）。需要可选依赖：

    pip install "qagent[feishu]"    # 或 pip install lark-oapi
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("qagent.server.feishu_ws")

# 事件处理线程池：文本消息的对话修订是分钟级 LLM 调用，
# 绝不能在 ws 收发线程内执行（会拖死心跳导致反复重连）
_EXECUTOR_POOL_SIZE = 2


def _ok_response():
    from lark_oapi.core.model import RawResponse

    resp = RawResponse()
    resp.status_code = 200
    return resp


class WsEventBridge:
    """把 SDK ws 通道的原始事件转交 handle_feishu_event 的桥接处理器。

    duck type EventDispatcherHandler：ws 客户端只调用
    `_do_without_validation(raw_request)`（长连接通道本身已由 App 凭证
    认证，SDK 在该路径跳过 verification token 校验，我们同样跳过）。
    """

    def __init__(self, service, executor: ThreadPoolExecutor | None = None) -> None:
        self._service = service
        self._executor = executor or ThreadPoolExecutor(
            max_workers=_EXECUTOR_POOL_SIZE, thread_name_prefix="feishu-ws",
        )

    def _handle(self, body: bytes | str) -> None:
        try:
            text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else str(body)
            payload = json.loads(text or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            logger.warning("飞书长连接事件体不是合法 JSON，已丢弃")
            return
        try:
            # verify_token=False：通道已认证，见 handle_feishu_event 文档
            handle_event(self._service, payload)
        except Exception:
            logger.exception("飞书长连接事件处理异常")

    def _do_without_validation(self, raw_request):
        body = getattr(raw_request, "body", b"")
        # 队列化：立即返回，处理在工作线程完成，不阻塞 ws 心跳
        self._executor.submit(self._handle, body)
        return _ok_response()


def handle_event(service, payload):
    from qagent.server.feishu import handle_feishu_event

    return handle_feishu_event(service, payload, headers=None, verify_token=False)


def _import_ws_client():
    """懒加载 SDK：缺失时抛 ImportError，由调用方降级为可读错误。"""
    from lark_oapi.ws import Client

    return Client


def start_ws_client(service) -> bool:
    """启动长连接客户端（守护线程）。返回是否成功拉起。

    失败只记日志不抛出：Web 服务不应因飞书配置问题拒绝启动。
    """
    import os
    import threading

    app_id = os.environ.get("FEISHU_APP_ID", "").strip()
    app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
    if not app_id or not app_secret:
        logger.error("FEISHU_WS=1 但未配置 FEISHU_APP_ID / FEISHU_APP_SECRET，长连接未启动")
        return False
    try:
        Client = _import_ws_client()
    except ImportError as exc:
        logger.error(
            "FEISHU_WS=1 需要飞书官方 SDK：pip install \"qagent[feishu]\""
            "（或 pip install lark-oapi）。缺失: %s", exc,
        )
        return False

    bridge = WsEventBridge(service)
    client = Client(app_id=app_id, app_secret=app_secret, event_handler=bridge)
    thread = threading.Thread(target=client.start, name="feishu-ws", daemon=True)
    thread.start()
    logger.info("飞书长连接已启动（自动重连开启），事件将实时推送到本服务")
    return True
