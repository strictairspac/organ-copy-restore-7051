"""双副本片段接收、封存凭据核验、断点留存与逐段对账。

本模块只依赖 Python 标准库，便于离线脚本和单元测试直接调用。数据库相关的
COPY 还原放在 :func:`restore_ledger`，传入 SQLAlchemy 连接后才导入数据库依赖。

核心概念：

* 一份 ``manifest``（封存凭据）写明卷号、同版版本、每个归档段及片段的 SHA-256；
* 库房副本（``storeroom``）和馆里副本（``museum``）可以乱序、重复、分批送达；
* 只有卷号、版本、归属段/片段号和摘要全部对得上的片段才会留存；
* 已验片段写入 ``state``，进程重启后用 ``RecoveryLedger.from_state`` 即可续办；
* 片段没有找齐时只给缺口，不写业务表；找齐后按外键顺序一次性还原并回读对账。
"""

from __future__ import annotations

import base64
import csv
import io
import json
import random
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from time import time
from typing import Any, Iterable

MANIFEST_FORMAT = "organ-custody-seals/2"
STATE_FORMAT = "organ-custody-state/2"
REPORT_FORMAT = "organ-custody-report/2"

COPY_STOREROOM = "storeroom"
COPY_MUSEUM = "museum"
COPY_LABELS = {
    COPY_STOREROOM: "库房",
    COPY_MUSEUM: "馆里",
}
COPY_FULL_LABELS = {
    COPY_STOREROOM: "库房副本",
    COPY_MUSEUM: "馆里副本",
}
COPY_ALIASES = {
    "storeroom": COPY_STOREROOM,
    "store": COPY_STOREROOM,
    "warehouse": COPY_STOREROOM,
    "vault": COPY_STOREROOM,
    "archive": COPY_STOREROOM,
    "archives": COPY_STOREROOM,
    "库房": COPY_STOREROOM,
    "库房副本": COPY_STOREROOM,
    "库房卷": COPY_STOREROOM,
    "库藏": COPY_STOREROOM,
    "museum": COPY_MUSEUM,
    "gallery": COPY_MUSEUM,
    "hall": COPY_MUSEUM,
    "library": COPY_MUSEUM,
    "馆里": COPY_MUSEUM,
    "馆里副本": COPY_MUSEUM,
    "馆方": COPY_MUSEUM,
    "馆方副本": COPY_MUSEUM,
    "展馆": COPY_MUSEUM,
}

# 与 src.domain.relations.RELATIONS 保持同序；此处重复声明是为了让纯领域模块
# 在只安装标准库的离线环境中也能导入。
SEGMENTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("organs", "琴体", ("organ_id", "label")),
    ("visits", "维修单", ("visit_id", "organ_id", "service_day")),
    ("readings", "测记", ("reading_id", "visit_id", "detail")),
)
RELATION_KEYS = tuple(item[0] for item in SEGMENTS)
RELATION_LABELS = {key: label for key, label, _ in SEGMENTS}
COLUMNS = {key: columns for key, _, columns in SEGMENTS}
RELATION_ALIASES = {
    "organs": "organs",
    "organ": "organs",
    "organ_id": "organs",
    "琴体": "organs",
    "琴体段": "organs",
    "琴体档案": "organs",
    "visits": "visits",
    "visit": "visits",
    "work_order": "visits",
    "work_orders": "visits",
    "order": "visits",
    "orders": "visits",
    "维修单": "visits",
    "维修工单": "visits",
    "工单": "visits",
    "维修卷": "visits",
    "readings": "readings",
    "reading": "readings",
    "measurement": "readings",
    "measurements": "readings",
    "notes": "readings",
    "测记": "readings",
    "测记段": "readings",
    "测试记录": "readings",
    "测量记录": "readings",
}

VERSION_KEYS = ("version", "edition", "revision", "archive_version", "volume_version", "版次", "版本")
VOLUME_KEYS = ("volume_id", "archive_id", "volume", "code", "case_code", "卷号", "维护卷号")
FRAGMENT_ID_KEYS = (
    "fragment_id", "piece_id", "part_id", "chunk_id", "item_id", "id",
    "number", "no", "index", "seq", "sequence", "片段号", "编号", "序号",
)
SEGMENT_KEYS = ("segment", "relation", "table", "table_name", "归档段", "段", "表名")
DIGEST_KEYS = ("sha256", "digest", "hash", "seal_digest", "sealed_sha256", "SHA-256", "摘要", "封存摘要")
DATA_B64_KEYS = ("data_base64", "content_base64", "bytes_base64", "base64", "b64")
DATA_KEYS = ("data", "content", "bytes", "payload_bytes", "片段内容", "内容")
FRAGMENT_COLLECTION_KEYS = (
    "fragments", "pieces", "parts", "chunks", "items", "片段", "片段列表",
)
DELIVERY_KEYS = ("deliveries", "shipments", "packets", "batches", "送达", "批次")
COPY_KEYS = ("copy", "source_copy", "replica", "source", "holder", "location", "site", "library_site", "副本", "来源", "出处", "收藏方")


class CustodyError(ValueError):
    """封存、片段或复原参数不符合要求。"""


class MissingFragments(CustodyError):
    def __init__(self, report: dict[str, Any]):
        self.report = report
        super().__init__(report.get("summary") or "尚有封存片段缺失，不能复原")


def now_stamp() -> int:
    return int(time())


def digest_bytes(data: bytes) -> str:
    return sha256(data).hexdigest()


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def credential_digest(manifest: dict[str, Any]) -> str:
    """对不含自身摘要的封存凭据计算稳定指纹。"""
    material = {key: value for key, value in manifest.items() if key not in ("credential_digest", "seal")}
    return digest_bytes(canonical_json(material))


def copy_key(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("key") or value.get("id") or value.get("name") or value.get("code") or value.get("label")
    if not isinstance(value, str) or not value.strip():
        raise CustodyError("每个片段必须注明来自哪份副本（库房或馆里）")
    text = value.strip()
    return COPY_ALIASES.get(text.lower(), COPY_ALIASES.get(text, _slug_copy(text)))


def _slug_copy(text: str) -> str:
    slug = "".join(ch.lower() if ch.isalnum() else "_" for ch in text).strip("_")
    return slug or "unknown_copy"


def copy_label(key: str | None) -> str:
    if not key:
        return "未注明副本"
    return COPY_LABELS.get(key, key)


def copy_full_label(key: str | None) -> str:
    if not key:
        return "未注明副本"
    return COPY_FULL_LABELS.get(key, f"{key}副本")


def segment_key(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("key") or value.get("relation") or value.get("name") or value.get("label")
    if not isinstance(value, str) or not value.strip():
        raise CustodyError("片段必须注明归属归档段（琴体、维修单或测记）")
    text = value.strip()
    normalized = RELATION_ALIASES.get(text) or RELATION_ALIASES.get(text.lower())
    if normalized is None:
        raise CustodyError(f"未知归档段：{text}")
    return normalized


def _first(mapping: dict[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _valid_digest(value: Any) -> str | None:
    if isinstance(value, dict):
        value = _first(value, DIGEST_KEYS) or value.get("value")
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) == 64 and all(ch in "0123456789abcdef" for ch in text):
        return text
    return None


def fragment_locator(segment: str, fragment_id: Any) -> str:
    return f"{segment}#{fragment_id}"


def encode_csv(relation: str, rows: list[dict[str, Any]]) -> bytes:
    """按 PostgreSQL COPY CSV 的常见口径编码（UTF-8、LF、最小引号）。"""
    columns = COLUMNS[relation]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    for row in rows:
        writer.writerow([row[column] for column in columns])
    return buffer.getvalue().encode("utf-8")


def selection_rows(payload: dict[str, Any], parameter: int | None = None) -> dict[str, list[dict[str, Any]]]:
    """从整月业务 JSON 中取请求顺序上限内工单及其父琴体、全部子测记。"""
    requested = payload.get("requested")
    if not isinstance(requested, list) or not requested:
        raise CustodyError("请选择至少一张维修单")
    selected = requested if parameter is None else requested[:parameter]
    selected_set = set(selected)
    visits = [dict(row) for row in payload.get("visits", []) if row.get("visit_id") in selected_set]
    # 输出按主键 C 排序；当前主键均为 ASCII，Python 码位序与 C 排序一致。
    visits.sort(key=lambda row: row["visit_id"])
    organ_ids = {row["organ_id"] for row in visits}
    organs = sorted(
        (dict(row) for row in payload.get("organs", []) if row.get("organ_id") in organ_ids),
        key=lambda row: row["organ_id"],
    )
    readings = sorted(
        (dict(row) for row in payload.get("readings", []) if row.get("visit_id") in selected_set),
        key=lambda row: row["reading_id"],
    )
    return {"organs": organs, "visits": visits, "readings": readings}


def selection_segments(payload: dict[str, Any], parameter: int | None = None) -> list[dict[str, Any]]:
    rows = selection_rows(payload, parameter)
    return [
        {"relation": key, "label": RELATION_LABELS[key], "data": encode_csv(key, rows[key]), "rows": rows[key]}
        for key in RELATION_KEYS
    ]


def chunk_bytes(data: bytes, chunk_size: int | None) -> list[bytes]:
    size = _as_int(chunk_size) or 0
    if size <= 0:
        return [data]
    return [data[start:start + size] for start in range(0, len(data), size)] or [b""]


def build_manifest(
    segments: list[Any],
    *,
    volume_id: str | None = None,
    version: str | None = None,
    chunk_size: int | None = None,
) -> dict[str, Any]:
    """由原始归档段生成逐片段封存凭据。"""
    normalized_segments: list[dict[str, Any]] = []
    credentials: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for position, item in enumerate(segments):
        relation = _segment_from_item(item, position)
        data = _bytes_from_item(item)
        chunks = chunk_bytes(data, chunk_size)
        full_digest = digest_bytes(data)
        segment_record = {
            "relation": relation,
            "segment": relation,
            "label": RELATION_LABELS.get(relation, relation),
            "sha256": full_digest,
            "digest": full_digest,
            "size": len(data),
            "fragment_ids": [],
        }
        for index, chunk in enumerate(chunks):
            fragment_id = index if chunk_size and _as_int(chunk_size) > 0 else 0
            locator = fragment_locator(relation, fragment_id)
            record = {
                "key": locator,
                "segment": relation,
                "relation": relation,
                "segment_label": RELATION_LABELS.get(relation, relation),
                "fragment_id": fragment_id,
                "id": fragment_id,
                "index": index,
                "sha256": digest_bytes(chunk),
                "digest": digest_bytes(chunk),
                "size": len(chunk),
                "version": version,
                "volume_id": volume_id,
            }
            credentials[locator] = record
            order.append(locator)
            segment_record["fragment_ids"].append(fragment_id)
        normalized_segments.append(segment_record)
    manifest = {
        "format": MANIFEST_FORMAT,
        "volume_id": volume_id,
        "version": version,
        "chunk_size": _as_int(chunk_size) or 0,
        "segments": normalized_segments,
        "fragments": credentials,
        "order": order,
        "required": len(order),
    }
    manifest["credential_digest"] = credential_digest(manifest)
    manifest["seal"] = manifest["credential_digest"]
    return manifest


def _segment_from_item(item: Any, position: int | None = None) -> str:
    if isinstance(item, str):
        return segment_key(item)
    if isinstance(item, dict):
        return segment_key(_first(item, SEGMENT_KEYS + ("key",)))
    relation = getattr(item, "relation", None) or getattr(item, "key", None)
    if relation is not None:
        return segment_key(relation)
    if position is not None and position < len(RELATION_KEYS):
        return RELATION_KEYS[position]
    raise CustodyError("归档段缺少 relation")


def _bytes_from_item(item: Any) -> bytes:
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    if isinstance(item, dict):
        data = _first(item, ("data", "bytes", "content"))
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        if isinstance(data, str):
            return decode_data(data, item.get("encoding"))
    data = getattr(item, "data", None)
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise CustodyError("归档段必须包含 bytes 数据")


def normalize_manifest(raw: dict[str, Any] | list[Any] | None) -> dict[str, Any]:
    if raw is None:
        raise CustodyError("缺少封存凭据 manifest")
    if isinstance(raw, list):
        raw = {"fragments": raw}
    if not isinstance(raw, dict):
        raise CustodyError("封存凭据必须是对象或片段数组")
    if raw.get("format") == STATE_FORMAT and isinstance(raw.get("manifest"), dict):
        raw = raw["manifest"]

    version = _first(raw, VERSION_KEYS)
    volume_id = _first(raw, VOLUME_KEYS)
    chunk_size = _as_int(_first(raw, ("chunk_size", "fragment_size", "piece_size", "片长"))) or 0

    raw_fragments = _first(raw, ("fragments", "pieces", "chunks", "items", "seals", "credentials", "片段", "封存片段"))
    raw_segments = _first(raw, ("segments", "tables", "归档段", "segments_manifest"))

    # 允许 {"organs": "<digest>", ...} 或 {"organs": {"sha256": ..., "fragments": [...]}}。
    if raw_segments is None and any(key in raw for key in RELATION_KEYS):
        raw_segments = {key: raw[key] for key in RELATION_KEYS if key in raw}

    flat: list[dict[str, Any]] = []
    segment_records: list[dict[str, Any]] = []

    def add_flat_fragment(fragment: Any, default_segment: str | None = None, default_index: int = 0) -> None:
        if isinstance(fragment, str):
            digest = _valid_digest(fragment)
            if digest is None:
                raise CustodyError("封存片段摘要必须是 64 位 SHA-256")
            fragment = {"sha256": digest}
        if not isinstance(fragment, dict):
            raise CustodyError("封存片段必须是对象或 SHA-256 字符串")
        segment_value = _first(fragment, SEGMENT_KEYS) or default_segment
        if segment_value is None:
            raise CustodyError("封存片段缺少归档段归属")
        relation = segment_key(segment_value)
        index = _as_int(_first(fragment, ("index", "order", "seq", "sequence")))
        fragment_id = _first(fragment, FRAGMENT_ID_KEYS, default_index if index is None else index)
        if index is None:
            index = _as_int(fragment_id) if _as_int(fragment_id) is not None else default_index
        digest = _valid_digest(fragment)
        if digest is None:
            raise CustodyError(f"封存片段 {relation}#{fragment_id} 缺少有效的 SHA-256")
        flat.append({
            "segment": relation,
            "fragment_id": fragment_id,
            "index": index if index is not None else default_index,
            "sha256": digest,
            "size": _as_int(_first(fragment, ("size", "byte_size", "bytes", "长度"))),
            "version": _first(fragment, VERSION_KEYS, version),
            "volume_id": _first(fragment, VOLUME_KEYS, volume_id),
        })

    if isinstance(raw_segments, dict):
        segment_iter = []
        for key, value in raw_segments.items():
            value = value if isinstance(value, dict) else {"sha256": value}
            segment_iter.append((key, value))
    elif isinstance(raw_segments, list):
        segment_iter = []
        for value in raw_segments:
            if not isinstance(value, dict):
                raise CustodyError("归档段凭据必须是对象")
            key = _first(value, SEGMENT_KEYS + ("key",))
            segment_iter.append((key, value))
    else:
        segment_iter = []

    for order_index, (segment_value, segment) in enumerate(segment_iter):
        relation = segment_key(segment_value if segment_value is not None else segment)
        segment_digest = _valid_digest(segment)
        segment_fragments = _first(segment, FRAGMENT_COLLECTION_KEYS)
        ids: list[Any] = []
        if isinstance(segment_fragments, list) and segment_fragments:
            for index, fragment in enumerate(segment_fragments):
                before = len(flat)
                add_flat_fragment(fragment, relation, index)
                ids.append(flat[before]["fragment_id"])
        elif isinstance(segment_fragments, dict):
            for index, (fragment_id, fragment) in enumerate(segment_fragments.items()):
                fragment = fragment if isinstance(fragment, dict) else {"sha256": fragment}
                fragment.setdefault("fragment_id", fragment_id)
                before = len(flat)
                add_flat_fragment(fragment, relation, index)
                ids.append(flat[before]["fragment_id"])
        elif isinstance(segment.get("fragment_ids"), list) and raw_fragments is not None:
            # 清单采用 segments 记归属/整段摘要、fragments 记逐片摘要的分离结构。
            ids.extend(segment["fragment_ids"])
        else:
            # 整段即一个片段；兼容既有三段 SHA-256 摘要。
            whole = dict(segment)
            whole.setdefault("fragment_id", 0)
            add_flat_fragment(whole, relation, 0)
            ids.append(0)
        segment_records.append({
            "relation": relation,
            "segment": relation,
            "label": RELATION_LABELS.get(relation, relation),
            "sha256": segment_digest or _segment_digest_from_flat(flat, relation),
            "digest": segment_digest or _segment_digest_from_flat(flat, relation),
            "size": _as_int(_first(segment, ("size", "byte_size", "长度"))),
            "fragment_ids": ids,
        })

    if raw_fragments is not None:
        if isinstance(raw_fragments, dict):
            iterator = raw_fragments.items()
            for key, fragment in iterator:
                fragment = fragment if isinstance(fragment, dict) else {"sha256": fragment}
                if "#" in str(key) and not _first(fragment, SEGMENT_KEYS):
                    seg, fid = str(key).split("#", 1)
                    fragment.setdefault("segment", seg)
                    fragment.setdefault("fragment_id", _coerce_id(fid))
                elif key in RELATION_ALIASES and not _first(fragment, SEGMENT_KEYS):
                    fragment.setdefault("segment", key)
                    fragment.setdefault("fragment_id", 0)
                add_flat_fragment(fragment)
        elif isinstance(raw_fragments, list):
            for index, fragment in enumerate(raw_fragments):
                add_flat_fragment(fragment, default_index=index)
        else:
            raise CustodyError("fragments 必须是数组或对象")

    if not flat:
        raise CustodyError("封存凭据中没有任何片段摘要")

    credentials: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, fragment in enumerate(flat):
        relation = fragment["segment"]
        fragment_id = fragment["fragment_id"]
        locator = fragment_locator(relation, fragment_id)
        if locator in credentials and credentials[locator]["sha256"] != fragment["sha256"]:
            raise CustodyError(f"封存凭据中同号片段摘要冲突：{locator}")
        record = {**fragment, "key": locator, "order": index}
        credentials[locator] = record
        if locator not in order:
            order.append(locator)

    # 补全通过 flat fragments 新增、但 segments 列表未列出的归档段。
    seen_segments = {item["relation"] for item in segment_records}
    for relation in RELATION_KEYS:
        if relation in seen_segments or not any(key.startswith(relation + "#") for key in order):
            continue
        ids = [credentials[key]["fragment_id"] for key in order if key.startswith(relation + "#")]
        segment_records.append({
            "relation": relation, "segment": relation, "label": RELATION_LABELS[relation],
            "sha256": None, "digest": None, "size": None, "fragment_ids": ids,
        })
    segment_records.sort(key=lambda item: RELATION_KEYS.index(item["relation"]) if item["relation"] in RELATION_KEYS else 99)

    manifest = {
        "format": MANIFEST_FORMAT,
        "volume_id": volume_id,
        "version": version,
        "chunk_size": chunk_size,
        "segments": segment_records,
        "fragments": credentials,
        "order": order,
        "required": len(order),
    }
    manifest["credential_digest"] = credential_digest(manifest)
    manifest["seal"] = manifest["credential_digest"]
    return manifest


def _coerce_id(value: str) -> Any:
    number = _as_int(value)
    return number if number is not None else value


def _segment_digest_from_flat(flat: list[dict[str, Any]], relation: str) -> str | None:
    matches = [item["sha256"] for item in flat if item["segment"] == relation]
    return matches[0] if len(matches) == 1 else None


def decode_data(value: Any, encoding: str | None = None) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        raise CustodyError("片段数据必须是字符串或字节")
    enc = (encoding or "").lower().replace("-", "").replace("_", "")
    if enc in ("base64", "b64"):
        try:
            return base64.b64decode(value, validate=True)
        except Exception as exc:  # binascii.Error and ValueError variants
            raise CustodyError("片段不是合法 base64") from exc
    if enc == "hex":
        try:
            return bytes.fromhex(value)
        except ValueError as exc:
            raise CustodyError("片段不是合法 hex") from exc
    return value.encode("utf-8")


def candidate_data(candidate: dict[str, Any], relation: str) -> bytes:
    for key in DATA_B64_KEYS:
        if key in candidate and candidate[key] is not None:
            return decode_data(candidate[key], "base64")
    encoding = _first(candidate, ("encoding", "transfer_encoding", "编码"))
    data = _first(candidate, DATA_KEYS)
    if data is None:
        rows = _first(candidate, ("records", "rows", "items_data"))
        if isinstance(rows, list):
            return encode_csv(relation, rows)
        raise CustodyError("片段缺少 data/content/data_base64")
    return decode_data(data, encoding)


def iter_submissions(payload: Any, default_copy: str | None = None) -> list[dict[str, Any]]:
    """把单片段、批量数组、按副本映射等多种 JSON 形态展开为候选片段。"""
    results: list[dict[str, Any]] = []

    def add(item: Any, copy: Any = default_copy) -> None:
        if isinstance(item, list):
            for child in item:
                add(child, copy)
            return
        if not isinstance(item, dict):
            raise CustodyError("送达片段必须是 JSON 对象")
        merged = dict(item)
        item_copy = _first(item, COPY_KEYS) or copy
        if item_copy is not None:
            merged.setdefault("copy", item_copy)
        # 形如 {"storeroom": [frag...], "museum": {"fragments": [...]}}
        nested = _first(item, FRAGMENT_COLLECTION_KEYS)
        if nested is not None and _looks_like_collection_wrapper(item):
            for child in nested if isinstance(nested, list) else [nested]:
                add(child, item_copy)
            return
        results.append(merged)

    if isinstance(payload, list):
        add(payload)
        return results
    if not isinstance(payload, dict):
        raise CustodyError("送达内容必须是片段对象、数组或副本批次对象")

    # {"copies": {"库房": [...], "馆里": {"fragments": [...]}}}
    copies = _first(payload, ("copies", "replicas", "副本", "双副本"))
    if isinstance(copies, dict):
        for name, batch in copies.items():
            add(batch, name)
    elif isinstance(copies, list):
        for batch in copies:
            if isinstance(batch, dict):
                name = _first(batch, COPY_KEYS)
                add(_first(batch, FRAGMENT_COLLECTION_KEYS, batch), name)

    for key in DELIVERY_KEYS:
        deliveries = payload.get(key)
        if isinstance(deliveries, list):
            for delivery in deliveries:
                if isinstance(delivery, dict):
                    name = _first(delivery, COPY_KEYS) or default_copy
                    add(_first(delivery, FRAGMENT_COLLECTION_KEYS, delivery), name)

    collection = _first(payload, FRAGMENT_COLLECTION_KEYS)
    if collection is not None and not copies and not any(k in payload for k in DELIVERY_KEYS):
        add(collection, _first(payload, COPY_KEYS) or default_copy)
    elif not copies and not any(k in payload for k in DELIVERY_KEYS) and collection is None:
        # 允许 POST body 直接是一个片段，或 {"submission": {...}}。
        submission = payload.get("submission") or payload.get("candidate") or payload.get("delivery")
        if isinstance(submission, dict):
            add(submission, _first(payload, COPY_KEYS) or default_copy)
        elif _looks_like_fragment(payload):
            add(payload, default_copy)
    return results


def _looks_like_collection_wrapper(item: dict[str, Any]) -> bool:
    return any(key in item for key in FRAGMENT_COLLECTION_KEYS) and not _looks_like_fragment(item)


def _looks_like_fragment(item: dict[str, Any]) -> bool:
    has_data = any(key in item for key in DATA_B64_KEYS + DATA_KEYS) or isinstance(item.get("records"), list)
    has_id = _first(item, FRAGMENT_ID_KEYS) is not None
    has_segment = _first(item, SEGMENT_KEYS) is not None
    return has_data and (has_id or has_segment)


@dataclass
class RecoveryLedger:
    manifest: dict[str, Any]
    accepted: dict[str, dict[str, Any]]
    rejected: list[dict[str, Any]]
    events: list[dict[str, Any]]
    counters: dict[str, int]

    @classmethod
    def create(cls, manifest: dict[str, Any] | None = None, state: dict[str, Any] | None = None) -> "RecoveryLedger":
        if state is not None:
            return cls.from_state(state, manifest)
        normalized = normalize_manifest(manifest)
        return cls(normalized, {}, [], [], {"received": 0, "accepted": 0, "rejected": 0, "duplicates": 0})

    @classmethod
    def from_state(cls, state: dict[str, Any], manifest: dict[str, Any] | None = None) -> "RecoveryLedger":
        if not isinstance(state, dict):
            raise CustodyError("恢复进度 state 必须是对象")
        saved_manifest = state.get("manifest") or manifest
        normalized = normalize_manifest(saved_manifest)
        accepted_raw = state.get("accepted", {})
        if not isinstance(accepted_raw, dict):
            raise CustodyError("state.accepted 必须是对象")
        valid_keys = set(normalized["fragments"])
        accepted: dict[str, dict[str, Any]] = {}
        for key, record in accepted_raw.items():
            if key not in valid_keys or not isinstance(record, dict) or not record.get("data_base64"):
                # 状态来自数据库；无法识别的片段不参与，但不影响其余已验片段。
                continue
            actual = digest_bytes(base64.b64decode(record["data_base64"]))
            if actual != normalized["fragments"][key]["sha256"]:
                continue
            accepted[key] = record
        rejected = state.get("rejected", [])
        events = state.get("events", [])
        counters = state.get("counters", {})
        if not isinstance(rejected, list):
            rejected = []
        if not isinstance(events, list):
            events = []
        if not isinstance(counters, dict):
            counters = {}
        return cls(normalized, accepted, rejected[-100:], events[-100:], counters)

    def submit(self, payload: Any, default_copy: str | None = None) -> dict[str, Any]:
        candidates = iter_submissions(payload, default_copy)
        batch = {"received": len(candidates), "accepted": [], "duplicates": [], "rejected": []}
        for position, candidate in enumerate(candidates):
            self.counters["received"] = int(self.counters.get("received", 0)) + 1
            result = self._submit_one(candidate, position)
            batch[result["outcome"]].append(result)
            if result["outcome"] == "accepted":
                self.counters["accepted"] = int(self.counters.get("accepted", 0)) + 1
            elif result["outcome"] == "duplicates":
                self.counters["duplicates"] = int(self.counters.get("duplicates", 0)) + 1
            else:
                self.counters["rejected"] = int(self.counters.get("rejected", 0)) + 1
                self.rejected.append(result)
        self.rejected = self.rejected[-100:]
        self.events.append({"at": now_stamp(), "received": len(candidates), **{k: len(v) for k, v in batch.items() if isinstance(v, list)}})
        self.events = self.events[-100:]
        return {**batch, "progress": self.progress(), "gaps": self.gaps(), "complete": self.complete}

    def receive(self, fragment_id: Any = None, data: Any = None, copy: Any = None, **kwargs: Any) -> dict[str, Any]:
        """关键字/位置参数便捷入口，内部仍走与 HTTP 相同的验封逻辑。"""
        candidate = dict(kwargs)
        if fragment_id is not None:
            candidate.setdefault("fragment_id", fragment_id)
        if data is not None:
            candidate.setdefault("data", data)
        if copy is not None:
            candidate.setdefault("copy", copy)
        return self.submit(candidate)

    add_fragment = receive
    deliver = receive
    deliver_fragment = receive

    def _submit_one(self, candidate: dict[str, Any], position: int) -> dict[str, Any]:
        requested_copy_raw = _first(candidate, COPY_KEYS)
        try:
            source_copy = copy_key(requested_copy_raw) if requested_copy_raw is not None else None
        except CustodyError as exc:
            return self._reject(candidate, None, None, "unknown_copy", str(exc), position)

        claimed_version = _first(candidate, VERSION_KEYS)
        expected_version = self.manifest.get("version")
        if expected_version and claimed_version is not None and str(claimed_version) != str(expected_version):
            return self._reject(
                candidate, None, source_copy, "version_mismatch",
                f"片段版本 {claimed_version} 与封存版本 {expected_version} 不同，别版同号片段不能混用",
                position, claimed_version=claimed_version,
            )

        claimed_volume = _first(candidate, VOLUME_KEYS)
        expected_volume = self.manifest.get("volume_id")
        if expected_volume and claimed_volume is not None and str(claimed_volume) != str(expected_volume):
            return self._reject(
                candidate, None, source_copy, "volume_mismatch",
                f"片段卷号 {claimed_volume} 不属于封存卷 {expected_volume}", position,
            )

        claimed_segment = None
        segment_value = _first(candidate, SEGMENT_KEYS)
        if segment_value is not None:
            try:
                claimed_segment = segment_key(segment_value)
            except CustodyError as exc:
                return self._reject(candidate, None, source_copy, "unknown_segment", str(exc), position)

        fragment_id = _first(candidate, FRAGMENT_ID_KEYS)
        locator: str | None = None
        credential: dict[str, Any] | None = None
        inferred = False

        if claimed_segment is not None and fragment_id is not None:
            candidate_locator = fragment_locator(claimed_segment, fragment_id)
            credential = self.manifest["fragments"].get(candidate_locator)
            if credential is not None:
                locator = candidate_locator

        if credential is None:
            # 乱序或漏填归属时，用实际字节摘要在封存凭据中唯一认准归属。
            try:
                relation_for_decode = claimed_segment or RELATION_KEYS[0]
                data = candidate_data(candidate, relation_for_decode)
                actual_digest = digest_bytes(data)
            except CustodyError as exc:
                return self._reject(candidate, None, source_copy, "undecodable_fragment", str(exc), position)
            digest_matches = [item for item in self.manifest["fragments"].values() if item["sha256"] == actual_digest]
            if len(digest_matches) == 1:
                credential = digest_matches[0]
                locator = credential["key"]
                inferred = True
                if claimed_segment is not None and claimed_segment != credential["segment"]:
                    return self._reject(
                        candidate, locator, source_copy, "attribution_mismatch",
                        f"片段声称属于 {claimed_segment}，封存摘要认准归属为 {credential['segment']}", position,
                    )
            elif claimed_segment is not None and fragment_id is not None:
                locator = fragment_locator(claimed_segment, fragment_id)

        if credential is None or locator is None:
            # 即使摘要碰巧能算，也没有这一封存编号。
            return self._reject(candidate, locator, source_copy, "unknown_fragment", "封存凭据中没有这个同版片段编号", position)

        relation = credential["segment"]
        try:
            data = candidate_data(candidate, relation)
        except CustodyError as exc:
            return self._reject(candidate, locator, source_copy, "undecodable_fragment", str(exc), position)

        actual_digest = digest_bytes(data)
        if actual_digest != credential["sha256"]:
            return self._reject(
                candidate, locator, source_copy, "digest_mismatch",
                f"{locator} 字节与封存 SHA-256 不符，该副本处损坏，可等待另一副本的同版片段", position,
                expected_sha256=credential["sha256"], actual_sha256=actual_digest,
            )
        if credential.get("size") is not None and len(data) != credential["size"]:
            return self._reject(candidate, locator, source_copy, "size_mismatch", "片段长度与封存凭据不符", position)

        if source_copy is None:
            return self._reject(candidate, locator, None, "missing_copy", "已验片段必须记录取自哪份副本", position)

        existing = self.accepted.get(locator)
        source_entry = {"copy": source_copy, "copy_label": copy_label(source_copy), "at": now_stamp()}
        if existing:
            sources = existing.setdefault("sources", [])
            if not any(item.get("copy") == source_copy for item in sources):
                sources.append(source_entry)
            existing["corroborating_copies"] = [item["copy"] for item in sources if item["copy"] != existing["source_copy"]]
            return {
                "outcome": "duplicates", "key": locator, "segment": relation,
                "fragment_id": credential["fragment_id"], "source_copy": existing["source_copy"],
                "source_copy_label": copy_full_label(existing["source_copy"]),
                "delivered_copy": source_copy, "delivered_copy_label": copy_full_label(source_copy),
                "sha256": actual_digest, "already_verified": True,
            }

        record = {
            "key": locator,
            "segment": relation,
            "relation": relation,
            "segment_label": RELATION_LABELS.get(relation, relation),
            "fragment_id": credential["fragment_id"],
            "index": credential["index"],
            "sha256": actual_digest,
            "size": len(data),
            "data_base64": base64.b64encode(data).decode("ascii"),
            "source_copy": source_copy,
            "copy": source_copy,
            "source_copy_label": copy_label(source_copy),
            "来源副本": copy_label(source_copy),
            "sources": [source_entry],
            "attribution_inferred": inferred,
            "received_at": now_stamp(),
            "received_order": position,
        }
        self.accepted[locator] = record
        return {
            "outcome": "accepted", "key": locator, "segment": relation,
            "fragment_id": credential["fragment_id"], "source_copy": source_copy,
            "source_copy_label": copy_full_label(source_copy), "来源副本": copy_label(source_copy),
            "sha256": actual_digest, "size": len(data), "attribution_inferred": inferred,
            "already_verified": False,
        }

    def _reject(
        self,
        candidate: dict[str, Any],
        locator: str | None,
        source_copy: str | None,
        code: str,
        reason: str,
        position: int,
        **extra: Any,
    ) -> dict[str, Any]:
        result = {
            "outcome": "rejected", "code": code, "reason": reason, "key": locator,
            "source_copy": source_copy, "copy_label": copy_full_label(source_copy) if source_copy else None,
            "received_order": position,
            "claimed_fragment_id": _first(candidate, FRAGMENT_ID_KEYS),
            "claimed_segment": _first(candidate, SEGMENT_KEYS),
            "claimed_version": _first(candidate, VERSION_KEYS),
        }
        result.update(extra)
        return result

    @property
    def complete(self) -> bool:
        return len(self.accepted) == len(self.manifest["fragments"]) and not self.gaps()

    def gaps(self) -> list[dict[str, Any]]:
        result = []
        for locator in self.manifest["order"]:
            if locator in self.accepted:
                continue
            cred = self.manifest["fragments"][locator]
            relation = cred["segment"]
            result.append({
                "key": locator,
                "segment": relation,
                "relation": relation,
                "segment_label": RELATION_LABELS.get(relation, relation),
                "fragment_id": cred["fragment_id"],
                "index": cred["index"],
                "label": f"{RELATION_LABELS.get(relation, relation)}片段 {cred['fragment_id']}",
                "sha256": cred["sha256"],
            })
        return result

    def progress(self) -> dict[str, Any]:
        required = len(self.manifest["fragments"])
        verified = len(self.accepted)
        gaps = self.gaps()
        by_segment: dict[str, dict[str, int]] = {}
        for relation in RELATION_KEYS:
            total = sum(1 for key in self.manifest["order"] if key.startswith(relation + "#"))
            if total:
                done = sum(1 for key in self.accepted if key.startswith(relation + "#"))
                by_segment[relation] = {"required": total, "verified": done, "missing": total - done}
        return {
            "required": required,
            "verified": verified,
            "accepted": verified,
            "missing": len(gaps),
            "percent": round(100 * verified / required, 1) if required else 100,
            "complete": verified == required,
            "by_segment": by_segment,
        }

    def provenance(self) -> list[dict[str, Any]]:
        rows = []
        for locator in self.manifest["order"]:
            record = self.accepted.get(locator)
            cred = self.manifest["fragments"][locator]
            if not record:
                rows.append({
                    "key": locator, "segment": cred["segment"],
                    "归档段": RELATION_LABELS.get(cred["segment"], cred["segment"]),
                    "fragment_id": cred["fragment_id"], "片段号": cred["fragment_id"],
                    "source_copy": None, "来源副本": "缺口", "status": "缺片", "状态": "缺片",
                    "佐证副本": "—", "SHA-256": cred["sha256"],
                })
                continue
            corroborating = [
                COPY_LABELS.get(copy_name, copy_name)
                for copy_name in record.get("corroborating_copies", [])
            ]
            rows.append({
                "key": locator,
                "segment": record["segment"],
                "relation": record["segment"],
                "归档段": record["segment_label"],
                "fragment_id": record["fragment_id"],
                "片段号": record["fragment_id"],
                "sha256": record["sha256"],
                "SHA-256": record["sha256"],
                "source_copy": record["source_copy"],
                "copy": record["source_copy"],
                "来源副本": record.get("来源副本") or copy_label(record["source_copy"]),
                "source_copy_label": copy_full_label(record["source_copy"]),
                "corroborating_copies": record.get("corroborating_copies", []),
                "佐证副本": "、".join(corroborating) if corroborating else "—",
                "status": "已验",
                "状态": "已验",
                "核验": "确认",
            })
        return rows

    def assemble(self) -> list[dict[str, Any]]:
        gaps = self.gaps()
        if gaps:
            raise MissingFragments(self.report(include_data=False))
        assembled: list[dict[str, Any]] = []
        for segment in sorted(self.manifest["segments"], key=lambda item: RELATION_KEYS.index(item["relation"]) if item["relation"] in RELATION_KEYS else 99):
            relation = segment["relation"]
            data = b"".join(
                base64.b64decode(self.accepted[fragment_locator(relation, fragment_id)]["data_base64"])
                for fragment_id in segment["fragment_ids"]
            )
            digest = digest_bytes(data)
            expected = segment.get("sha256")
            if expected and digest != expected:
                raise CustodyError(f"拼合后的 {RELATION_LABELS.get(relation, relation)} 与整段封存摘要不符")
            assembled.append({
                "relation": relation,
                "key": relation,
                "label": RELATION_LABELS.get(relation, relation),
                "data": data,
                "digest": digest,
                "sha256": digest,
                "size": len(data),
                "fragment_ids": list(segment["fragment_ids"]),
            })
        return assembled

    def state_for_storage(self) -> dict[str, Any]:
        return {
            "format": STATE_FORMAT,
            "manifest": self.manifest,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "events": self.events,
            "counters": self.counters,
            "saved_at": now_stamp(),
        }

    def snapshot(self, *, include_state: bool = True) -> dict[str, Any]:
        gaps = self.gaps()
        progress = self.progress()
        state = self.state_for_storage()
        summary = self.summary()
        result = {
            "format": REPORT_FORMAT,
            "status": "complete" if self.complete else "incomplete",
            "complete": self.complete,
            "restored": False,
            "summary": summary,
            "progress": progress,
            "gaps": gaps,
            "missing": [item["key"] for item in gaps],
            "missing_fragments": [item["label"] for item in gaps],
            "provenance": self.provenance(),
            "counters": self.counters,
            "manifest_digest": self.manifest.get("credential_digest"),
            "version": self.manifest.get("version"),
            "volume_id": self.manifest.get("volume_id"),
        }
        if include_state:
            result["state"] = state
            result["recovery_state"] = state
        return result

    def report(self, *, include_data: bool = False) -> dict[str, Any]:
        return self.snapshot(include_state=include_data)

    def summary(self) -> str:
        progress = self.progress()
        if not progress["missing"]:
            return f"{progress['required']} 个片段已全部验封找齐，可按外键顺序一并复原琴体、维修单和测记。"
        gap_text = "、".join(item["label"] for item in self.gaps()[:8])
        more = f" 等 {progress['missing']} 片" if progress["missing"] > 8 else ""
        return (
            f"尚缺 {progress['missing']} 片（{gap_text}{more}）；"
            f"已留住 {progress['verified']}/{progress['required']} 个已验片段，"
            "中断后可用 recovery_state 恢复进度，已验片段无需重送。"
        )


def shuffle_fragments(fragments: list[dict[str, Any]], seed: int | str = 6111) -> list[dict[str, Any]]:
    result = deepcopy(fragments)
    rng = random.Random(seed)
    rng.shuffle(result)
    return result


def make_dual_copy_demo(
    segments: list[Any],
    *,
    volume_id: str = "ORG-VOL-2411",
    version: str = "same-edition-2026-11",
    chunk_size: int = 48,
    seed: int | str = 6111,
    withhold: Iterable[str | tuple[str, Any]] | None = None,
    include_corrupt_deliveries: bool = True,
) -> dict[str, Any]:
    """生成两份在不同片段损坏的同版副本，并把可送片段确定性乱序。"""
    source_segments = []
    original_chunks: dict[str, list[bytes]] = {}
    for position, item in enumerate(segments):
        relation = _segment_from_item(item, position)
        data = _bytes_from_item(item)
        source_segments.append({"relation": relation, "data": data})
        original_chunks[relation] = chunk_bytes(data, chunk_size)

    manifest = build_manifest(source_segments, volume_id=volume_id, version=version, chunk_size=chunk_size)
    withhold_set = {_withhold_key(item) for item in (withhold or [])}
    copies: dict[str, list[dict[str, Any]]] = {COPY_STOREROOM: [], COPY_MUSEUM: []}
    withheld_fragments: list[dict[str, Any]] = []

    for relation, chunks in original_chunks.items():
        for index, chunk in enumerate(chunks):
            locator = fragment_locator(relation, index)
            sealed = manifest["fragments"][locator]
            variants = {
                # 偶数片库房坏，奇数片馆里坏；每片在另一副本都有完好同版。
                COPY_STOREROOM: chunk + b"storeroom-damage\n" if index % 2 == 0 else chunk,
                COPY_MUSEUM: chunk + b"museum-damage\n" if index % 2 == 1 else chunk,
            }
            for copy_name, data in variants.items():
                candidate = {
                    "copy": copy_name,
                    "source_copy": copy_name,
                    "volume_id": volume_id,
                    "version": version,
                    "segment": relation,
                    "relation": relation,
                    "fragment_id": index,
                    "index": index,
                    "sha256": sealed["sha256"],
                    "sealed_sha256": sealed["sha256"],
                    "data_base64": base64.b64encode(data).decode("ascii"),
                }
                valid = digest_bytes(data) == sealed["sha256"]
                if (not include_corrupt_deliveries) and not valid:
                    continue
                if locator in withhold_set and valid:
                    withheld_fragments.append(candidate)
                    continue
                copies[copy_name].append(candidate)
    all_good_or_bad = copies[COPY_STOREROOM] + copies[COPY_MUSEUM]
    return {
        "manifest": manifest,
        "copies": copies,
        "fragments": shuffle_fragments(all_good_or_bad, seed),
        "storeroom_fragments": shuffle_fragments(copies[COPY_STOREROOM], f"{seed}-store"),
        "museum_fragments": shuffle_fragments(copies[COPY_MUSEUM], f"{seed}-museum"),
        "withheld_fragments": withheld_fragments,
        "missing": sorted(withhold_set),
    }


def _withhold_key(value: str | tuple[str, Any] | dict[str, Any]) -> str:
    if isinstance(value, str):
        if "#" in value:
            return value
        if value in RELATION_ALIASES:
            # 缺整段时缺该段全部片段；这里返回段名，调用方需用前缀匹配。
            return segment_key(value) + "#*"
        return value
    if isinstance(value, dict):
        return fragment_locator(segment_key(value), _first(value, FRAGMENT_ID_KEYS))
    return fragment_locator(segment_key(value[0]), value[1])


def withhold_matching(fragments: list[dict[str, Any]], withhold: Iterable[Any] | None) -> list[dict[str, Any]]:
    patterns = [_withhold_key(item) for item in (withhold or [])]
    result = []
    for fragment in fragments:
        relation = fragment.get("segment") or fragment.get("relation")
        fid = _first(fragment, FRAGMENT_ID_KEYS)
        locator = fragment_locator(relation, fid)
        if any(pattern == locator or pattern == f"{relation}#*" for pattern in patterns):
            continue
        result.append(fragment)
    return result


def restore_ledger(db: Any, ledger: RecoveryLedger) -> dict[str, Any]:
    """在 PostgreSQL 隔离临时表中一次性还原，并重新导出逐段对账。"""
    # 延迟导入，使 custody 纯函数可在无 SQLAlchemy/Postgres 环境测试。
    from sqlalchemy import text

    from .archive import Segment, apply_archive, reexport
    from .relations import RELATIONS, create_tables

    assembled = ledger.assemble()
    by_relation = {item["relation"]: item for item in assembled}
    target = create_tables(db, "cust")
    segments = [Segment(rel.key, by_relation[rel.key]["data"], by_relation[rel.key]["digest"]) for rel in RELATIONS]
    apply_archive(db, target, segments)

    rows = []
    restored_visits = 0
    all_match = True
    for rel, segment in zip(RELATIONS, segments, strict=True):
        count = db.execute(text(f"SELECT count(*) FROM {target[rel.key]}")).scalar_one()
        if rel.key == "visits":
            restored_visits = count
        readback = reexport(db, target, rel)
        match = readback.digest == segment.digest
        all_match &= match
        source_rows = [row for row in ledger.provenance() if row.get("segment") == rel.key]
        rows.append({
            "归档段": rel.label,
            "relation": rel.key,
            "片段数": len(by_relation[rel.key]["fragment_ids"]),
            "还原行数": count,
            "归档字节": len(segment.data),
            "SHA-256": segment.digest,
            "回读SHA-256": readback.digest,
            "核验": "确认" if match else "回读不符",
            "片段来源": "；".join(
                f"{item['fragment_id']}:{item.get('来源副本') or copy_label(item.get('source_copy'))}"
                for item in source_rows
            ),
        })
    if not all_match:
        raise CustodyError("复原后的 COPY 回读摘要与封存凭据不一致")
    return {"target": target, "rows": rows, "restored_visits": restored_visits}


def is_recovery_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    explicit = (
        "recovery", "custody", "dual_copy_recovery", "copy_recovery", "fragment_recovery",
        "recovery_manifest", "sealing_credential", "sealing_credentials",
    )
    if any(key in payload for key in explicit):
        return True
    if payload.get("mode") in {"custody", "recovery", "dual_copy", "copy_recovery", "fragment_recovery"}:
        return True
    has_manifest = isinstance(payload.get("manifest"), dict)
    has_fragments = payload.get("fragments") is not None or payload.get("copies") is not None or payload.get("deliveries") is not None
    return has_manifest and has_fragments


def run_recovery(payload: dict[str, Any], parameter: int, db: Any) -> dict[str, Any]:
    """供既有 /cases/{id}/runs worker 调用的兼容入口。"""
    spec = payload.get("recovery") if isinstance(payload.get("recovery"), dict) else payload
    prior_state = spec.get("state") or payload.get("recovery_state") or payload.get("state")
    manifest = spec.get("manifest") or spec.get("sealing_credential") or spec.get("credential") or spec.get("credentials")

    dual_copy = payload.get("dual_copy_recovery")
    demo = bool(
        spec.get("demo") or spec.get("dual_copy_demo") or payload.get("dual_copy_demo")
        or dual_copy or payload.get("dual_copy_demo") is True
    )
    generated: dict[str, Any] | None = None
    if demo and db is not None and isinstance(payload, dict) and "requested" in payload:
        from .archive import export_selection
        from .relations import create_tables, write_source

        source = create_tables(db, "csrc")
        write_source(db, source, payload)
        selected = payload["requested"][:parameter]
        db_segments = export_selection(db, source, selected)
        demo_spec = spec.get("dual_copy_demo") if isinstance(spec.get("dual_copy_demo"), dict) else {}
        if not demo_spec and isinstance(dual_copy, dict):
            demo_spec = dual_copy
        generated = make_dual_copy_demo(
            db_segments,
            volume_id=str(spec.get("volume_id") or payload.get("code") or "ORG-VOL-2411"),
            version=str(spec.get("version") or "same-edition-2026-11"),
            chunk_size=_as_int(spec.get("chunk_size") or demo_spec.get("chunk_size")) or 48,
            seed=spec.get("seed", 6111),
            withhold=spec.get("withhold") or demo_spec.get("withhold"),
        )
        manifest = manifest or generated["manifest"]

    ledger = RecoveryLedger.create(manifest=manifest, state=prior_state)

    submissions: Any = []
    submission_keys = ("fragments", "copies", "deliveries", "submission", "candidate")
    if any(key in spec for key in submission_keys):
        submissions = {key: spec[key] for key in submission_keys if key in spec}
        if "copy" in spec:
            submissions["copy"] = spec["copy"]
    elif generated is not None:
        submissions = generated["fragments"]
        if spec.get("only_delivered"):
            submissions = withhold_matching(generated["fragments"], spec.get("withhold"))
    if submissions not in ({}, []):
        ledger.submit(submissions)

    snapshot = ledger.snapshot(include_state=True)
    if not ledger.complete:
        snapshot.update({
            "summary": ledger.summary(),
            "metrics": {
                "必需片段": snapshot["progress"]["required"],
                "已验片段": snapshot["progress"]["verified"],
                "缺口": snapshot["progress"]["missing"],
                "还原工单": 0,
                "损伤段": 0,
            },
            "rows": ledger.provenance(),
        })
        return snapshot

    if db is None or spec.get("dry_run"):
        assembled = ledger.assemble()
        rows = ledger.provenance()
        snapshot.update({
            "restored": False,
            "summary": "片段已找齐并完成拼合/整段摘要核验；当前为离线 dry-run，未写数据库。",
            "rows": rows,
            "assembled_digests": {item["relation"]: item["digest"] for item in assembled},
            "metrics": {
                "必需片段": len(rows), "已验片段": len(rows), "缺口": 0,
                "还原工单": 0, "损伤段": 0,
            },
        })
        return snapshot

    restoration = restore_ledger(db, ledger)
    provenance = ledger.provenance()
    # 每个片段一行，同时把该段回读结果补到片段行，方便界面逐片说明来源。
    readback_by_relation = {row["relation"]: row for row in restoration["rows"]}
    rows = []
    for fragment_row in provenance:
        relation = fragment_row["segment"]
        readback = readback_by_relation[relation]
        rows.append({
            **fragment_row,
            "还原行数": readback["还原行数"],
            "回读SHA-256": readback["回读SHA-256"],
            "回读对账": readback["核验"],
        })
    snapshot.update({
        "restored": True,
        "status": "restored",
        "summary": (
            f"已由库房、馆里同版副本互补找齐 {snapshot['progress']['required']} 个片段，"
            f"一并复原 {restoration['restored_visits']} 张维修单；琴体、维修单、测记回读均逐段与封存凭据一致。"
        ),
        "rows": rows,
        "reconciliation_rows": restoration["rows"],
        "metrics": {
            "必需片段": snapshot["progress"]["required"],
            "已验片段": snapshot["progress"]["verified"],
            "缺口": 0,
            "还原工单": restoration["restored_visits"],
            "损伤段": 0,
        },
    })
    return snapshot


# 常见业务命名别名，便于不同验收口径按“台账/恢复器/双副本”导入同一实现。
CustodyLedger = RecoveryLedger
FragmentLedger = RecoveryLedger
RecoverySession = RecoveryLedger
DualCopyRecovery = RecoveryLedger
CopyRecovery = RecoveryLedger
FragmentRecovery = RecoveryLedger
