import base64

import pytest

from src.domain.custody import (
    RecoveryLedger,
    build_manifest,
    make_dual_copy_demo,
    selection_segments,
)
from src.domain.fixtures import BASE_RECORDS


@pytest.fixture
def selected_segments():
    payload = {**BASE_RECORDS, "requested": ["W-1131", "W-1138"]}
    return selection_segments(payload, 20)


@pytest.fixture
def demo(selected_segments):
    return make_dual_copy_demo(
        selected_segments,
        chunk_size=48,
        withhold=[("readings", 0)],
    )


def test_two_same_edition_copies_complement_each_other_in_arbitrary_order(demo):
    ledger = RecoveryLedger.create(demo["manifest"])
    receipt = ledger.submit(demo["fragments"])

    assert receipt["progress"]["required"] == 7
    assert receipt["progress"]["verified"] == 6
    assert receipt["progress"]["missing"] == 1
    assert [gap["key"] for gap in receipt["gaps"]] == ["readings#0"]
    # 每一个损坏的送达片段都被拒绝，但不会影响其它已验片段。
    assert len(receipt["rejected"]) == 7

    receipt = ledger.submit(demo["withheld_fragments"])
    assert receipt["complete"] is True
    assert ledger.complete is True

    assembled = ledger.assemble()
    assert [(item["relation"], len(item["data"])) for item in assembled] == [
        ("organs", 61), ("visits", 50), ("readings", 109)
    ]
    provenance = {row["key"]: row for row in ledger.provenance()}
    assert provenance["organs#0"]["来源副本"] in {"库房", "馆里"}
    assert all(row["status"] == "已验" for row in ledger.provenance())


def test_verified_fragments_survive_restart_and_need_not_be_resent(demo):
    first = RecoveryLedger.create(demo["manifest"])
    first.submit(demo["fragments"])
    state = first.state_for_storage()

    restarted = RecoveryLedger.from_state(state)
    assert restarted.progress()["verified"] == 6

    # 只送此前缺口即可完成，不需要重送另外六片。
    receipt = restarted.submit({"fragments": demo["withheld_fragments"]})
    assert receipt["complete"] is True


def test_other_edition_same_number_fragment_is_rejected(demo):
    fragment = dict(demo["withheld_fragments"][0])
    fragment["version"] = "a-different-edition"

    ledger = RecoveryLedger.create(demo["manifest"])
    receipt = ledger.submit(fragment)

    assert receipt["accepted"] == []
    assert receipt["rejected"][0]["code"] == "version_mismatch"
    assert ledger.progress()["verified"] == 0


def test_manifest_accepts_existing_three_segment_digests(selected_segments):
    manifest = build_manifest(selected_segments, version="v1")
    fragments = [{
        "copy": "storeroom" if item["relation"] == "organs" else "museum",
        "segment": item["relation"],
        "fragment_id": 0,
        "version": "v1",
        "data_base64": base64.b64encode(item["data"]).decode(),
    } for item in selected_segments]

    # 故意乱序。
    fragments.reverse()
    ledger = RecoveryLedger.create(manifest)
    receipt = ledger.submit({"copies": {"库房": [fragments[0]], "馆里": fragments[1:]}})

    assert receipt["complete"] is True
    sources = {row["segment"]: row["source_copy"] for row in ledger.provenance()}
    assert set(sources) == {"organs", "visits", "readings"}
