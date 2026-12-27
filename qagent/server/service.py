"""任务编排：异步跑流水线、对话修订。"""

from __future__ import annotations

import hmac
import json
import logging
import os
import platform
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from qagent.agent.llm import LLMCancelled, LLMClient, OpenAILLM
from qagent.agent.runner import STOP_POINTS, JobCancelled, QAgentRunner
from qagent.config import INTERMEDIATE_ARTIFACTS, INTERMEDIATE_DIR_NAME, resolve_config
from qagent.deliverables import list_deliverables
from qagent.ingest import ingest, read_document
from qagent.server.chat import (
    REVIEW_SYSTEM,
    build_review_prompt,
    clip_text,
    review_context_names,
    review_label,
    run_chat,
)
from qagent.server.jobs import ARTIFACT_NAMES, JobStore, locate_artifact
from qagent.server.openwith import list_apps_for_extension
from qagent.server.scope import SCOPE_DRAFT, inputs_include_test_requirements
from qagent.server.tools import job_config

logger = logging.getLogger("qagent.server.service")

NFR_FOLLOWUP = (
    "生成已完成。如果还要补 **性能 / 安全 / 兼容** 用例，直接说即可，"
    "例如「补充性能测试用例」。"
)
PHASE_HINT = (
    "「{step}」阶段已生成完毕。可直接在右侧产物抽屉里**编辑修改**，"
    "或对话告诉我调整；确认无误后点「继续下一阶段」。"
)
_CANCEL_WORDS = {"终止", "停止", "取消生成", "取消任务"}

# 上传文件名 → 产物标准名：命中即视为"已写好的产物"，原样落盘直接复用
_SEED_ALIASES = {
    "test-requirements.md": "test-requirements.md",
    "测试需求.md": "test-requirements.md",
    "test-plan.md": "test-plan.md",
    "测试方案.md": "test-plan.md",
    "risk.md": "risk.md",
    "风险.md": "risk.md",
    "coverage-matrix.md": "coverage-matrix.md",
    "覆盖矩阵.md": "coverage-matrix.md",
    "testcases.md": "testcases.md",
    "测试用例.md": "testcases.md",
}
_SEED_LABELS = {
    "test-requirements.md": "测试需求",
    "test-plan.md": "测试方案",
    "risk.md": "风险",
    "coverage-matrix.md": "覆盖矩阵",
    "testcases.md": "测试用例",
}
SEED_NOTE = (
    "检测到已写好的 {labels}，已直接作为当前产物（不会被覆盖）。"
    "接下来缺什么补什么：自动生成缺失的上游文档，再继续后续步骤。"
)


def _public_job(store: JobStore, job_id: str) -> dict:
    data = store.load(job_id).to_public()
    data["logs"] = store.recent_logs(job_id)
    data["chat"] = store.load_chat(job_id)
    data["inputs"] = [
        p.name for p in sorted(store.input_dir(job_id).iterdir()) if p.is_file()
    ]
    data["can_resume_cases"] = store.can_resume_from_matrix(job_id)
    data["deliverables"] = list_deliverables(data.get("artifacts") or {})
    data["stage"] = _next_stage(store, job_id)
    data["stream_log"] = (
        "stream-log.md"
        if (store.output_dir(job_id) / "stream-log.md").is_file()
        else None
    )
    return data


def _next_stage(store: JobStore, job_id: str) -> dict | None:
    """按产物存在性推导分阶段工作流的下一步（人工确认后续跑）。"""
    out = store.output_dir(job_id)

    def has(name: str) -> bool:
        return locate_artifact(out, name).is_file()

    if not has("test-requirements.md"):
        return None
    if not has("coverage-matrix.md"):
        return {
            "done": "test_requirements",
            "label": "生成测试方案（含风险与覆盖矩阵）",
            "from": "auto",  # auto：已有的方案/风险直接复用，只补缺失
            "stop_after": "coverage_matrix",
        }
    if not has("testcases.md"):
        return {
            "done": "coverage_matrix",
            "label": "生成测试用例与 QA Review",
            "from": "testcases",
            "stop_after": None,
        }
    return {
        "done": "export",
        "label": "重跑用例（复用方案与矩阵）",
        "from": "testcases",
        "stop_after": None,
    }


# 实时过程不截断：完整累积思考与输出文本（单字段 2MB 软上限防病态膨胀），
# 步骤切换时归档进 history，任务结束后落盘 stream-log.md 供随时回看
_LIVE_FIELD_CAP = 2_000_000


class QAgentService:
    def __init__(
        self,
        store: JobStore,
        llm_factory: Callable[[], LLMClient] | None = None,
        max_pipeline: int | None = None,
    ) -> None:
        self.store = store
        self._llm_factory = llm_factory or (lambda: OpenAILLM(resolve_config().llm))
        # 运行中任务的实时尾流（内存态，不落盘）：{job_id: {step, batch, tail, thinking}}
        self._live: dict[str, dict[str, str]] = {}
        self._live_lock = threading.Lock()
        workers = max_pipeline
        if workers is None:
            try:
                workers = int(os.environ.get("QAGENT_MAX_PIPELINE", "8"))
            except ValueError:
                workers = 8
        self._pipeline = ThreadPoolExecutor(max_workers=max(1, workers))
        # chat 独立小池：长流水线占满 pipeline 池时，对话修订仍能及时响应
        self._chat_pool = ThreadPoolExecutor(max_workers=4)

    def _llm(self) -> LLMClient:
        return self._llm_factory()

    def shutdown(self) -> None:
        """立即停止接收新任务并放弃排队中的执行（Ctrl+C / SIGTERM / docker stop）。"""
        for pool in (self._pipeline, self._chat_pool):
            pool.shutdown(wait=False, cancel_futures=True)

    # ── live 尾流：LLM delta → 内存缓冲 → _public 注入 → SSE 快照 diff 自动推送 ──
    def _live_clear(self, job_id: str) -> None:
        with self._live_lock:
            self._live.pop(job_id, None)

    def _live_snapshot(self, job_id: str) -> dict | None:
        with self._live_lock:
            live = self._live.get(job_id)
            return dict(live) if live else None

    def _make_live_cb(self, job_id: str, holder: dict, field: str) -> "Callable[[str], None]":
        """LLM delta 回调：完整累积到指定字段（软上限截尾防膨胀）。"""
        def _cb(text: str) -> None:
            if not text:
                return
            with self._live_lock:
                live = self._live.setdefault(job_id, self._new_live())
                live["step"] = holder.get("step") or live.get("step", "")
                if not live.get("since"):
                    live["since"] = time.time()
                live[field] = ((live.get(field) or "") + text)[-_LIVE_FIELD_CAP:]
        return _cb

    @staticmethod
    def _new_live() -> dict:
        return {"step": "", "batch": "", "tail": "", "thinking": "", "history": [], "since": 0.0}

    def _live_step(self, job_id: str, value: str) -> None:
        """步骤切换：上一阶段归档进 history（全过程可回看），开启新阶段计时。"""
        with self._live_lock:
            live = self._live.setdefault(job_id, self._new_live())
            prev_tail, prev_think = live.get("tail") or "", live.get("thinking") or ""
            if prev_tail or prev_think:
                live.setdefault("history", []).append({
                    "step": live.get("step") or value,
                    "tail": prev_tail,
                    "thinking": prev_think,
                })
            live["step"] = value
            live["tail"] = ""
            live["thinking"] = ""
            live["since"] = time.time()
            live["batch"] = ""

    def _live_batch(self, job_id: str, text: str) -> None:
        with self._live_lock:
            live = self._live.setdefault(job_id, self._new_live())
            live["batch"] = text

    def _public(self, job_id: str) -> dict:
        data = _public_job(self.store, job_id)
        live = self._live_snapshot(job_id)
        if live:
            data["live"] = live
        return data

    def create_job(self, owner: str, uploads: list[tuple[str, bytes]], title: str = "") -> dict:
        meta = self.store.create(owner=owner, title=title)
        out = self.store.output_dir(meta.id)
        seeded: list[str] = []
        for name, data in uploads:
            self.store.save_upload(meta.id, name, data)
            canonical = _SEED_ALIASES.get(Path(name).name.lower())
            if canonical and canonical not in seeded:
                # 中间产物种子落 .qagent/，交付物落顶层
                dest = (
                    out / INTERMEDIATE_DIR_NAME / canonical
                    if canonical in INTERMEDIATE_ARTIFACTS
                    else out / canonical
                )
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                seeded.append(canonical)
        if seeded:
            # 已写好的产物直接出导图，交付物列表立即可见（种子可能在 .qagent/ 下）
            try:
                from qagent.exporters.mindmap import (
                    write_plan_xmind, write_requirements_xmind,
                )

                if "test-plan.md" in seeded:
                    write_plan_xmind(
                        locate_artifact(out, "test-plan.md"), out / "test-plan.xmind",
                    )
                if "test-requirements.md" in seeded:
                    write_requirements_xmind(
                        locate_artifact(out, "test-requirements.md"),
                        out / "test-requirements.xmind",
                    )
            except (OSError, ValueError) as exc:
                logger.warning("种子导图生成失败 job=%s: %s", meta.id, exc)
            self.store.refresh_artifacts(meta.id)
            labels = "、".join(_SEED_LABELS.get(c, c) for c in seeded)
            self.store.append_chat(meta.id, "assistant", SEED_NOTE.format(labels=labels))
        awaiting = not (seeded or inputs_include_test_requirements(self.store, meta.id))
        self.store.update(meta.id, lambda m: setattr(m, "awaiting_scope", awaiting))
        if awaiting:
            self.store.append_chat(meta.id, "assistant", SCOPE_DRAFT)
        return self._public(meta.id)

    def get_job(self, job_id: str) -> dict:
        return self._public(job_id)

    def list_jobs(
        self, owner: str | None = None,
        limit: int | None = None, offset: int = 0, q: str | None = None,
    ) -> dict:
        """任务列表：支持关键词搜索与分页；只对返回页做逐任务装饰（stat/日志）。"""
        metas = self.store.list_jobs(owner)
        needle = (q or "").strip().lower()
        if needle:
            metas = [
                m for m in metas
                if needle in (m.title or "").lower() or needle in m.id.lower()
            ]
        total = len(metas)
        if offset > 0:
            metas = metas[offset:]
        if limit is not None and limit > 0:
            metas = metas[:limit]
        out = []
        for meta in metas:
            item = meta.to_public()
            item["logs"] = self.store.recent_logs(meta.id)
            item["can_resume_cases"] = self.store.can_resume_from_matrix(meta.id)
            out.append(item)
        return {"jobs": out, "total": total}

    def get_job_shared(self, job_id: str, token: str) -> dict | None:
        """只读分享视图：token 不匹配返回 None；剥离归属/飞书绑定/日志等敏感字段。"""
        meta = self.store.load(job_id)  # 不存在抛 FileNotFoundError
        if not token or not meta.share_token:
            return None
        if not hmac.compare_digest(token.encode("utf-8"), meta.share_token.encode("utf-8")):
            return None
        data = _public_job(self.store, job_id)
        for key in ("owner", "feishu_chat_id", "feishu_user_id", "share_token", "logs"):
            data.pop(key, None)
        data["shared_view"] = True
        return data

    def share_access(self, job_id: str, token: str) -> bool:
        """产物下载等只读端点的分享凭证校验。"""
        try:
            meta = self.store.load(job_id)
        except (FileNotFoundError, ValueError):
            return False
        if not token or not meta.share_token:
            return False
        return hmac.compare_digest(token.encode("utf-8"), meta.share_token.encode("utf-8"))

    def create_share(self, job_id: str) -> dict:
        """创建/复用只读分享 token。"""
        token = uuid.uuid4().hex
        self.store.update(job_id, lambda m: setattr(m, "share_token", token))
        return {"share_token": token}

    def revoke_share(self, job_id: str) -> dict:
        self.store.update(job_id, lambda m: setattr(m, "share_token", None))
        return {"ok": True}

    def delete_job(self, job_id: str) -> None:
        self.store.delete(job_id)

    _VALID_FROM = {
        "requirements", "auto", "testcases",
        "test_requirements", "test_plan", "risk", "coverage_matrix",
    }

    def start_run(
        self, job_id: str, from_step: str = "requirements", stop_after: str | None = None,
        allow_revising: bool = False,
    ) -> dict:
        if from_step not in self._VALID_FROM:
            raise ValueError(f"无效起点: {from_step}（可选: {sorted(self._VALID_FROM)}）")
        if stop_after is not None and stop_after not in STOP_POINTS:
            raise ValueError(f"无效停止点: {stop_after}（可选: {sorted(STOP_POINTS)}）")
        # 状态检查与置 running 必须在 job_lock 内完成：否则两个并发 run 请求
        # 都能读到非运行态，第二个会在第一个跑完后把任务完整重跑一遍
        busy = {"running"} if allow_revising else {"running", "revising"}
        lock = self.store.job_lock(job_id)
        with lock:
            meta = self.store.load(job_id)
            if meta.status in busy:
                raise RuntimeError("任务正在运行")
            if from_step == "testcases" and not self.store.can_resume_from_matrix(job_id):
                raise RuntimeError("尚未生成覆盖矩阵，不能只跑矩阵后")
            self.store.clear_logs(job_id)
            self._live_clear(job_id)

            def _mark(m) -> None:
                m.status = "running"
                m.from_step = from_step
                m.error = None
                m.cancel_requested = False
                m.current_step = ""
                m.awaiting_scope = False

            self.store.update(job_id, _mark)
        self._pipeline.submit(self._run_pipeline, job_id, from_step, stop_after)
        public = self.store.load(job_id).to_public()
        public["logs"] = self.store.recent_logs(job_id)
        return public | {
            "can_resume_cases": self.store.can_resume_from_matrix(job_id),
        }

    def cancel_job(self, job_id: str) -> dict:
        meta = self.store.load(job_id)
        if meta.status not in {"running", "revising"}:
            raise RuntimeError("当前没有正在运行的任务")
        # update 内部持 per-job 锁完成 读→改→写，
        # 与流水线线程的 meta 写入串行化，取消标志不会被覆盖丢失
        self.store.update(job_id, lambda m: setattr(m, "cancel_requested", True))
        self.store.append_log(job_id, "收到终止请求，正在停止生成…")
        return self._public(job_id)

    def _run_pipeline(self, job_id: str, from_step: str, stop_after: str | None = None) -> None:
        lock = self.store.job_lock(job_id)
        holder: dict = {"metrics": None}
        with lock:
            try:
                self._run_pipeline_locked(job_id, from_step, stop_after, holder)
            except (JobCancelled, LLMCancelled):
                def _cancelled(m) -> None:
                    m.status = "cancelled"
                    m.cancel_requested = False
                    m.error = None

                self.store.update(job_id, _cancelled)
                self.store.append_log(job_id, "已终止")
                self.store.refresh_artifacts(job_id)
            except Exception as exc:
                def _failed(m) -> None:
                    m.status = "failed"
                    m.error = [str(exc)]
                    m.cancel_requested = False

                try:
                    self.store.update(job_id, _failed)
                    self.store.append_log(job_id, f"ERROR: {exc}")
                except Exception:
                    # 异常处理器自身写盘失败（磁盘满等）不能再让异常逃出线程
                    logger.exception("任务 %s 终态写入失败", job_id)
                logger.exception("任务 %s 流水线失败", job_id)
            finally:
                self._write_stream_log(job_id, holder.get("live"))
                self._live_clear(job_id)
                self._ensure_terminal(job_id)
                self._write_run_metrics(job_id, from_step, stop_after, holder.get("metrics"))

    def _write_stream_log(self, job_id: str, live: dict | None) -> None:
        """全过程落盘 stream-log.md（思考+输出全文），产物抽屉可回看。"""
        if not live:
            return
        history = live.get("history") or []
        tail, thinking = live.get("tail") or "", live.get("thinking") or ""
        if not history and not tail and not thinking:
            return

        def section(step: str, think: str, content: str) -> str:
            parts = [f"## {step or '生成过程'}\n"]
            if think:
                parts.append(f"### 思考\n\n{think}\n")
            if content:
                parts.append(f"### 输出\n\n{content}\n")
            return "\n".join(parts)

        body = "\n".join(
            [section(h.get("step", ""), h.get("thinking", ""), h.get("tail", "")) for h in history]
            + [section(live.get("step", ""), thinking, tail)]
        )
        text = "# 生成过程记录\n\n> 本次运行的完整思考与输出流，由系统自动记录。\n\n" + body
        try:
            path = self.store.output_dir(job_id) / "stream-log.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError:
            logger.warning("任务 %s 生成过程记录写入失败", job_id)

    def _write_run_metrics(
        self, job_id: str, from_step: str, stop_after: str | None,
        metrics: dict | None,
    ) -> None:
        """运行指标落盘（run-metrics.json）：成功/失败/取消都记录，可观测地基。"""
        if not metrics:
            return
        metrics = dict(metrics)
        metrics["from_step"] = from_step
        metrics["stop_after"] = stop_after
        try:
            metrics["status"] = self.store.load(job_id).status
        except Exception:
            pass
        path = self.store.job_dir(job_id) / "run-metrics.json"
        try:
            path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            logger.warning("任务 %s 运行指标写入失败", job_id)

    def _ensure_terminal(self, job_id: str) -> None:
        """兜底：任何路径退出后任务不得停留在 running/revising。

        异常处理器自身出错（磁盘满/meta 损坏）时，上面 except 分支可能没写成
        终态；这里复查一次，保证 SSE/UI 不会永远显示"生成中"。
        """
        try:
            meta = self.store.load(job_id)
        except Exception:
            return  # 任务已删除或彻底不可读，无从兜底
        if meta.status not in {"running", "revising"}:
            return

        def _force(m) -> None:
            if m.status in {"running", "revising"}:
                m.status = "failed"
                m.error = m.error or ["任务异常终止，可用「补齐缺失产物」从断点继续"]
                m.cancel_requested = False

        try:
            self.store.update(job_id, _force)
            logger.warning("任务 %s 经兜底路径置为 failed", job_id)
        except Exception:
            logger.exception("任务 %s 兜底终态写入失败", job_id)

    def _run_pipeline_locked(
        self, job_id: str, from_step: str, stop_after: str | None = None,
        holder: dict | None = None,
    ) -> None:
        if self.store.load(job_id).cancel_requested:
            raise JobCancelled("用户终止")
        config = job_config(self.store, job_id)
        compiled = self.store.input_dir(job_id) / "_compiled" / "requirement.md"
        inputs = [
            p for p in self.store.input_dir(job_id).iterdir()
            if p.is_file() and not p.name.startswith(".")
        ]
        if inputs:
            ingest(self.store.input_dir(job_id), compiled, workspace=self.store.job_dir(job_id))
        elif compiled.is_file():
            pass
        else:
            compiled.parent.mkdir(parents=True, exist_ok=True)
            compiled.write_text("# 空需求\n", encoding="utf-8")

        live_holder: dict = {"step": ""}

        def on_log(message: str) -> None:
            self.store.append_log(job_id, message)

        def on_step(step_id: str, index: int, total: int, label: str) -> None:
            value = f"{index}/{total} {label}" if label else f"{index}/{total}"
            self.store.update(
                job_id, lambda m, v=value: setattr(m, "current_step", v),
            )
            # 每步开始时上一步产物已落盘：即时刷新产物清单，
            # SSE 会把更新推给前端（交付卡片/步骤条绿勾/预览下拉实时出现）
            self.store.refresh_artifacts(job_id)
            # live 尾流同步切换标题并清空上一阶段内容
            live_holder["step"] = value
            self._live_step(job_id, value)

        def on_progress(text: str) -> None:
            self._live_batch(job_id, text)

        def should_cancel() -> bool:
            # load 走内存缓存，不再每条日志读盘
            return bool(self.store.load(job_id).cancel_requested)

        llm = self._llm()
        # 流式模式下 LLM 在 chunk 间检查该回调，取消延迟从"整次调用"降到秒级
        if should_cancel and hasattr(llm, "should_cancel"):
            llm.should_cancel = should_cancel
        # 流式 delta → live 尾流：随 SSE 快照推给前端，生成过程实时可见
        if hasattr(llm, "on_content_delta"):
            llm.on_content_delta = self._make_live_cb(job_id, live_holder, "tail")
        if hasattr(llm, "on_thinking_delta"):
            llm.on_thinking_delta = self._make_live_cb(job_id, live_holder, "thinking")
        runner = QAgentRunner(
            config, llm, on_log=on_log, should_cancel=should_cancel,
            on_step=on_step, on_progress=on_progress,
        )
        try:
            result = runner.run(
                compiled, start_from=from_step, stop_after=stop_after,
            )
        finally:
            # 失败/取消路径也持有指标快照（run() 的 finally 已落 _last_metrics）
            if holder is not None:
                holder["metrics"] = getattr(runner, "_last_metrics", None) or {}
                holder["live"] = self._live_snapshot(job_id)
        if self.store.load(job_id).cancel_requested:
            raise JobCancelled("用户终止")
        self.store.update(job_id, lambda m: setattr(m, "case_count", result.case_count))
        self.store.refresh_artifacts(job_id)
        if result.success:
            if result.stopped_after:
                stopped = result.stopped_after

                def _phase_done(m) -> None:
                    m.status = "ready"
                    m.error = None
                    m.case_count = result.case_count
                    m.current_step = f"阶段完成：{stopped}，可修改产物后继续"

                self.store.update(job_id, _phase_done)
                self.store.append_chat(job_id, "assistant", PHASE_HINT.format(step=stopped))
            else:
                def _ready(m) -> None:
                    m.status = "ready"
                    m.error = None
                    m.case_count = result.case_count
                    m.current_step = "9/9 完成"

                self.store.update(job_id, _ready)
                self.store.append_chat(job_id, "assistant", NFR_FOLLOWUP)
        else:
            def _failed(m) -> None:
                m.status = "failed"
                m.error = result.errors

            self.store.update(job_id, _failed)

    def input_file_text(self, job_id: str, name: str) -> str:
        """输入文档预览：md/txt 直读，pdf/docx 抽取文本。"""
        safe = Path(name).name
        path = self.store.input_dir(job_id) / safe
        if not path.is_file():
            raise FileNotFoundError(safe)
        return read_document(path)

    # 打开本地文件前的文件名白名单：字母/数字/中文/点横线下划线，
    # 保证任何 shell 元字符都进不了 subprocess 参数
    _SAFE_FILENAME = re.compile(r"^[\w.\-\u4e00-\u9fff]+$")

    def _job_file_path(self, job_id: str, target: str, name: str) -> Path:
        """解析并校验任务文件路径（open/open-with 共用）。"""
        if target not in {"input", "artifact"}:
            raise ValueError("target 必须是 input 或 artifact")
        safe = Path(name).name
        if not self._SAFE_FILENAME.fullmatch(safe):
            raise ValueError(f"非法文件名: {safe!r}")
        if target == "input":
            path = self.store.input_dir(job_id) / safe
            if not path.is_file():
                raise FileNotFoundError(safe)
            return path
        return self.artifact_path(job_id, safe)  # 复用产物目录安全校验

    def list_open_with(self, job_id: str, target: str, name: str) -> dict:
        """枚举本机声明支持该文件类型的打开方式（macOS 应用清单）。"""
        path = self._job_file_path(job_id, target, name)
        apps = list_apps_for_extension(path.suffix) if platform.system() == "Darwin" else []
        return {"name": path.name, "ext": (path.suffix or "").lstrip(".").lower(), "apps": apps}

    def open_file(self, job_id: str, target: str, name: str, app: str | None = None) -> dict:
        """本地场景：按文件类型交给系统默认应用打开；指定 app 时用 `open -a` 打开。"""
        path = self._job_file_path(job_id, target, name)
        system = platform.system()
        if app and system != "Darwin":
            raise ValueError("指定应用打开仅支持 macOS")
        if app:
            # 应用名必须在枚举结果内，防止任意值进入命令参数
            allowed = {a["name"] for a in list_apps_for_extension(path.suffix)}
            if app not in allowed:
                raise ValueError(f"未找到可打开 .{path.suffix.lstrip('.')} 的应用: {app}")
            proc = subprocess.run(["open", "-a", app, str(path)], capture_output=True, timeout=10)
        elif system == "Darwin":
            # 交给系统按文件类型关联的默认应用，由用户本机设置决定
            proc = subprocess.run(["open", str(path)], capture_output=True, timeout=10)
        elif system == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return {"ok": True}
        else:
            proc = subprocess.run(["xdg-open", str(path)], capture_output=True, timeout=10)
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", errors="ignore")[:200].strip()
            raise RuntimeError(f"打开失败: {detail or proc.returncode}")
        return {"ok": True}

    def start_review(self, job_id: str, target: str, name: str) -> dict:
        """AI 审阅（类似 agent 的一次深读）：带交叉参考材料，结果落对话流。"""
        if target not in {"input", "artifact"}:
            raise ValueError("target 必须是 input 或 artifact")
        safe = Path(name).name
        self._reject_if_locked(job_id)
        lock = self.store.job_lock(job_id)
        with lock:
            meta = self.store.load(job_id)
            if meta.status == "running":
                raise RuntimeError("流水线运行中，稍后再审阅")
            if meta.status == "revising":
                raise RuntimeError("正在处理上一条消息，请稍候")
            prev_status = (
                meta.status if meta.status in {"failed", "cancelled"} else "ready"
            )
            content, context = self._review_material(job_id, target, safe)
            label = review_label(target, safe)
            self.store.update(job_id, lambda m: setattr(m, "status", "revising"))
            self.store.append_log(job_id, f"AI 审阅中：{label}")
        self._chat_pool.submit(self._run_review, job_id, label, content, context, prev_status)
        return self.get_job(job_id)

    def _review_material(
        self, job_id: str, target: str, safe: str,
    ) -> tuple[str, list[tuple[str, str, str]]]:
        out = self.store.output_dir(job_id)
        if target == "input":
            content = self.input_file_text(job_id, safe)
            produced = sorted(
                p.name for p in out.iterdir()
                if p.is_file() and not p.name.startswith(".")
            )
            context = [("产物清单", "当前已生成产物", "\n".join(produced) or "暂无")]
            return content, context
        if not safe.endswith(".md"):
            raise ValueError("仅支持审阅 Markdown 产物")
        path = locate_artifact(out, safe)
        if not path.is_file():
            raise FileNotFoundError(safe)
        content = path.read_text(encoding="utf-8")
        context = []
        for ref in review_context_names(safe):
            ref_path = locate_artifact(out, ref)
            if ref_path.is_file():
                context.append((
                    "参考产物", review_label("artifact", ref),
                    clip_text(ref_path.read_text(encoding="utf-8")),
                ))
        return content, context

    def _run_review(
        self, job_id: str, label: str, content: str,
        context: list[tuple[str, str, str]], prev_status: str = "ready",
    ) -> None:
        lock = self.store.job_lock(job_id)
        with lock:
            def _cancelled() -> bool:
                return bool(self.store.load(job_id).cancel_requested)

            def _finalize() -> None:
                self._live_clear(job_id)

                def _mark(m) -> None:
                    if m.status == "revising":
                        if m.cancel_requested:
                            m.status = "cancelled"
                            m.cancel_requested = False
                        else:
                            # 审阅不改变任务本身的完成度：回到进入修订前的状态
                            m.status = "uploaded" if m.awaiting_scope else prev_status

                self.store.update(job_id, _mark)

            def _finish(message: str, log: str = "") -> None:
                self.store.append_chat(job_id, "assistant", message)
                if log:
                    self.store.append_log(job_id, log)
                _finalize()

            try:
                prompt = build_review_prompt(label, content, context)
                llm = self._llm()
                if hasattr(llm, "should_cancel"):
                    llm.should_cancel = _cancelled
                # 审阅流式尾流：live.head 直接用审阅标签
                review_holder: dict = {"step": f"AI 审阅 · {label}"}
                if hasattr(llm, "on_content_delta"):
                    llm.on_content_delta = self._make_live_cb(job_id, review_holder, "tail")
                if hasattr(llm, "on_thinking_delta"):
                    llm.on_thinking_delta = self._make_live_cb(job_id, review_holder, "thinking")
                text = llm.complete(REVIEW_SYSTEM, prompt).strip()
            except LLMCancelled:
                # 用户终止：不再落审阅结果
                _finish(f"【审阅·{label}】\n\n已终止", f"AI 审阅已终止：{label}")
                return
            except Exception as exc:  # 审阅失败也落对话，用户可见原因
                if _cancelled():
                    _finish(f"【审阅·{label}】\n\n已终止", f"AI 审阅已终止：{label}")
                else:
                    logger.warning("任务 %s 审阅失败: %s", job_id, exc)
                    _finish(f"【审阅·{label}】\n\n审阅失败：{exc}")
                return
            if _cancelled() or not text:
                note = "已终止" if _cancelled() else "审阅失败：结果为空"
                _finish(f"【审阅·{label}】\n\n{note}")
                return
            _finish(
                f"【审阅·{label}】\n\n{text}",
                f"AI 审阅完成：{label}",
            )

    def _reject_if_locked(self, job_id: str) -> None:
        """流水线/修订占用任务锁时立即拒绝，而不是阻塞等锁到其结束。"""
        lock = self.store.job_lock(job_id)
        if not lock.acquire(blocking=False):
            raise RuntimeError("任务正在运行，稍后再试")
        lock.release()

    def start_chat(self, job_id: str, message: str) -> dict:
        """立刻落盘用户消息并异步回复，避免 Web 端空等 LLM。"""
        text = (message or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        if text in _CANCEL_WORDS:
            return self.cancel_job(job_id)
        self._reject_if_locked(job_id)
        lock = self.store.job_lock(job_id)
        with lock:
            meta = self.store.load(job_id)
            if meta.status == "running":
                raise RuntimeError("流水线运行中，稍后再对话")
            if meta.status == "revising":
                raise RuntimeError("正在回复上一条消息")
            prev_status = meta.status if meta.status in {"failed", "cancelled"} else "ready"
            self.store.update(job_id, lambda m: setattr(m, "status", "revising"))
            self.store.append_chat(job_id, "user", text)
            self.store.append_log(job_id, "正在回复…")
        self._chat_pool.submit(self._run_chat, job_id, text, prev_status)
        return self.get_job(job_id)

    def chat(self, job_id: str, message: str) -> dict:
        """同步修订（飞书等需要拿到 reply 再回消息）。"""
        text = (message or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        if text in _CANCEL_WORDS:
            public = self.cancel_job(job_id)
            return {"ok": True, "reply": "已请求终止当前任务。", "notes": [], "rerun": None, "job": public}
        self._reject_if_locked(job_id)
        lock = self.store.job_lock(job_id)
        with lock:
            meta = self.store.load(job_id)
            if meta.status == "running":
                raise RuntimeError("流水线运行中，稍后再对话")
            if meta.status == "revising":
                raise RuntimeError("正在回复上一条消息")
            prev_status = meta.status if meta.status in {"failed", "cancelled"} else "ready"
            self.store.update(job_id, lambda m: setattr(m, "status", "revising"))
            # 与 _run_chat 同理：确认要重跑时不写瞬变终态
            result = self._chat_locked(job_id, text, persist_user=True, finalize=False)
            rerun = result.get("rerun")
        if rerun:
            # 分段工作流：范围确认后先只生成测试需求
            stop = "test_requirements" if rerun == "requirements" else None
            try:
                job = self.start_run(job_id, rerun, stop_after=stop, allow_revising=True)
            except (RuntimeError, ValueError) as exc:
                self.store.append_chat(job_id, "assistant", f"重跑未启动：{exc}")
                logger.warning("任务 %s 对话后重跑失败: %s", job_id, exc)
                self._finalize_chat(job_id, prev_status)
                job = self.get_job(job_id)
            return {**result, "job": job}
        self._finalize_chat(job_id, prev_status)
        return {**result, "job": self.get_job(job_id)}

    def _run_chat(self, job_id: str, message: str, prev_status: str = "ready") -> None:
        lock = self.store.job_lock(job_id)
        with lock:
            # 确认要触发重跑时先不写终态：revising → running 无缝衔接，
            # 避免出现"ready 且无产物"的瞬变终态（SSE 会据此提前断流）
            result = self._chat_locked(job_id, message, persist_user=False, finalize=False)
            rerun = result.get("rerun")
        if rerun:
            # start_run 自带加锁，必须在本线程持锁范围外调用（job_lock 不可重入）
            try:
                # 分段工作流：范围确认后先只生成测试需求，人工确认后再继续
                stop = "test_requirements" if rerun == "requirements" else None
                self.start_run(job_id, rerun, stop_after=stop, allow_revising=True)
                return
            except (RuntimeError, ValueError) as exc:
                # 重跑没起来必须让用户在对话流里看到原因，而不是只进服务端日志
                msg = f"重跑未启动：{exc}"
                self.store.append_chat(job_id, "assistant", msg)
                logger.warning("任务 %s 对话后重跑失败: %s", job_id, exc)
        self._finalize_chat(job_id, prev_status)

    def _chat_locked(
        self, job_id: str, message: str, persist_user: bool,
        prev_status: str = "ready", finalize: bool = True,
    ) -> dict:
        if self.store.load(job_id).cancel_requested:
            def _cancelled(m) -> None:
                m.status = "cancelled"
                m.cancel_requested = False

            self.store.update(job_id, _cancelled)
            return {"ok": False, "reply": "已终止", "notes": [], "rerun": None}
        llm = self._llm()

        def _cancelled() -> bool:
            # 修订同样响应终止：流式模式下 chunk 间生效
            return bool(self.store.load(job_id).cancel_requested)

        if hasattr(llm, "should_cancel"):
            llm.should_cancel = _cancelled
        try:
            result = run_chat(self.store, job_id, message, llm, persist_user=persist_user)
        except LLMCancelled:
            self.store.append_chat(job_id, "assistant", "已终止")
            result = {"ok": False, "reply": "已终止", "notes": [], "rerun": None}
        except Exception as exc:
            self.store.append_chat(job_id, "assistant", f"回复失败：{exc}")
            result = {"ok": False, "reply": str(exc), "notes": [], "rerun": None}
        self.store.refresh_artifacts(job_id)
        if finalize:
            self._finalize_chat(job_id, prev_status)
        return result

    def _finalize_chat(self, job_id: str, prev_status: str) -> None:
        def _finalize(m) -> None:
            if m.status == "revising":
                if m.cancel_requested:
                    m.status = "cancelled"
                    m.cancel_requested = False
                else:
                    # 回到进入修订前的状态：failed 任务不会因一次对话被"洗白"成 ready
                    m.status = "uploaded" if m.awaiting_scope else prev_status

        self.store.update(job_id, _finalize)

    def artifact_path(self, job_id: str, name: str) -> Path:
        safe = Path(name).name
        path = locate_artifact(self.store.output_dir(job_id), safe).resolve()
        out = self.store.output_dir(job_id).resolve()
        if out not in path.parents and path != out:
            raise ValueError("非法产物路径")
        if not path.is_file():
            raise FileNotFoundError(safe)
        return path

    def save_artifact(self, job_id: str, name: str, content: str) -> dict:
        """人工修改产物（分阶段确认工作流）：仅允许编辑 Markdown 类产物。"""
        meta = self.store.load(job_id)
        if meta.status in {"running", "revising"}:
            raise RuntimeError("任务执行中，暂不能编辑产物；请先终止或等待完成")
        safe = Path(name).name
        # 产物全部是计划内的 Markdown 白名单（中间产物亦在其中，供分阶段确认）
        allowed = {filename for filename in ARTIFACT_NAMES if filename.endswith(".md")}
        if safe not in allowed:
            raise ValueError(f"仅支持编辑 Markdown 产物: {sorted(allowed)}")
        text = (content or "").strip()
        if not text:
            raise ValueError("内容不能为空")
        path = locate_artifact(self.store.output_dir(job_id), safe)
        if not path.is_file():
            raise FileNotFoundError(safe)
        # 原子写：写一半崩溃/断电不会留下半截产物
        tmp = path.with_name(path.name + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
        if safe == "test-plan.md":
            # 方案导图随正文更新
            try:
                from qagent.exporters.mindmap import write_plan_xmind

                write_plan_xmind(path, self.store.output_dir(job_id) / "test-plan.xmind")
            except (OSError, ValueError) as exc:
                logger.warning("方案导图更新失败 job=%s: %s", job_id, exc)
        if safe == "test-requirements.md":
            # 需求导图随正文更新
            try:
                from qagent.exporters.mindmap import write_requirements_xmind

                write_requirements_xmind(
                    path, self.store.output_dir(job_id) / "test-requirements.xmind",
                )
            except (OSError, ValueError) as exc:
                logger.warning("需求导图更新失败 job=%s: %s", job_id, exc)
        self.store.refresh_artifacts(job_id)
        return self.get_job(job_id)
