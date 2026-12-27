"""每个任务一份目录，避免多人互相覆盖。

状态存储约定：
- meta.json 只通过 save_meta/update 写入，写法为 tmp + os.replace 原子替换；
- 所有 读→改→写 必须走 update()（内部持 per-job RLock），防止并发覆盖丢字段；
- 运行日志写 logs.txt（append-only），meta 不再随日志重写；
- meta 内存缓存（_meta_cache）作为运行期读来源，list_jobs 不再逐个解析 JSON。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("qagent.server.jobs")

STATUSES = ("uploaded", "running", "ready", "revising", "failed", "cancelled")
RESUME_FROM_MATRIX = (
    "test-requirements.md",
    "test-plan.md",
    "risk.md",
    "coverage-matrix.md",
)
ARTIFACT_NAMES = {
    "test-requirements.md": "test_requirements",
    "test-requirements.xmind": "test_requirements_xmind",
    "test-plan.md": "test_plan",
    "risk.md": "risk",
    "coverage-matrix.md": "coverage_matrix",
    "testcases.md": "testcases",
    "qa-review.md": "qa_review",
    "testcases.xlsx": "xlsx",
}
_SAFE_ID = re.compile(r"^[a-zA-Z0-9_-]{8,40}$")


def locate_artifact(out_dir: Path, name: str) -> Path:
    """产物定位：中间产物 .qagent/ 优先，顶层兜底（兼容历史布局与交付物）。"""
    candidate = out_dir / ".qagent" / name
    return candidate if candidate.is_file() else out_dir / name

LOG_TAIL_LINES = 200    # 内存与 API 展示保留的日志条数
LOG_FILE_TRIM_AT = 400  # logs.txt 超过该行数时裁剪回 LOG_TAIL_LINES


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class JobMeta:
    id: str
    status: str = "uploaded"
    owner: str = "anonymous"
    created_at: str = ""
    updated_at: str = ""
    from_step: str = "requirements"
    # logs 仅用于兼容旧数据（无 logs.txt 的任务首次读取时迁移），
    # 新日志一律写 logs.txt，不再随每条日志重写 meta。
    logs: list[str] = field(default_factory=list)
    error: list[str] | None = None
    case_count: int | None = None
    artifacts: dict[str, str] = field(default_factory=dict)
    title: str = ""
    feishu_chat_id: str | None = None
    feishu_user_id: str | None = None
    cancel_requested: bool = False
    current_step: str = ""
    awaiting_scope: bool = False
    # 只读分享凭证（POST /api/jobs/{id}/share 生成，DELETE 撤销）
    share_token: str | None = None

    def to_public(self) -> dict[str, Any]:
        data = asdict(self)
        data["logs"] = self.logs[-80:]
        return data


class JobStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._meta_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._meta_cache: dict[str, JobMeta] = {}
        # job_id -> (最近日志 deque, logs.txt 行数)
        self._log_state: dict[str, tuple[deque, int]] = {}
        # job_id -> (文件大小, mtime_ns, 已消费字节游标, 解析后的对话行)：
        # SSE 每秒读对话，未变化时命中缓存；变化时只解析新增字节（增量），
        # 不再随会话增长整文件重解析
        self._chat_cache: dict[str, tuple[int, int, int, list[dict]]] = {}

    def job_lock(self, job_id: str) -> threading.Lock:
        with self._locks_guard:
            if job_id not in self._locks:
                self._locks[job_id] = threading.Lock()
            return self._locks[job_id]

    def _meta_lock(self, job_id: str) -> threading.RLock:
        with self._locks_guard:
            if job_id not in self._meta_locks:
                self._meta_locks[job_id] = threading.RLock()
            return self._meta_locks[job_id]

    def job_dir(self, job_id: str) -> Path:
        if not _SAFE_ID.match(job_id):
            raise ValueError("无效任务 ID")
        path = (self.root / job_id).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            raise ValueError("无效任务路径")
        return path

    def input_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "input"

    def output_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "output"

    def meta_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "meta.json"

    def logs_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "logs.txt"

    def chat_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "chat.jsonl"

    def create(self, owner: str = "anonymous", title: str = "") -> JobMeta:
        job_id = uuid.uuid4().hex[:16]
        directory = self.root / job_id
        (directory / "input").mkdir(parents=True)
        (directory / "output").mkdir(parents=True)
        meta = JobMeta(
            id=job_id,
            owner=owner,
            created_at=utc_now(),
            updated_at=utc_now(),
            title=title or "未命名任务",
        )
        self.save_meta(meta)
        return meta

    def save_meta(self, meta: JobMeta) -> None:
        meta.updated_at = utc_now()
        with self._meta_lock(meta.id):
            self._save_locked(meta)

    def update(self, job_id: str, mutator: Callable[[JobMeta], None]) -> JobMeta:
        """持锁完成 读→改→写，返回更新后的副本。"""
        with self._meta_lock(job_id):
            meta = self._load_locked(job_id)
            mutator(meta)
            meta.updated_at = utc_now()
            self._save_locked(meta)
            return copy.deepcopy(meta)

    def _save_locked(self, meta: JobMeta) -> None:
        path = self.meta_path(meta.id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps(asdict(meta), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        self._meta_cache[meta.id] = copy.deepcopy(meta)

    def load(self, job_id: str) -> JobMeta:
        with self._meta_lock(job_id):
            return self._load_locked(job_id)

    def _load_locked(self, job_id: str) -> JobMeta:
        cached = self._meta_cache.get(job_id)
        if cached is not None:
            return copy.deepcopy(cached)
        path = self.meta_path(job_id)
        if not path.is_file():
            raise FileNotFoundError(f"任务不存在: {job_id}")
        data: dict = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            # 断电/磁盘满导致的半写 meta：隔离坏文件并重建最小 meta，
            # 保证任务在列表中可见、可删除，而不是整库扫描时被静默跳过
            backup = path.with_name(path.name + ".corrupt")
            try:
                os.replace(path, backup)
                logger.warning("meta.json 损坏已隔离: %s -> %s (%s)", path, backup, exc)
            except OSError:
                logger.warning("meta.json 损坏且隔离失败: %s (%s)", path, exc)
            data = {
                "id": job_id,
                "status": "failed",
                "error": [f"meta.json 损坏（{exc}），原始文件已隔离为 {backup.name}"],
            }
        data.setdefault("id", job_id)
        if not data.get("created_at"):
            data["created_at"] = utc_now()
        allowed = {item.name for item in fields(JobMeta)}
        meta = JobMeta(**{key: value for key, value in data.items() if key in allowed})
        if meta.status not in STATUSES:
            meta.status = "failed"
        self._meta_cache[job_id] = copy.deepcopy(meta)
        return meta

    def delete(self, job_id: str) -> None:
        # 持 job_lock 删除：与 start_run 的"标记 running → 提交流水线"串行化，
        # 避免删掉目录后流水线线程又把产物写回去
        lock = self.job_lock(job_id)
        with lock:
            meta = self.load(job_id)
            if meta.status in {"running", "revising"}:
                raise RuntimeError("任务执行中，无法删除")
            directory = self.job_dir(job_id)
            index_path = self.root / "feishu-chats.json"
            if index_path.is_file():
                try:
                    mapping = json.loads(index_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    mapping = {}
                changed = False
                for chat_id, bound in list(mapping.items()):
                    if bound == job_id:
                        mapping.pop(chat_id, None)
                        changed = True
                if changed:
                    index_path.write_text(
                        json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8",
                    )
            shutil.rmtree(directory, ignore_errors=False)
            with self._locks_guard:
                self._locks.pop(job_id, None)
                self._meta_locks.pop(job_id, None)
                self._meta_cache.pop(job_id, None)
                self._log_state.pop(job_id, None)
                self._chat_cache.pop(job_id, None)

    def list_jobs(self, owner: str | None = None) -> list[JobMeta]:
        # 只做目录级扫描发现新任务，meta 读取走内存缓存
        for path in self.root.glob("*/meta.json"):
            job_id = path.parent.name
            if job_id in self._meta_cache:
                continue
            try:
                self.load(job_id)
            except (OSError, TypeError, ValueError, json.JSONDecodeError):
                logger.warning("meta.json 读取失败，任务已跳过: %s", path)
        jobs = [
            meta for job_id, meta in self._meta_cache.items()
            if (self.root / job_id).is_dir()
        ]
        jobs.sort(key=lambda m: (m.created_at, m.id), reverse=True)
        if owner:
            jobs = [m for m in jobs if m.owner == owner]
        return [copy.deepcopy(m) for m in jobs]

    def _log_tail(self, job_id: str) -> tuple[deque, int]:
        """惰性加载日志状态；需已持 _meta_lock。"""
        state = self._log_state.get(job_id)
        if state is None:
            path = self.logs_path(job_id)
            if path.exists():
                lines = [
                    line for line in
                    path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                ]
            else:
                # 兼容旧版：日志内嵌在 meta.logs 里
                lines = list(self._load_locked(job_id).logs)
            state = (
                deque(lines[-LOG_TAIL_LINES:], maxlen=LOG_TAIL_LINES),
                len(lines),
            )
            self._log_state[job_id] = state
        return state

    def append_log(self, job_id: str, message: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {message}"
        with self._meta_lock(job_id):
            lines, count = self._log_tail(job_id)
            path = self.logs_path(job_id)
            if not path.exists():
                # 首次写文件时迁移旧 meta 内嵌日志
                path.write_text("".join(f"{item}\n" for item in lines), encoding="utf-8")
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
            lines.append(line)
            count += 1
            if count > LOG_FILE_TRIM_AT:
                keep = list(lines)
                path.write_text("".join(f"{item}\n" for item in keep), encoding="utf-8")
                count = len(keep)
            self._log_state[job_id] = (lines, count)

    def recent_logs(self, job_id: str, limit: int = 80) -> list[str]:
        with self._meta_lock(job_id):
            lines, _ = self._log_tail(job_id)
        return list(lines)[-limit:]

    def clear_logs(self, job_id: str) -> None:
        with self._meta_lock(job_id):
            self.logs_path(job_id).write_text("", encoding="utf-8")
            self._log_state[job_id] = (deque(maxlen=LOG_TAIL_LINES), 0)

    def refresh_artifacts(self, job_id: str) -> dict[str, str]:
        out = self.output_dir(job_id)
        found: dict[str, str] = {}
        for filename, key in ARTIFACT_NAMES.items():
            if locate_artifact(out, filename).is_file():
                found[key] = filename
        self.update(job_id, lambda m: setattr(m, "artifacts", found))
        return found

    def save_upload(self, job_id: str, filename: str, data: bytes) -> Path:
        safe = Path(filename).name
        if not safe or safe.startswith("."):
            raise ValueError("非法文件名")
        dest = self.input_dir(job_id) / safe
        dest.write_bytes(data)

        def _title(meta: JobMeta) -> None:
            if meta.title in ("", "未命名任务"):
                meta.title = safe

        self.update(job_id, _title)
        return dest

    def append_chat(self, job_id: str, role: str, content: str) -> None:
        line = json.dumps(
            {"ts": utc_now(), "role": role, "content": content},
            ensure_ascii=False,
        )
        path = self.chat_path(job_id)
        with path.open("a", encoding="utf-8") as handle:
            # 崩溃残留的半截行（无换行结尾）会让下一条消息粘在同一物理行上
            # 而被解析器整行丢弃：追加前补换行，保证每条消息独占一行
            try:
                size = path.stat().st_size
                if size:
                    with path.open("rb") as probe:
                        probe.seek(size - 1)
                        if probe.read(1) != b"\n":
                            handle.write("\n")
            except OSError:
                pass
            handle.write(line + "\n")
        self._chat_cache.pop(job_id, None)  # 写后失效，下次读取按新 stat 重建

    def load_chat(self, job_id: str, limit: int = 40) -> list[dict[str, str]]:
        path = self.chat_path(job_id)
        if not path.is_file():
            return []
        stat = path.stat()
        cached = self._chat_cache.get(job_id)
        if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
            return cached[3][-limit:]
        rows: list[dict[str, str]] = []
        if cached and stat.st_size >= cached[2]:
            # 增量：只解析上次消费游标之后的新增字节（按最后完整行截断），
            # 游标不越过半截行，写一半的行等下次 mtime 变化再补
            offset = cached[2]
            rows = list(cached[3])
            with path.open("rb") as handle:
                handle.seek(offset)
                new_bytes = handle.read()
            cut = new_bytes.rfind(b"\n")
            if cut >= 0:
                for line in new_bytes[:cut].split(b"\n"):
                    if not line.strip():
                        continue
                    try:
                        rows.append(json.loads(line.decode("utf-8", errors="replace")))
                    except json.JSONDecodeError:
                        continue  # 半截写入的坏行直接跳过，不让单行损坏拖垮整个会话
                offset += cut + 1
            self._chat_cache[job_id] = (stat.st_size, stat.st_mtime_ns, offset, rows)
            return rows[-limit:]
        # 首读或文件被截断/重写：全量解析
        text = path.read_bytes()
        cut = text.rfind(b"\n")
        consumed = text[: cut + 1] if cut >= 0 else b""
        for line in consumed.split(b"\n"):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line.decode("utf-8", errors="replace")))
            except json.JSONDecodeError:
                continue
        self._chat_cache[job_id] = (stat.st_size, stat.st_mtime_ns, len(consumed), rows)
        return rows[-limit:]

    def bind_feishu(self, job_id: str, chat_id: str, user_id: str | None) -> None:
        def _bind(meta: JobMeta) -> None:
            meta.feishu_chat_id = chat_id
            meta.feishu_user_id = user_id

        self.update(job_id, _bind)
        index_path = self.root / "feishu-chats.json"
        mapping: dict[str, str] = {}
        if index_path.is_file():
            try:
                mapping = json.loads(index_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                mapping = {}
        mapping[chat_id] = job_id
        index_path.write_text(
            json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8",
        )

    def job_for_feishu_chat(self, chat_id: str) -> str | None:
        index_path = self.root / "feishu-chats.json"
        if not index_path.is_file():
            return None
        try:
            mapping = json.loads(index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        return mapping.get(chat_id)

    def can_resume_from_matrix(self, job_id: str) -> bool:
        out = self.output_dir(job_id)
        return all((out / name).is_file() for name in RESUME_FROM_MATRIX)

    def prune(
        self, before: datetime, *, dry_run: bool = False,
    ) -> tuple[list[str], int]:
        """清理 created_at 早于 before 的终态任务，返回 (被删 id, 释放字节数)。

        running/revising 一律跳过；dry_run 只统计不动盘。
        data/jobs 会随上传原件与二进制产物无限增长，运维侧定期执行
        `qagent jobs prune --before 30d --yes` 控制体积。
        """
        removed: list[str] = []
        freed = 0
        for meta in self.list_jobs():
            if meta.status in {"running", "revising"}:
                continue
            try:
                created = datetime.fromisoformat(meta.created_at)
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created >= before:
                continue
            try:
                job_dir = self.job_dir(meta.id)
                size = sum(
                    p.stat().st_size for p in job_dir.rglob("*") if p.is_file()
                )
                if not dry_run:
                    self.delete(meta.id)
            except (RuntimeError, FileNotFoundError, OSError):
                continue
            removed.append(meta.id)
            freed += size
        return removed, freed

    def mark_stale_on_startup(self) -> int:
        """服务重启后把遗留的 running/revising 任务标记为中断（可从产物续跑）。

        不自动续跑，避免重启循环里反复消耗 LLM 调用。
        """
        count = 0
        for meta in self.list_jobs():
            if meta.status not in {"running", "revising"}:
                continue

            def _stale(m: JobMeta) -> None:
                m.status = "failed"
                m.error = ["服务重启导致任务中断，可用「从矩阵续跑」或 from=auto 继续"]
                m.cancel_requested = False

            self.update(meta.id, _stale)
            self.append_log(meta.id, "服务重启，任务中断")
            count += 1
        return count


def default_jobs_root() -> Path:
    env = os.environ.get("QAGENT_JOBS_DIR")
    if env:
        return Path(env)
    return Path.cwd() / "data" / "jobs"
