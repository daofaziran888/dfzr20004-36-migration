#!/usr/bin/env python3
"""过闸队号 SQLite 库端到端验收脚本。

完整复现切换场景（脚本自带临时库，不污染 backend/data）：
1. 首次启动：迁移旧队列——保留两个已发队号（LQ-001/LQ-002），冲突旧行进隔离；
2. 数据库部署切换时重发同一航次同一船闸的申报（含并发重送），不得各领一个号；
3. 下一艘船申请领号，按已发最大序号续发 LQ-003；
4. 停服并重启进程，核对已发号、隔离记录与续发结果在重启后仍然一致；
5. 凭排班回执核定航线，可追到原航次和对应船闸。

用法：backend/.venv/bin/python scripts/e2e_lock_queue.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

BACKEND_ROOT = Path(__file__).resolve().parent.parent
LEGACY_FILE = BACKEND_ROOT / "data" / "legacy_lock_queue.json"
UVICORN = str(BACKEND_ROOT / ".venv" / "bin" / "uvicorn")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServiceProcess:
    def __init__(self, db_path: Path, port: int) -> None:
        self.db_path = db_path
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.base_url = f"http://127.0.0.1:{port}"

    def start(self) -> None:
        env = {
            **os.environ,
            "LOCK_QUEUE_DB": str(self.db_path),
            "LOCK_QUEUE_LEGACY": str(LEGACY_FILE),
        }
        self.proc = subprocess.Popen(
            [UVICORN, "app.main:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=BACKEND_ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.proc.poll() is not None:
                output = self.proc.stdout.read() if self.proc.stdout else ""
                raise RuntimeError(f"服务启动失败：\n{output}")
            try:
                resp = httpx.get(f"{self.base_url}/api/health", timeout=1)
                if resp.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.3)
        raise RuntimeError("服务健康检查超时")

    def stop(self) -> None:
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.proc = None


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.step = 0

    def check(self, label: str, condition: bool, detail: object = None) -> None:
        self.step += 1
        mark = "PASS" if condition else "FAIL"
        print(f"[{self.step:02d}] {mark}  {label}" + ("" if detail is None else f"  -> {detail}"))
        if not condition:
            self.failures.append(f"{label}（{detail}）")

    def section(self, title: str) -> None:
        print(f"\n===== {title} =====")


def main() -> int:
    work_dir = Path(tempfile.mkdtemp(prefix="lock_queue_e2e_"))
    db_path = work_dir / "lock_queue.sqlite3"
    port = _free_port()
    service = ServiceProcess(db_path, port)
    checker = Checker()
    http = httpx.Client(base_url=service.base_url, timeout=10)

    try:
        # ── 阶段一：首次启动，旧队列迁移 ──────────────────────────────
        checker.section("阶段一：首次启动，迁移旧内存队列")
        service.start()
        health = http.get("/api/health").json()
        checker.check("健康检查返回队号库路径", health["ok"] and str(db_path) == health["lock_queue_db"])

        status = http.get("/api/lock-queue/migration/status").json()
        # 迁移在服务启动（lifespan）时已自动完成，状态接口本次调用只做幂等确认
        checker.check("启动时已自动迁移，本次调用幂等跳过",
                      status["migration_already_applied"] is True
                      and status["applied_this_call"] is False, status["message"])
        checker.check("迁移落库 2 个已发队号", status["total_issued"] == 2, status["total_issued"])
        checker.check("冲突旧行隔离 1 条", status["total_quarantined"] == 1, status["total_quarantined"])

        recovery = http.get("/api/lock-queue/recovery").json()
        items = {item["queue_no"]: item for item in recovery["items"]}
        checker.check("已发号恰好为 LQ-001、LQ-002", set(items) == {"LQ-001", "LQ-002"}, sorted(items))
        checker.check(
            "LQ-001 关联航次1/三峡船闸不变",
            items["LQ-001"]["voyage_id"] == 1 and items["LQ-001"]["lock_name"] == "三峡船闸"
            and items["LQ-001"]["receipt_no"] == "LOCK-0001" and items["LQ-001"]["migrated"] is True,
        )
        checker.check(
            "LQ-002 关联航次2/葛洲坝船闸不变",
            items["LQ-002"]["voyage_id"] == 2 and items["LQ-002"]["lock_name"] == "葛洲坝船闸"
            and items["LQ-002"]["receipt_no"] == "LOCK-0002",
        )

        quarantine = http.get("/api/lock-queue/quarantine").json()
        bad = quarantine["items"][0]
        checker.check(
            "隔离行保留撞号 LQ-002 且原始 JSON 可回查",
            bad["queue_no"] == "LQ-002" and bad["raw_payload"]["receipt_no"] == "LOCK-0002-DUP"
            and bad["raw_payload"]["voyage_id"] == 99 and bool(bad["reason"]),
            bad["reason"],
        )
        checker.check(
            "隔离回执未抢占已发号表",
            all(item["receipt_no"] != "LOCK-0002-DUP" for item in recovery["items"]),
        )

        # ── 阶段二：切换时重送申报（含并发），不得另领号 ─────────────
        checker.section("阶段二：切换期间同一申报重送（含并发）")
        payload = {"voyage_id": 1, "lock_name": "三峡船闸", "apply_time": "2026-11-02"}
        results: list[dict] = []
        errors: list[Exception] = []

        def send() -> None:
            try:
                results.append(http.post("/api/lock-queue/declare", json=payload).json())
            except Exception as exc:  # noqa: BLE001 - 验收脚本需记录线程异常
                errors.append(exc)

        threads = [threading.Thread(target=send) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        checker.check("并发重送两个请求都成功", not errors and len(results) == 2, errors)
        checker.check(
            "两次重送均沿用原号 LQ-001，未各领一号",
            all(r["entry"]["queue_no"] == "LQ-001" and r["entry"]["reused"] is True for r in results)
            and len({r["entry"]["receipt_no"] for r in results}) == 1,
            [r["entry"]["queue_no"] for r in results],
        )
        checker.check(
            "重送后已发号总数仍为 2",
            http.get("/api/lock-queue/recovery").json()["total"] == 2,
        )

        # 无法识别的航次（隔离行里的航次99）现在申报，必须被拒绝且不发号
        rejected = http.post("/api/lock-queue/declare", json={"voyage_id": 99, "lock_name": "葛洲坝船闸"})
        checker.check("无法识别航次的申报被拒绝且不发号", rejected.status_code == 400
                      and http.get("/api/lock-queue/recovery").json()["total"] == 2)

        # ── 阶段三：下一艘船领号，续发 LQ-003 ───────────────────────
        checker.section("阶段三：下一艘申请领号")
        issued = http.post("/api/lock-queue/declare", json={
            "voyage_id": 3, "lock_name": "江阴船闸", "apply_time": "2026-11-09",
            "remark": "淮河先锋过江阴闸",
        }).json()
        checker.check(
            "续发号为 LQ-003 / LOCK-0003",
            issued["entry"]["queue_no"] == "LQ-003"
            and issued["entry"]["receipt_no"] == "LOCK-0003"
            and issued["entry"]["reused"] is False,
            issued["entry"]["queue_no"],
        )
        preview = http.get("/api/lock-queue/next-sequence").json()
        checker.check("后续序号预览推进到 LQ-004", preview["next_queue_no"] == "LQ-004", preview)

        verified = http.get("/api/lock-queue/receipt/verify",
                            params={"receipt_no": "LOCK-0003"}).json()["entry"]
        checker.check(
            "凭回执 LOCK-0003 核定到航次3、江阴船闸与航线",
            verified["voyage_id"] == 3 and verified["lock_name"] == "江阴船闸"
            and verified["voyage"]["航次编号"] == "VOYA-2026-003"
            and verified["route"]["起点港"] == "南京龙潭港",
        )

        # ── 阶段四：停服重启，核对持久化结果 ─────────────────────────
        checker.section("阶段四：重启服务，核对持久化")
        service.stop()
        checker.check("SQLite 库文件已落盘", db_path.exists() and db_path.stat().st_size > 0, str(db_path))
        service.start()

        status2 = http.get("/api/lock-queue/migration/status").json()
        checker.check("重启后迁移被跳过、不重复入库",
                      status2["applied_this_call"] is False and status2["migrated_count"] == 0)

        recovery2 = http.get("/api/lock-queue/recovery").json()
        order = [item["queue_no"] for item in recovery2["items"]]
        checker.check("重启后已发号顺序不变 LQ-001/002/003", order == ["LQ-001", "LQ-002", "LQ-003"], order)
        checker.check(
            "迁移号与新发号分类正确",
            recovery2["migrated"] == 2 and recovery2["newly_issued"] == 1,
            (recovery2["migrated"], recovery2["newly_issued"]),
        )

        quarantine2 = http.get("/api/lock-queue/quarantine").json()
        checker.check("重启后隔离记录仍可回查",
                      quarantine2["total"] == 1
                      and quarantine2["items"][0]["raw_payload"]["receipt_no"] == "LOCK-0002-DUP")

        resend = http.post("/api/lock-queue/declare",
                           json={"voyage_id": 3, "lock_name": "江阴船闸"}).json()
        checker.check("重启后重送航次3仍沿用 LQ-003",
                      resend["entry"]["queue_no"] == "LQ-003" and resend["entry"]["reused"] is True)

        old_receipt = http.get("/api/lock-queue/receipt/verify",
                               params={"receipt_no": "LOCK-0001"}).json()["entry"]
        checker.check(
            "重启后凭旧回执 LOCK-0001 仍可核定原航次与船闸",
            old_receipt["queue_no"] == "LQ-001" and old_receipt["voyage_id"] == 1
            and old_receipt["lock_name"] == "三峡船闸"
            and old_receipt["voyage"]["航次编号"] == "VOYA-2026-001"
            and old_receipt["vessel"]["船名"] == "长江之星01号",
        )
    finally:
        service.stop()

    print("\n========================================")
    if checker.failures:
        print(f"验收未通过：{len(checker.failures)} 项失败")
        for failure in checker.failures:
            print(f"  - {failure}")
        print(f"临时库保留备查：{work_dir}")
        return 1
    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"全部 {checker.step} 项验收通过，临时库已清理：{work_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
