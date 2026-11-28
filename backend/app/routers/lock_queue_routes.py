"""过闸队号库路由：迁移状态、申报发号、回执核定、恢复清单与隔离回查。

业务判断全部在 app.services.lock_queue 中完成，路由层只做参数与 HTTP 适配。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.schemas import LockQueueDeclarePayload
from app.services.lock_queue import lock_queue_service

router = APIRouter(prefix="/api/lock-queue", tags=["过闸队号库"])


@router.get("/migration/status")
def migration_status() -> dict:
    """迁移结果与已发号、隔离记录总览。

    migrated_count/quarantined_count 是本次调用实际处理的条数；
    total_issued/total_quarantined 是队号库当前累计数量（启动时已迁移则本次为 0）。
    """
    report = lock_queue_service.migrate_legacy()
    return {
        "applied_this_call": report["applied"],
        "message": report["message"],
        "legacy_file": report["legacy_file"],
        "migrated_count": report["migrated"],
        "quarantined_count": report["quarantined"],
        "migration_already_applied": not report["applied"],
        "total_issued": len(report["issued"]),
        "total_quarantined": len(report["quarantine"]),
        "quarantine": report["quarantine"],
        "issued": report["issued"],
    }


@router.post("/declare")
def declare(payload: LockQueueDeclarePayload) -> dict:
    """申报过闸领号；同一航次同一船闸重送幂等返回原回执。"""
    entry, message = lock_queue_service.declare(
        voyage_id=payload.voyage_id,
        lock_name=payload.lock_name,
        apply_time=payload.apply_time or "",
        remark=payload.remark or "",
    )
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.get("/receipt/verify")
def verify_receipt(
    receipt_no: str | None = Query(default=None),
    queue_no: str | None = Query(default=None),
) -> dict:
    """凭排班回执（或已发队号）核定航线，追到原航次与对应船闸。"""
    entry = lock_queue_service.verify_receipt(receipt_no or "", queue_no or "")
    if entry is None:
        raise HTTPException(status_code=404, detail="未查到对应的已发队号回执")
    return {"ok": True, "entry": entry}


@router.get("/recovery")
def recovery_list(lock_name: str | None = Query(default=None)) -> dict:
    """已发布队号恢复清单：重启后核对哪一趟已经取得号。"""
    return lock_queue_service.recovery_list(lock_name)


@router.get("/quarantine")
def quarantine_list() -> dict:
    """无法识别的旧行隔离结果，原始数据可回查。"""
    items = lock_queue_service.list_quarantine()
    return {"total": len(items), "items": items}


@router.get("/next-sequence")
def next_sequence() -> dict:
    """下一趟可领的队号预览（不实际发号）。"""
    return lock_queue_service.next_sequence_preview()
