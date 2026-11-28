"""过闸队号 SQLite 库测试：迁移、隔离、幂等发号、重启恢复与回执核定。

覆盖验收要点：
- 两条已发队号迁移后队号/航次/船闸关联不变；
- 冲突旧行进隔离、可回查、不占已发号；
- 切换期间同一申报重送不重复发号；
- 下一艘申请按已发最大序号续发；
- 模拟重启后数据仍在，凭回执可核定到航次、船闸与航线。
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.config import settings
from app.lock_queue_db import init_schema
from app.main import app
from app.services.lock_queue import lock_queue_service

client = TestClient(app)


def _reset_database() -> None:
    """删掉测试库文件后重新走一遍真实启动流程（建表 + 旧队列迁移）。"""
    _reset_empty_database()
    lock_queue_service.migrate_legacy()


def _reset_empty_database() -> None:
    """删掉测试库文件并只建空表，迁移留给后续首个调用触发。"""
    db_path = settings.lock_queue_db_path
    for suffix in ("", "-wal", "-shm"):
        path = db_path.with_name(db_path.name + suffix) if suffix else db_path
        path.unlink(missing_ok=True)
    init_schema()


def test_migration_keeps_issued_numbers_and_quarantines_conflict():
    # 空库：让状态接口首次调用触发迁移，模拟服务启动切换
    _reset_empty_database()

    resp = client.get("/api/lock-queue/migration/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["applied_this_call"] is True
    assert data["migrated_count"] == 2
    assert data["quarantined_count"] == 1

    # 已发队号、航次、船闸关联原样保留
    recovery = client.get("/api/lock-queue/recovery").json()
    assert recovery["total"] == 2
    assert recovery["migrated"] == 2
    by_no = {item["queue_no"]: item for item in recovery["items"]}
    assert set(by_no) == {"LQ-001", "LQ-002"}
    assert by_no["LQ-001"]["voyage_id"] == 1
    assert by_no["LQ-001"]["lock_name"] == "三峡船闸"
    assert by_no["LQ-001"]["receipt_no"] == "LOCK-0001"
    assert by_no["LQ-002"]["voyage_id"] == 2
    assert by_no["LQ-002"]["lock_name"] == "葛洲坝船闸"

    # 冲突旧行隔离：原因可回查，原始数据完整留存
    quarantine = client.get("/api/lock-queue/quarantine").json()
    assert quarantine["total"] == 1
    bad = quarantine["items"][0]
    assert bad["queue_no"] == "LQ-002"
    assert "重复" in bad["reason"] or "已" in bad["reason"]
    raw = bad["raw_payload"]
    assert raw["receipt_no"] == "LOCK-0002-DUP"
    assert raw["voyage_id"] == 99

    # 隔离行没有进入已发号表，也没有抢占 LQ-002
    assert all(item["receipt_no"] != "LOCK-0002-DUP" for item in recovery["items"])


def test_migration_is_idempotent_and_does_not_reimport():
    _reset_database()
    report = lock_queue_service.migrate_legacy()
    assert report["applied"] is False
    assert report["migrated"] == 0    # 再次触发迁移：跳过，不重复入库
    second = client.get("/api/lock-queue/migration/status").json()
    assert second["applied_this_call"] is False
    assert client.get("/api/lock-queue/recovery").json()["total"] == 2


def test_duplicated_declaration_returns_same_receipt():
    _reset_database()

    payload = {
        "voyage_id": 1,
        "lock_name": "三峡船闸",
        "apply_time": "2026-11-02",
        "remark": "切换期间重送的同一份申报",
    }
    first = client.post("/api/lock-queue/declare", json=payload).json()
    second = client.post("/api/lock-queue/declare", json=payload).json()

    # 重送沿用迁移时已发出的 LQ-001，绝不另发新号
    assert first["entry"]["reused"] is True
    assert first["entry"]["queue_no"] == "LQ-001"
    assert first["entry"]["receipt_no"] == "LOCK-0001"
    assert second["entry"]["queue_no"] == first["entry"]["queue_no"]
    assert second["entry"]["receipt_no"] == first["entry"]["receipt_no"]
    assert client.get("/api/lock-queue/recovery").json()["total"] == 2


def test_next_vessel_gets_continuation_number_and_persists_across_restart():
    _reset_database()

    # 下一艘船（航次3，江阴船闸）领号：续 LQ-002 之后发 LQ-003，隔离行不占号
    resp = client.post("/api/lock-queue/declare", json={
        "voyage_id": 3,
        "lock_name": "江阴船闸",
        "apply_time": "2026-11-09",
        "remark": "淮河先锋过江阴闸",
    })
    assert resp.status_code == 200
    issued = resp.json()
    assert issued["entry"]["queue_no"] == "LQ-003"
    assert issued["entry"]["receipt_no"] == "LOCK-0003"
    assert issued["entry"]["reused"] is False

    # 模拟重启：丢掉内存中的服务对象，重新建库连接并跑启动迁移
    from app import lock_queue_db

    fresh_conn = lock_queue_db.connect()
    try:
        rows = fresh_conn.execute(
            "SELECT queue_no, receipt_no, voyage_id, lock_name FROM lock_queue ORDER BY id"
        ).fetchall()
    finally:
        fresh_conn.close()
    assert [row["queue_no"] for row in rows] == ["LQ-001", "LQ-002", "LQ-003"]

    # 重启后再触发启动流程，迁移被跳过，已发号不变化
    lock_queue_service.ensure_ready()
    recovery = client.get("/api/lock-queue/recovery").json()
    assert recovery["total"] == 3
    assert recovery["migrated"] == 2
    assert recovery["newly_issued"] == 1

    # 重启后航次3再重送，仍是 LQ-003
    resend = client.post("/api/lock-queue/declare", json={
        "voyage_id": 3, "lock_name": "江阴船闸"
    }).json()
    assert resend["entry"]["queue_no"] == "LQ-003"
    assert resend["entry"]["reused"] is True


def test_receipt_verification_traces_voyage_lock_and_route():
    _reset_database()

    # 凭排班回执核定
    verified = client.get(
        "/api/lock-queue/receipt/verify", params={"receipt_no": "LOCK-0001"}
    ).json()
    entry = verified["entry"]
    assert entry["queue_no"] == "LQ-001"
    assert entry["voyage_id"] == 1
    assert entry["lock_name"] == "三峡船闸"
    assert entry["voyage"]["航次编号"] == "VOYA-2026-001"
    assert entry["vessel"]["船名"] == "长江之星01号"
    assert entry["route"]["起点港"] == "重庆朝天门"
    assert entry["route"]["终点港"] == "武汉阳逻港"

    # 凭队号也能核定
    by_queue = client.get(
        "/api/lock-queue/receipt/verify", params={"queue_no": "LQ-002"}
    ).json()
    assert by_queue["entry"]["receipt_no"] == "LOCK-0002"
    assert by_queue["entry"]["voyage"]["航次编号"] == "VOYA-2026-002"

    # 查不到时 404
    missing = client.get(
        "/api/lock-queue/receipt/verify", params={"receipt_no": "LOCK-9999"}
    )
    assert missing.status_code == 404


def test_unknown_voyage_declaration_is_rejected():
    _reset_database()
    resp = client.post("/api/lock-queue/declare", json={
        "voyage_id": 99, "lock_name": "葛洲坝船闸"
    })
    assert resp.status_code == 400
    # 被拒申请不得产生队号
    assert client.get("/api/lock-queue/recovery").json()["total"] == 2


def test_startup_lifespan_runs_migration_automatically():
    # 空库启动应用：lifespan 自动建库并迁移，无需手工调用
    _reset_empty_database()
    with TestClient(app) as started:
        recovery = started.get("/api/lock-queue/recovery").json()
        assert recovery["total"] == 2
        assert recovery["migrated"] == 2
        assert started.get("/api/lock-queue/quarantine").json()["total"] == 1


def test_quarantine_row_raw_payload_is_reviewable_json():
    _reset_database()
    quarantine = client.get("/api/lock-queue/quarantine").json()["items"]
    raw = quarantine[0]["raw_payload"]
    # 原始 JSON 结构完整，可直接回查
    assert isinstance(raw, dict)
    assert json.dumps(raw, ensure_ascii=False)
    assert raw["lock_name"] == "葛洲坝船闸"
