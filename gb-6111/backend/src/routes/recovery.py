from fastapi import APIRouter, Body, Depends, HTTPException

from src.config.resources import engine
from src.controllers.access import identity, operator
from src.domain.custody import CustodyError, run_recovery
from src.services import recovery_sessions

router = APIRouter(tags=["Dual-copy recovery"])


@router.post("/recover")
def stateless_recover(body: dict = Body(...), user=Depends(operator)):
    """无会话入口：适合一次性提交 manifest + 乱序片段；也可携带 state 续算。"""
    parameter = int(body.get("parameter") or 20) if isinstance(body, dict) else 20
    try:
        with engine.begin() as db:
            return run_recovery(body, parameter, db)
    except CustodyError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("", dependencies=[Depends(identity)])
def list_recoveries():
    with engine.connect() as db:
        return recovery_sessions.list_entries(db)


@router.post("", status_code=201)
def create_recovery(body: dict = Body(default_factory=dict), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.create(db, body, user["username"])


@router.get("/{session_id}", dependencies=[Depends(identity)])
def recovery_detail(session_id: int):
    with engine.connect() as db:
        return recovery_sessions.get(db, session_id)


@router.post("/{session_id}/fragments")
def deliver_fragments(session_id: int, body: dict = Body(...), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.submit(db, session_id, body, user["username"])


# 近义路径，兼容“送达片段/补交副本”等不同调用习惯。
@router.post("/{session_id}/deliveries")
def deliver_delivery(session_id: int, body: dict = Body(...), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.submit(db, session_id, body, user["username"])


@router.post("/{session_id}/copies")
def deliver_copy(session_id: int, body: dict = Body(...), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.submit(db, session_id, body, user["username"])


@router.post("/{session_id}/resume", dependencies=[Depends(identity)])
def resume_recovery(session_id: int):
    with engine.begin() as db:
        # 只读语义；begin 是为了与审计写入保持同一事务。
        return recovery_sessions.resume(db, session_id, "system")


@router.post("/{session_id}/demo-deliver")
def demo_deliver(session_id: int, body: dict = Body(default_factory=dict), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.demo_deliver(db, session_id, body or {}, user["username"])


@router.post("/{session_id}/restore")
def restore_recovery(session_id: int, body: dict = Body(default_factory=dict), user=Depends(operator)):
    with engine.begin() as db:
        return recovery_sessions.restore(db, session_id, user["username"])


@router.get("/{session_id}/export", dependencies=[Depends(identity)])
def export_recovery(session_id: int):
    with engine.connect() as db:
        session = recovery_sessions.get(db, session_id)
    return session
