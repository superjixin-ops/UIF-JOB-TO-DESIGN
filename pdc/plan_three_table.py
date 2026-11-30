"""三表模板 -> pipeline（确定性，不调模型）。

文档结构：

    Source to EID - Dim, Fact name   每行一个 EID 目标列
    EID to DM - Dim, Fact name       每行一个 DM 目标列
    DDL                              权威 schema（可选）

生成规则（全部来自文档，不猜业务）：

    1. 每个 job 一个 extract（文档里的源）
    2. RenameColumns 合并成一条：源列 -> 目标列
    3. 文档里的 Lookup 解析成真实 join：`Lookup from TABLE.COL`
    4. 其它变换按原顺序追加，参数从目标列和列类型补
    5. 目标 schema 里有、但没人产出的系统列，补 UniqueID / CurrentDate
    6. 最后 Select 成目标 schema
    7. load 用文档的 schema

Lookup 的歧义要明确告警：
    文档写 `Lookup from PERIOD.DATE`，但目标列叫 `MEASUREMENT_DATE_KEY`。
    返回的可能是日期，不是代理键。这里按文档字面 join，
    同时给出告警——**结构保证，语义要人确认**。
"""

from __future__ import annotations

import json
import re
from typing import Any

from pdc.design_reader import DesignSpec, SpecColumn, SpecLoad, SpecTransform
from pdc.profiles import API_VERSION

_LOOKUP_RE = re.compile(
    r"lookup\s+from\s+([A-Z][A-Z0-9_]*)\s*\.\s*([A-Za-z0-9_]+)",
    re.IGNORECASE,
)

_CAST_TYPE = {
    "StringType": "string",
    "IntegerType": "int",
    "LongType": "long",
    "TimestampType": "timestamp",
    "DateType": "date",
    "DecimalType": "decimal",
    "BooleanType": "boolean",
}


def _touches(steps: list[dict], column: str) -> bool:
    return any(column in json.dumps(s, ensure_ascii=False, default=str) for s in steps)


def _q(name: str) -> str:
    return f"`{name}`" if re.search(r"[^A-Za-z0-9_]", name) else name


def _clean_source(raw: str) -> str:
    """`itemmeasures.Line Item ID` -> `Line Item ID`。"""
    text = str(raw or "").strip()
    if "." in text:
        text = text.split(".", 1)[1]
    return text.strip()


def _schema(columns: tuple[SpecColumn, ...]) -> list[dict[str, Any]]:
    out = []
    for c in columns:
        item: dict[str, Any] = {"columnName": c.name, "dataType": c.data_type}
        if c.precision_num is not None:
            item["dataTypeArgs"] = {"precision": c.precision_num}
            if c.scale_num is not None:
                item["dataTypeArgs"]["scale"] = c.scale_num
        item["nullAble"] = c.nullable
        out.append(item)
    return out


def _column_type(spec: DesignSpec, job: str, name: str) -> str:
    for c in spec.columns_of(job):
        if c.name == name:
            return c.data_type
    return "StringType"


def _extract(spec: DesignSpec, job: str) -> list[dict[str, Any]]:
    out = []
    for e in spec.extracts:
        if e.job != job:
            continue
        conn: dict[str, Any] = {
            "credentials": e.credentials or e.connector or "cos",
            "connector": e.connector or "cos",
        }
        if e.query:
            conn["query"] = e.query
        if e.conn_alias:
            conn["alias"] = e.conn_alias
        if e.key_name:
            conn["keyName"] = e.key_name
        if e.natural_key:
            conn["naturalKey"] = list(e.natural_key)
        out.append(
            {
                "extractType": e.extract_type or "default",
                "alias": e.alias,
                "main_df": e.main_df,
                "connections": [conn],
            }
        )
    return out


def _lookup_extract(table: str) -> dict[str, Any]:
    return {
        "extractType": "default",
        "alias": table,
        "main_df": False,
        "connections": [
            {
                "credentials": "cos",
                "connector": "cos",
                "query": f"dimension/{table}/transform.parquet",
            }
        ],
    }


def _params_for(spec: DesignSpec, job: str, t: SpecTransform) -> dict[str, Any]:
    """文档只写了"做什么"，参数从这里补。"""
    target = t.target
    dtype = _column_type(spec, job, target) if target else "StringType"
    if t.transform_type == "UniqueID" and target:
        return {"columns": [target], "mode": "overwrite"}
    if t.transform_type == "CurrentDate" and target:
        return {"columnName": target, "level": "now"}
    if t.transform_type == "FillNA" and target:
        return {
            "columns": [target],
            "value": -1 if dtype in {"IntegerType", "LongType"} else "Unassigned",
        }
    if t.transform_type == "Cast" and target:
        return {
            "columns": [target],
            "columnsType": _CAST_TYPE.get(dtype, "string"),
        }
    if t.transform_type in {"Trim", "Drop"} and target:
        return {"columns": [target]}
    return {}


def _lookup_step(
    spec: DesignSpec,
    job: str,
    t: SpecTransform,
    alias: str,
    extracts: list[dict[str, Any]],
    warnings: list[str],
) -> dict[str, Any] | None:
    m = _LOOKUP_RE.search(t.detail or "")
    if not m:
        return None
    table, col = m.group(1).upper(), m.group(2)
    source = _clean_source(t.source)
    if not source or not t.target:
        return None

    if not any(e["alias"] == table for e in extracts):
        extracts.append(_lookup_extract(table))

    # 目标像代理键，但文档给的列不是键：按字面 join，同时告警。
    if t.target.upper().endswith("_KEY") and not col.upper().endswith(
        ("_KEY", "_ID", "_SK", "_CD", "_CODE")
    ):
        warnings.append(
            f"{job}.{t.target}: Lookup 取的是 {table}.{col}，目标像代理键；"
            "确认是否应取该维表的 SURROGATE_KEY"
        )

    return {
        "transformType": "JoinByExpression",
        "objectNames": [alias, table],
        "joinExpression": f"{alias}.{_q(source)} = {table}.{col}",
        "joinType": "left",
        "columnsToSelect": [f"{alias}.*", f"{table}.{col} AS {t.target}"],
        "aliasResult": alias,
    }


def _doc_steps(
    spec: DesignSpec,
    job: str,
    alias: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    renames: dict[str, str] = {}
    others: list[SpecTransform] = []
    for t in spec.transforms:
        if t.job != job:
            continue
        if t.transform_type == "RenameColumns":
            renames.update(t.params.get("mapColumns") or {})
        else:
            others.append(t)

    steps: list[dict[str, Any]] = []
    if renames:
        steps.append(
            {
                "transformType": "RenameColumns",
                "objectNames": [alias],
                "mapColumns": renames,
                "aliasResult": alias,
            }
        )

    extracts: list[dict[str, Any]] = []
    warnings: list[str] = []
    for t in others:
        if t.transform_type == "JoinByExpression":
            step = _lookup_step(spec, job, t, alias, extracts, warnings)
            if step is not None:
                steps.append(step)
            else:
                warnings.append(f"{job}.{t.target}: Lookup 没有可解析的表/列，已跳过")
            continue

        item: dict[str, Any] = {
            "transformType": t.transform_type,
            "objectNames": list(t.inputs) or [alias],
        }
        item.update(_params_for(spec, job, t))
        item.update(t.params)
        item["aliasResult"] = t.output or alias
        steps.append(item)
    return steps, extracts, warnings


def _load(load: SpecLoad, alias: str) -> dict[str, Any]:
    conn: dict[str, Any] = {
        "credentials": load.credentials or "cos",
        "connector": load.connector or "cos",
        "alias": load.conn_alias or "MARKETING",
        "countRows": False,
        "loadObject": alias,
        "numPartitions": load.partitions or 2,
        "query": load.query,
        "mode": load.mode or "overwrite",
    }
    if load.partition_by:
        conn["partitionBy"] = list(load.partition_by)
    return {
        "metadata": {
            "name": load.metadata_name or load.object_name,
            "documentation": f"{load.object_name} in Eid",
        },
        "schema": _schema(load.columns),
        "connections": [conn],
    }


def _job(
    spec: DesignSpec,
    load: SpecLoad,
    warnings: list[str],
) -> dict[str, Any]:
    extracts = _extract(spec, load.job)
    alias = extracts[0]["alias"] if extracts else "SOURCE"
    steps, extra, warns = _doc_steps(spec, load.job, alias)
    extracts.extend(extra)
    warnings.extend(warns)

    names = [c.name for c in load.columns]
    if "SURROGATE_KEY" in names and not _touches(steps, "SURROGATE_KEY"):
        steps.insert(
            0,
            {
                "transformType": "UniqueID",
                "objectNames": [alias],
                "columns": ["SURROGATE_KEY"],
                "mode": "overwrite",
                "aliasResult": alias,
            },
        )
    if "AUDIT_TIMESTAMP" in names and not _touches(steps, "AUDIT_TIMESTAMP"):
        steps.append(
            {
                "transformType": "CurrentDate",
                "objectNames": [alias],
                "columnName": "AUDIT_TIMESTAMP",
                "level": "now",
                "aliasResult": alias,
            }
        )
    if not any(s["transformType"] == "Select" for s in steps):
        steps.append(
            {
                "transformType": "Select",
                "objectNames": [alias],
                "columns": names,
                "aliasResult": alias,
            }
        )

    return {
        "jobType": load.job,
        "setups": {"size": dict(spec.job_sizes).get(load.job, "M")},
        "extract": extracts,
        "transform": steps,
        "load": _load(load, alias),
    }


def plan(spec: DesignSpec) -> dict[str, Any] | None:
    """认识三表模板就返回完整计划，否则 None。"""
    if spec.profile != "three_table" or not spec.loads:
        return None

    warnings: list[str] = []
    jobs = [_job(spec, load, warnings) for load in spec.loads]
    return {
        "_warnings": warnings,
        "apiVersion": API_VERSION,
        "kind": spec.kind,
        "metadata": {"name": spec.pipeline},
        "spec": {
            "owner": {"name": spec.owner, "github": "", "contact": ""},
            "jobs": jobs,
        },
    }
