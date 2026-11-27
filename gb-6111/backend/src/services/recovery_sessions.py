from time import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import insert, select, update

from src.constants.job_state import JobState
from src.domain.custody import (
    COPY_LABELS,
    RecoveryLedger,
    make_dual_copy_demo,
    restore_ledger,
)
from src.domain.fixtures import BASE_RECORDS
from src.models.cases import cases
from src.models.recovery import recovery_sessions
from src.models.runs import runs
from src.services.audit import record
from src.utils.serial import content_digest


def _now():
    return int(time())


def get(db, session_id: int):
    row = db.execute(select(recovery_sessions).where(recovery_sessions.c.id == session_id)).mappings().first()
    if row is None:
        raise HTTPException(404, "双副本复原进度不存在")
    return dict(row)


def list_entries(db):
    rows = db.execute(select(recovery_sessions).order_by(recovery_sessions.c.id.desc()).limit(100)).mappings()
    return [dict(row) for row in rows]


def _source_for_create(db, data, case_id):
    source = data.get("source") or data.get("payload") or data.get("volume")
    if source is not None:
        if not isinstance(source, dict):
            raise HTTPException(422, "source/payload 必须是业务 JSON 对象")
        return source
    if case_id is not None:
        case = db.execute(select(cases.c.payload).where(cases.c.id == case_id)).scalar_one_or_none()
        if case is None:
            raise HTTPException(404, "关联资料不存在")
        return case
    return {**BASE_RECORDS, "requested": ["W-1131", "W-1138"]}


def _db_demo_bundle(db, source, parameter, data):
    # 延迟导入，保证模型/路由在没有触发演示生成时也能加载。
    from src.domain.archive import export_selection
    from src.domain.relations import create_tables, write_source

    if not isinstance(source, dict) or "requested" not in source:
        source = {**BASE_RECORDS, "requested": ["W-1131", "W-1138"]}
    work = create_tables(db, "rdemo")
    write_source(db, work, source)
    selected = source["requested"][:parameter]
    segments = export_selection(db, work, selected)
    partial = data.get("partial", True)
    withhold = data.get("withhold") or data.get("missing")
    if withhold is None and partial:
        withhold = [("readings", 0)]
    if withhold is None:
        withhold = []
    return make_dual_copy_demo(
        segments,
        volume_id=str(data.get("volume_id") or source.get("code") or "ORG-VOL-2411"),
        version=str(data.get("version") or "same-edition-2026-11"),
        chunk_size=int(data.get("chunk_size") or 48),
        seed=data.get("seed", 6111),
        withhold=withhold,
    )


def create(db, data: dict, actor: str):
    title = str(data.get("title") or "库房/馆里双副本补片复原")[:160]
    case_id = data.get("case_id")
    parameter = int(data.get("parameter") or 20)
    if not 1 <= parameter <= 100:
        raise HTTPException(422, "本次最多复原工单数须在 1 到 100 之间")
    if case_id and db.execute(select(cases.c.id).where(cases.c.id == case_id)).scalar_one_or_none() is None:
        raise HTTPException(404, "关联资料不存在")

    source = _source_for_create(db, data, case_id) if data.get("demo", True) or data.get("generate_demo") or case_id else None
    manifest_input = data.get("manifest") or data.get("sealing_credential") or data.get("credential")
    demo_bundle = None
    demo_enabled = bool(data.get("demo") or data.get("generate_demo") or (manifest_input is None and data.get("partial", True)))

    if demo_enabled:
        demo_bundle = _db_demo_bundle(db, source or _source_for_create(db, None, None), parameter, data)
        manifest_input = demo_bundle["manifest"]
    if manifest_input is None:
        raise HTTPException(422, "请提供封存凭据 manifest，或设置 demo=true 生成双副本演练")

    prior_state = data.get("state") or data.get("recovery_state")
    ledger = RecoveryLedger.create(manifest=manifest_input, state=prior_state)

    initial = data.get("fragments") or data.get("copies") or data.get("deliveries")
    if initial is not None:
        ledger.submit(initial)
    elif demo_bundle is not None and data.get("deliver_initial", True):
        ledger.submit(demo_bundle["fragments"])
        if data.get("deliver_withheld") or data.get("complete_demo"):
            ledger.submit(demo_bundle["withheld_fragments"])

    snapshot = ledger.snapshot(include_state=False)
    now = _now()
    token = uuid4().hex[:12].upper()
    code = f"RCV-{token}"
    if not case_id:
        case_payload = source if isinstance(source, dict) else {"manifest": manifest_input}
        case_change = db.execute(insert(cases).values(
            code=f"CASE-RCV-{token}",
            title=title[:120],
            description="双副本片段验封、缺口续办与回读对账自动生成的资料卷。"[:420],
            payload=case_payload,
            created_by=actor,
        ))
        case_id = case_change.inserted_primary_key[0]
        record(db, "create_case", actor, "case", case_id)

    demo_info = None
    if demo_bundle is not None:
        demo_info = {
            "withheld_fragments": demo_bundle["withheld_fragments"],
            "missing": demo_bundle["missing"],
            "copy_labels": COPY_LABELS,
            "hint": "调用 /recoveries/{id}/demo-deliver 可只送达找到的缺口片段；服务端会保留全部已验片段。",
        }
    values = {
        "code": code,
        "case_id": case_id,
        "title": title,
        "status": "complete" if ledger.complete else "incomplete",
        "parameter": parameter,
        "manifest": ledger.manifest,
        "state": ledger.state_for_storage(),
        "source": source,
        "demo": demo_info,
        "actor": actor,
        "created_at": now,
        "updated_at": now,
    }
    change = db.execute(insert(recovery_sessions).values(**values))
    session_id = change.inserted_primary_key[0]
    record(db, "create_recovery", actor, "recovery", session_id)
    return get(db, session_id)


def submit(db, session_id: int, body, actor: str):
    row = db.execute(
        select(recovery_sessions).where(recovery_sessions.c.id == session_id).with_for_update()
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "双副本复原进度不存在")
    ledger = RecoveryLedger.from_state(row["state"] or {"manifest": row["manifest"]})
    payload = body if isinstance(body, dict) else {"fragments": body}
    receipt = ledger.submit(payload)
    state = ledger.state_for_storage()
    db.execute(update(recovery_sessions).where(recovery_sessions.c.id == session_id).values(
        state=state,
        manifest=ledger.manifest,
        status="complete" if ledger.complete else "incomplete",
        updated_at=_now(),
    ))
    record(db, "deliver_fragments", actor, "recovery", session_id)
    session = get(db, session_id)
    session["receipt"] = {k: v for k, v in receipt.items() if k not in ("state", "recovery_state")}
    return session


def resume(db, session_id: int, actor: str):
    session = get(db, session_id)
    record(db, "resume_recovery", actor, "recovery", session_id)
    return session


def demo_deliver(db, session_id: int, body: dict, actor: str):
    row = db.execute(
        select(recovery_sessions).where(recovery_sessions.c.id == session_id).with_for_update()
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "双副本复原进度不存在")
    demo = row["demo"] or {}
    withheld = demo.get("withheld_fragments") or []
    if not withheld:
        raise HTTPException(409, "没有预存的演示缺口；可直接通过 fragments/copies 送达真实片段")
    copy_name = body.get("copy") or body.get("source_copy")
    chosen = [item for item in withheld if not copy_name or item.get("copy") == copy_name or item.get("source_copy") == copy_name]
    if not body.get("all", False):
        chosen = chosen[:1]
    if not chosen:
        raise HTTPException(409, "指定副本没有可送达的演示缺口片段")
    return submit(db, session_id, {"fragments": chosen}, actor)


def restore(db, session_id: int, actor: str):
    row = db.execute(
        select(recovery_sessions).where(recovery_sessions.c.id == session_id).with_for_update()
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "双副本复原进度不存在")
    ledger = RecoveryLedger.from_state(row["state"] or {"manifest": row["manifest"]})
    if not ledger.complete:
        snap = ledger.snapshot(include_state=False)
        raise HTTPException(409, {
            "message": ledger.summary(),
            "summary": ledger.summary(),
            "gaps": snap["gaps"],
            "missing": snap["missing"],
            "progress": snap["progress"],
        })

    restoration = restore_ledger(db, ledger)
    snapshot = ledger.snapshot(include_state=True)
    result = {
        **snapshot,
        "restored": True,
        "status": "restored",
        "rows": _fragment_rows_with_readback(ledger, restoration["rows"]),
        "reconciliation_rows": restoration["rows"],
        "summary": (
            f"已由库房、馆里同版副本互补找齐 {snapshot['progress']['required']} 个片段，"
            f"一并复原 {restoration['restored_visits']} 张维修单；琴体、维修单、测记回读均逐段与封存凭据一致。"
        ),
        "metrics": {
            "必需片段": snapshot["progress"]["required"],
            "已验片段": snapshot["progress"]["verified"],
            "缺口": 0,
            "还原工单": restoration["restored_visits"],
            "损伤段": 0,
        },
    }
    digest = content_digest(result)
    now = _now()
    run_id = row["run_id"]
    if row["case_id"] and not run_id:
        run_values = {
            "case_id": row["case_id"],
            "status": JobState.DONE,
            "parameter": row["parameter"] or 20,
            "actor": actor,
            "created_at": now,
            "finished_at": now,
            "result": result,
            "digest": digest,
        }
        run_id = db.execute(insert(runs).values(**run_values)).inserted_primary_key[0]
        record(db, "done", "worker", "run", run_id)

    db.execute(update(recovery_sessions).where(recovery_sessions.c.id == session_id).values(
        status="restored",
        result=result,
        digest=digest,
        run_id=run_id,
        restored_at=now,
        updated_at=now,
        state=ledger.state_for_storage(),
    ))
    record(db, "restore_recovery", actor, "recovery", session_id)
    session = get(db, session_id)
    return session


def _fragment_rows_with_readback(ledger, reconciliation_rows):
    readback = {row["relation"]: row for row in reconciliation_rows}
    rows = []
    for fragment_row in ledger.provenance():
        relation = fragment_row["segment"]
        segment_report = readback[relation]
        rows.append({
            **fragment_row,
            "还原行数": segment_report["还原行数"],
            "回读SHA-256": segment_report["回读SHA-256"],
            "回读对账": segment_report["核验"],
        })
    return rows
