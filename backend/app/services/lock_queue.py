"""过闸队号领域服务：SQLite 持久化的队号库。

职责：
1. 一次性迁移旧内存队列：已发队号、航次、船闸原样落库，不重排、不补发；
   无法识别/互相冲突的旧行进入隔离表，完整保留原始数据与原因，且不占用已发号。
2. 新申报发号：同一航次在同一船闸的重复申报幂等返回原回执，绝不在两套队列里各领一个号；
   新号在事务内按已发最大序号递增续发。
3. 回执核定 / 已发队号恢复清单：凭排班回执查到对应航次、船闸与航线，重启后仍可核定。
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import settings
from app.lock_queue_db import MIGRATION_DONE_KEY, get_conn, init_schema
from app.store import store

QUEUE_NO_PATTERN = re.compile(r"^LQ-(\d+)$")
RECEIPT_PREFIX = "LOCK"
QUEUE_PREFIX = "LQ"


class LockQueueService:
    # ── 初始化与迁移 ────────────────────────────────────────────────────

    def ensure_ready(self) -> None:
        """启动时调用：建表 + 自动迁移旧队列（迁移只生效一次）。"""
        init_schema()
        self.migrate_legacy()

    def migrate_legacy(self, legacy_path: Path | str | None = None) -> dict[str, Any]:
        """把旧内存队列导出文件迁移进 SQLite。

        - 已发队号、航次、船闸关联原样保留；
        - 缺字段、航次无法识别、队号/航次船闸键冲突的旧行进隔离表，不占号；
        - 通过 lock_queue_meta 标记保证重复执行不重复入库。
        """
        path = Path(legacy_path) if legacy_path is not None else settings.legacy_queue_path
        with get_conn() as conn:
            done = conn.execute(
                "SELECT meta_value FROM lock_queue_meta WHERE meta_key = ?",
                (MIGRATION_DONE_KEY,),
            ).fetchone()
            if done is not None:
                return {
                    "applied": False,
                    "message": "旧队列迁移此前已完成，本次跳过，未重复入库",
                    "legacy_file": str(path),
                    "migrated": 0,
                    "quarantined": 0,
                    "quarantine": self._quarantine_rows(conn),
                    "issued": self._issued_rows(conn),
                }

            payload = self._load_legacy(path)
            legacy_rows = payload.get("rows", []) if isinstance(payload, dict) else []
            source = f"legacy:{path.name}"

            migrated: list[dict[str, Any]] = []
            quarantined: list[dict[str, Any]] = []
            seen_queue_no: set[str] = set()
            seen_voyage_lock: set[tuple[int, str]] = set()

            conn.execute("BEGIN IMMEDIATE")
            try:
                for row in legacy_rows:
                    reasons = self._validate_legacy_row(row, seen_queue_no, seen_voyage_lock, conn)
                    if reasons:
                        quarantined.append(
                            self._insert_quarantine(conn, source, "；".join(reasons), row)
                        )
                        continue

                    queue_no = str(row["queue_no"]).strip()
                    voyage_id = int(row["voyage_id"])
                    lock_name = str(row["lock_name"]).strip()
                    entry = {
                        "queue_no": queue_no,
                        "receipt_no": str(row.get("receipt_no") or "").strip(),
                        "voyage_id": voyage_id,
                        "lock_name": lock_name,
                        "apply_time": str(row.get("apply_time") or "").strip(),
                        "issued_at": str(row.get("issued_at") or "").strip(),
                        "source": source,
                        "remark": str(row.get("remark") or "").strip(),
                    }
                    conn.execute(
                        """
                        INSERT INTO lock_queue
                            (queue_no, receipt_no, voyage_id, lock_name, apply_time,
                             issued_at, source, remark, migrated)
                        VALUES (:queue_no, :receipt_no, :voyage_id, :lock_name, :apply_time,
                                :issued_at, :source, :remark, 1)
                        """,
                        entry,
                    )
                    seen_queue_no.add(queue_no)
                    seen_voyage_lock.add((voyage_id, lock_name))
                    migrated.append(entry)

                conn.execute(
                    "INSERT INTO lock_queue_meta (meta_key, meta_value) VALUES (?, ?)",
                    (MIGRATION_DONE_KEY, datetime.now().isoformat(timespec="seconds")),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            issued = self._issued_rows(conn)
            quarantine_rows = self._quarantine_rows(conn)

        return {
            "applied": True,
            "message": f"旧队列迁移完成：{len(migrated)} 条已发号落库，{len(quarantined)} 条冲突旧行隔离",
            "legacy_file": str(path),
            "migrated": len(migrated),
            "quarantined": len(quarantined),
            "migrated_rows": migrated,
            "quarantine": quarantine_rows,
            "issued": issued,
        }

    def _load_legacy(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {"rows": []}
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            raise ValueError(f"旧队列文件 {path} 结构无法识别：缺少 rows 数组")
        return data

    def _validate_legacy_row(
        self,
        row: Any,
        seen_queue_no: set[str],
        seen_voyage_lock: set[tuple[int, str]],
        conn: sqlite3.Connection,
    ) -> list[str]:
        reasons: list[str] = []
        if not isinstance(row, dict):
            return ["旧行不是 JSON 对象，无法解析"]

        queue_no = str(row.get("queue_no") or "").strip()
        lock_name = str(row.get("lock_name") or "").strip()
        receipt_no = str(row.get("receipt_no") or "").strip()
        voyage_raw = row.get("voyage_id")

        if not queue_no:
            reasons.append("缺少已发队号 queue_no")
        elif not QUEUE_NO_PATTERN.match(queue_no):
            reasons.append(f"队号格式无法识别：{queue_no}")
        if not lock_name:
            reasons.append("缺少船闸名称 lock_name")
        if not receipt_no:
            reasons.append("缺少排班回执 receipt_no")

        voyage_id: int | None = None
        try:
            voyage_id = int(voyage_raw)
        except (TypeError, ValueError):
            reasons.append(f"航次标识无法识别：{voyage_raw!r}")

        if voyage_id is not None and store.find("voyage", voyage_id) is None:
            reasons.append(f"航次 {voyage_id} 在航次库中不存在，无法关联原航次")

        if queue_no:
            if queue_no in seen_queue_no:
                reasons.append(f"队号 {queue_no} 与本批另一条旧行重复，不能抢占已发出的号")
            else:
                dup = conn.execute(
                    "SELECT 1 FROM lock_queue WHERE queue_no = ?", (queue_no,)
                ).fetchone()
                if dup is not None:
                    reasons.append(f"队号 {queue_no} 已在队号库中发出，禁止重复占用")

        if voyage_id is not None and lock_name:
            key = (voyage_id, lock_name)
            if key in seen_voyage_lock:
                reasons.append("同一航次在同一船闸存在重复申报，只能保留最早一条")
            else:
                dup = conn.execute(
                    "SELECT 1 FROM lock_queue WHERE voyage_id = ? AND lock_name = ?",
                    (voyage_id, lock_name),
                ).fetchone()
                if dup is not None:
                    reasons.append("该航次在该船闸已取得队号，重复申报不得另领新号")

        if receipt_no:
            dup_receipt = conn.execute(
                "SELECT 1 FROM lock_queue WHERE receipt_no = ?", (receipt_no,)
            ).fetchone()
            if dup_receipt is not None:
                reasons.append(f"排班回执 {receipt_no} 已存在")

        return reasons

    def _insert_quarantine(
        self, conn: sqlite3.Connection, source: str, reason: str, row: Any
    ) -> dict[str, Any]:
        voyage_raw = row.get("voyage_id") if isinstance(row, dict) else None
        try:
            voyage_id = int(voyage_raw)
        except (TypeError, ValueError):
            voyage_id = None
        conn.execute(
            """
            INSERT INTO lock_queue_quarantine
                (source, reason, raw_payload, queue_no, voyage_id, lock_name, receipt_no)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                reason,
                json.dumps(row, ensure_ascii=False, sort_keys=True),
                str(row.get("queue_no") or "").strip() if isinstance(row, dict) else None,
                voyage_id,
                str(row.get("lock_name") or "").strip() if isinstance(row, dict) else None,
                str(row.get("receipt_no") or "").strip() if isinstance(row, dict) else None,
            ),
        )
        return {
            "source": source,
            "reason": reason,
            "raw_payload": row,
            "queue_no": str(row.get("queue_no") or "").strip() if isinstance(row, dict) else None,
            "voyage_id": voyage_id,
            "lock_name": str(row.get("lock_name") or "").strip() if isinstance(row, dict) else None,
            "receipt_no": str(row.get("receipt_no") or "").strip() if isinstance(row, dict) else None,
        }

    # ── 申报发号（幂等 + 事务续号） ────────────────────────────────────

    def declare(
        self,
        voyage_id: Any,
        lock_name: str,
        apply_time: str = "",
        remark: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """同一航次在同一船闸申报过闸。

        重送（含切换期间新旧两套队列并存时的重送）只返回原队号回执；
        新申请在 BEGIN IMMEDIATE 事务内取已发最大序号 +1 续发，隔离行不占号。
        """
        try:
            voyage_id = int(voyage_id)
        except (TypeError, ValueError):
            return None, f"航次标识无法识别：{voyage_id!r}"
        lock_name = str(lock_name or "").strip()
        if not lock_name:
            return None, "缺少船闸名称"
        if store.find("voyage", voyage_id) is None:
            return None, f"航次 {voyage_id} 不存在，不能申报过闸"

        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM lock_queue WHERE voyage_id = ? AND lock_name = ?",
                    (voyage_id, lock_name),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    entry = self._enrich(dict(existing))
                    entry["reused"] = True
                    return entry, "该航次在此船闸已取得队号，重复申报沿用原回执，未另发新号"

                queue_no = self._next_queue_no(conn)
                receipt_no = self._next_receipt_no(conn)
                issued_at = datetime.now().isoformat(timespec="seconds")
                conn.execute(
                    """
                    INSERT INTO lock_queue
                        (queue_no, receipt_no, voyage_id, lock_name, apply_time,
                         issued_at, source, remark, migrated)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        queue_no,
                        receipt_no,
                        voyage_id,
                        lock_name,
                        str(apply_time or "").strip(),
                        issued_at,
                        "declaration",
                        str(remark or "").strip(),
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM lock_queue WHERE queue_no = ?", (queue_no,)
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        entry = self._enrich(dict(row))
        entry["reused"] = False
        return entry, f"已发放队号 {queue_no}，排班回执 {receipt_no}"

    def _next_queue_no(self, conn: sqlite3.Connection) -> str:
        rows = conn.execute("SELECT queue_no FROM lock_queue").fetchall()
        max_seq = 0
        for row in rows:
            match = QUEUE_NO_PATTERN.match(row["queue_no"] or "")
            if match:
                max_seq = max(max_seq, int(match.group(1)))
        return f"{QUEUE_PREFIX}-{max_seq + 1:03d}"

    def _next_receipt_no(self, conn: sqlite3.Connection) -> str:
        rows = conn.execute("SELECT receipt_no FROM lock_queue").fetchall()
        max_seq = 0
        for row in rows:
            raw = str(row["receipt_no"] or "")
            if raw.startswith(f"{RECEIPT_PREFIX}-"):
                suffix = raw[len(RECEIPT_PREFIX) + 1:]
                if suffix.isdigit():
                    max_seq = max(max_seq, int(suffix))
        return f"{RECEIPT_PREFIX}-{max_seq + 1:04d}"

    # ── 回执核定与恢复清单 ─────────────────────────────────────────────

    def verify_receipt(self, receipt_no: str = "", queue_no: str = "") -> dict[str, Any] | None:
        """凭排班回执（或队号）核定：查到对应航次、船闸与航线，重启后仍可追溯。"""
        receipt_no = str(receipt_no or "").strip()
        queue_no = str(queue_no or "").strip()
        if not receipt_no and not queue_no:
            return None
        with get_conn() as conn:
            if receipt_no:
                row = conn.execute(
                    "SELECT * FROM lock_queue WHERE receipt_no = ?", (receipt_no,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM lock_queue WHERE queue_no = ?", (queue_no,)
                ).fetchone()
            if row is None:
                return None
            return self._enrich(dict(row))

    def recovery_list(self, lock_name: str | None = None) -> dict[str, Any]:
        """已发布队号恢复清单：每条都能追到原航次和对应船闸，区分迁移号与新发号。"""
        with get_conn() as conn:
            if lock_name:
                rows = conn.execute(
                    "SELECT * FROM lock_queue WHERE lock_name = ? ORDER BY id", (lock_name,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM lock_queue ORDER BY id").fetchall()
            items = [self._enrich(dict(row)) for row in rows]
        return {
            "total": len(items),
            "migrated": sum(1 for item in items if item["migrated"]),
            "newly_issued": sum(1 for item in items if not item["migrated"]),
            "items": items,
        }

    def list_quarantine(self) -> list[dict[str, Any]]:
        """隔离记录查询：无法识别的旧行全部可回查。"""
        with get_conn() as conn:
            return self._quarantine_rows(conn)

    def next_sequence_preview(self) -> dict[str, Any]:
        with get_conn() as conn:
            return {
                "next_queue_no": self._next_queue_no(conn),
                "next_receipt_no": self._next_receipt_no(conn),
            }

    # ── 内部辅助 ───────────────────────────────────────────────────────

    def _enrich(self, entry: dict[str, Any]) -> dict[str, Any]:
        """关联内存航次/船舶/航线库，补全可追溯信息。"""
        voyage = store.find("voyage", entry["voyage_id"])
        entry["migrated"] = bool(entry.get("migrated"))
        entry["reused"] = False
        if voyage is None:
            entry["voyage"] = None
            entry["vessel"] = None
            entry["route"] = None
            return entry
        vessel = store.find("vessel", voyage.get("vessel_id")) if voyage.get("vessel_id") else None
        route = store.find("route", voyage.get("route_id")) if voyage.get("route_id") else None
        entry["voyage"] = {
            "id": voyage.get("id"),
            "航次编号": voyage.get("航次编号"),
            "计划开航": voyage.get("计划开航"),
            "预计到达": voyage.get("预计到达"),
        }
        entry["vessel"] = (
            {"id": vessel.get("id"), "船名": vessel.get("船名")} if vessel else None
        )
        entry["route"] = (
            {
                "id": route.get("id"),
                "起点港": route.get("起点港"),
                "终点港": route.get("终点港"),
                "航程公里": route.get("航程公里"),
            }
            if route
            else None
        )
        return entry

    def _issued_rows(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        return [dict(row) for row in conn.execute("SELECT * FROM lock_queue ORDER BY id")]

    def _quarantine_rows(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        items = [dict(row) for row in conn.execute(
            "SELECT * FROM lock_queue_quarantine ORDER BY id"
        )]
        for item in items:
            try:
                item["raw_payload"] = json.loads(item["raw_payload"])
            except (TypeError, json.JSONDecodeError):
                pass
        return items


lock_queue_service = LockQueueService()
