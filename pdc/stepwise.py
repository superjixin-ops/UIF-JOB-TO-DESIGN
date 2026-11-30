"""逐步构建 pipeline 的 agent。

为什么不是一次生成整份 YAML：

    71 个变换 = 71 个决策。一次生成等于让模型同时做 71 个决策，
    漏一个整份就废。实测：159k token、19 个变换、6 个结构缺口。

    这里把生成拆成工具调用：一次 1-3 个变换，每步都有反馈。
    **模型仍然做所有决策**；harness 只负责状态、校验、装配。

    和确定性编译器的区别：
        编译器：规则写死，模型不参与。
        stepwise：模型决定每一步，编译器那套规则退化成"裁判和基线"。

工具：
    add_job / add_extract / add_transforms / set_load
    type_info / list_types / state / check / finish
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pdc import emit
from pdc.catalog import check as catalog_check
from pdc.catalog import load_default
from pdc.coverage import check as coverage_check
from pdc.parser import parse_text
from pdc.profiles import API_VERSION
from pdc.spec_validator import validate_text

STEPWISE_SYSTEM = """你是 pipeline 构建 agent。你通过工具一步一步构建 YAML，不要一次性写整份。

工作方式：
0. **第一步必须 set_plan**：每个目标列、每个辅助数据源、每个 job 各一条任务。
   set_plan 会拒绝漏项——先想清楚每列怎么来，再动手。
1. 然后 add_job 建 job，再 add_extract 声明数据源。
2. 按目标列逐个加变换，一次 add_transforms 写 1-3 步。
3. 不确定参数时调用 type_info 查这个类型要什么。
4. 每写几批调用 state：它会告诉你还缺哪些列、哪些源没用、
   哪些复杂列的步数不够（need 是从文档段落推出来的）。
5. 全部写完后 set_load，再 finish。

硬规则：
- objectNames 只能用已经声明过的 alias，或 "SOURCE"（上一个变换的输出）。
- 不要编造列名。列名只能来自文档或 type_info 的例子。
- 目标列必须全部出现在某个变换里；辅助数据源必须被某个 join/SQL 用到。
- finish 不过就把错误清单读完再改，不要重复提交同一份。
"""


def _tool(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required or [],
            },
        },
    }


TOOLS = [
    _tool(
        "add_job",
        "新建一个 job。jobType 必须来自文档。",
        {
            "jobType": {"type": "string"},
            "size": {"type": "string", "description": "T/S/M/L/XL，默认 M"},
        },
        ["jobType"],
    ),
    _tool(
        "set_plan",
        "第一步：为每个目标列、每个辅助数据源、每个 job 各写一条任务。漏项会被拒绝。",
        {
            "tasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "column": {"type": "string"},
                        "source": {"type": "string"},
                        "job": {"type": "string"},
                        "op": {"type": "string", "description": "rename/join/case_when/hash/..."},
                        "note": {"type": "string"},
                    },
                    "required": ["op"],
                },
            }
        },
        ["tasks"],
    ),
    _tool(
        "remove_job",
        "删掉一个空 job（没有源、没有变换、没有 load）。建错了用它恢复。",
        {"job": {"type": "string"}},
        ["job"],
    ),
    _tool(
        "add_extract",
        "声明一个数据源。alias 之后可以在 objectNames 里引用。",
        {
            "job": {"type": "string"},
            "alias": {"type": "string"},
            "connector": {"type": "string"},
            "credentials": {"type": "string"},
            "main_df": {"type": "boolean"},
            "query": {"type": "string"},
            "file_name": {"type": "string"},
            "basePath": {"type": "string"},
            "conn_alias": {"type": "string"},
            "key_name": {"type": "string"},
            "natural_key": {"type": "array", "items": {"type": "string"}},
            "flags": {"type": "object"},
        },
        ["job", "alias", "connector"],
    ),
    _tool(
        "add_transforms",
        "往一个 job 追加 1-3 个变换。params 是平铺的参数（columns/value/whereClause...）。",
        {
            "job": {"type": "string"},
            "steps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "transformType": {"type": "string"},
                        "objectNames": {"type": "array", "items": {"type": "string"}},
                        "aliasResult": {"type": "string"},
                        "params": {"type": "object"},
                    },
                    "required": ["transformType", "objectNames"],
                },
            },
        },
        ["job", "steps"],
    ),
    _tool(
        "remove_transform",
        "删掉一个变换（index 从 1 开始）。加错了用它回滚，不要反复 finish。",
        {"job": {"type": "string"}, "index": {"type": "integer"}},
        ["job", "index"],
    ),
    _tool(
        "set_load",
        "设置落地。schema 由文档契约自动带，不需要你写列。",
        {
            "job": {"type": "string"},
            "query": {"type": "string"},
            "object_name": {"type": "string"},
            "metadata_name": {"type": "string"},
            "connector": {"type": "string"},
            "credentials": {"type": "string"},
            "mode": {"type": "string"},
            "num_partitions": {"type": "integer"},
            "partition_by": {"type": "array", "items": {"type": "string"}},
            "conn_alias": {"type": "string"},
        },
        ["job", "query"],
    ),
    _tool(
        "type_info",
        "查一个变换类型：必填参数、默认值、真实例子。",
        {"name": {"type": "string"}},
        ["name"],
    ),
    _tool(
        "list_types",
        "按关键词列出变换类型（按语料出现次数排序）。",
        {"keyword": {"type": "string"}},
    ),
    _tool("state", "当前进度：每个 job 几个变换、哪些列还没生成、哪些源还没用。", {}),
    _tool("check", "用结构校验 + 字典 + 覆盖检查当前状态。", {}),
    _tool("finish", "装配 YAML、跑完整校验、交付。", {}),
]


def _flatten(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_flatten(item))
        return out
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            out.append(str(key))
            out.extend(_flatten(item))
        return out
    return [str(value)]


@dataclass
class JobState:
    job_type: str
    size: str = "M"
    extracts: list[dict] = field(default_factory=list)
    transforms: list[dict] = field(default_factory=list)
    load: dict | None = None

    def aliases(self) -> set[str]:
        out = {str(e["alias"]) for e in self.extracts}
        out.update(
            str(t["aliasResult"]) for t in self.transforms if t.get("aliasResult")
        )
        return out


@dataclass
class Builder:
    pipeline: str
    kind: str
    spec: Any
    catalog: dict | None
    out_dir: Path
    jobs: dict[str, JobState] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    # 原始写法 -> 规范 alias。模型会把维表名写成小写，平台要 UPPER_SNAKE。
    alias_map: dict[str, str] = field(default_factory=dict)
    plan: list[dict] = field(default_factory=list)
    finished: bool = False
    text: str = ""
    issues: list[dict] = field(default_factory=list)

    # ---------------- 工具 ----------------
    def call(self, name: str, args: dict) -> dict:
        # 没计划不许改状态。只读工具（state/type_info/list_types）放行。
        if not self.plan and name in {
            "add_job",
            "add_extract",
            "add_transforms",
            "remove_transform",
            "remove_job",
            "set_load",
            "finish",
        }:
            return {
                "error": "先调用 set_plan；需要了解情况可以先用 state / type_info / list_types"
            }

        fn: Callable[..., dict] | None = getattr(self, f"_tool_{name}", None)
        if fn is None:
            allowed = sorted(
                k[len("_tool_") :]
                for k in dir(self)
                if k.startswith("_tool_")
            )
            return {"error": f"未知工具 {name}；可用工具 {allowed}"}
        try:
            return fn(**args)
        except TypeError as exc:
            return {"error": f"参数不对: {exc}"}

    def _tool_add_job(self, jobType: str, size: str = "M") -> dict:
        if jobType in self.jobs:
            return {"error": f"job {jobType} 已存在"}
        if jobType not in self.spec.jobs:
            return {
                "error": f"job {jobType} 不在文档里；只能建 {list(self.spec.jobs)}"
            }
        self.jobs[jobType] = JobState(job_type=jobType, size=size)
        return {"jobs": list(self.jobs)}

    @staticmethod
    def _canon(name: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", str(name)).strip("_").upper()

    def _resolve(self, name: str) -> str:
        """把模型写的 alias 解析成实际存的那个。

        小写维表名会被 add_extract 转成大写；模型后续还用原文引用，
        这里按大小写无关 + 规范化两路匹配。
        """
        for st in self.jobs.values():
            if name in st.aliases():
                return name
        upper = name.upper()
        for st in self.jobs.values():
            if upper in st.aliases():
                return upper
        return self.alias_map.get(self._canon(name), name)

    def _required_columns(self) -> list[str]:
        out: list[str] = []
        for job in self.spec.jobs:
            for col in self.spec.columns_of(job):
                if col.name not in out:
                    out.append(col.name)
        return out

    def _required_sources(self) -> list[str]:
        return [e.alias for e in self.spec.extracts if not e.main_df]

    def _required_jobs(self) -> list[str]:
        return list(self.spec.jobs)

    def _min_steps(self, column: str) -> int:
        """复杂列要几步。从文档原文推，不写死业务规则。

        编号步骤（1. 2. 3.）-> 按条数；
        多个硬关键词（join/lookup/hash/rank...）-> 2 起；
        长段落 -> 2 起；其余 1 步。
        """
        note = self.notes.get(column, "")
        if not note:
            return 1
        numbered = len(re.findall(r"(?:^|\n)\s*\d+[\.\)]", note))
        if numbered >= 2:
            return min(numbered, 5)
        low = note.lower()
        hard = sum(
            1
            for k in (
                "join", "lookup", "case when", "hash", "md5", "max(",
                "rank", "score", "dedup", "maximum",
            )
            if k in low
        )
        if hard >= 2:
            return min(2 + hard // 2, 4)
        return 2 if len(note) > 200 else 1

    def _column_hits(self, name: str) -> int:
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])"
        hits = 0
        for st in self.jobs.values():
            for t in st.transforms:
                if re.search(pattern, json.dumps(t, ensure_ascii=False, default=str)):
                    hits += 1
        return hits

    def _column_seen(self, name: str) -> bool:
        return self._column_hits(name) > 0

    def _source_seen(self, alias: str) -> bool:
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])"
        for st in self.jobs.values():
            blob = json.dumps(st.transforms, ensure_ascii=False, default=str)
            blob += json.dumps(st.load or {}, ensure_ascii=False, default=str)
            if re.search(pattern, blob):
                return True
        return False

    def _task_done(self, task: dict) -> bool:
        if task.get("column"):
            return self._column_seen(str(task["column"]))
        if task.get("source"):
            return self._source_seen(str(task["source"]))
        if task.get("job"):
            st = self.jobs.get(str(task["job"]))
            return bool(st and st.load)
        return False

    def _plan_progress(self) -> dict:
        if not self.plan:
            return {}
        done = sum(1 for t in self.plan if self._task_done(t))
        open_items = [t for t in self.plan if not self._task_done(t)]
        return {
            "plan_total": len(self.plan),
            "plan_done": done,
            "plan_open": open_items[:10],
            "plan_open_count": len(open_items),
        }

    def _tool_set_plan(self, tasks: list[dict]) -> dict:
        if self.plan:
            return {"error": "计划已经设置过，不能改；继续执行"}
        norm: list[dict] = []
        for task in tasks:
            item = {
                k: str(v)
                for k, v in task.items()
                if k in ("column", "source", "job", "op", "note") and v
            }
            if not item.get("op") or not any(item.get(k) for k in ("column", "source", "job")):
                return {"error": f"任务格式不对: {task}"}
            norm.append(item)

        have_cols = {t["column"] for t in norm if t.get("column")}
        have_srcs = {t["source"] for t in norm if t.get("source")}
        have_jobs = {t["job"] for t in norm if t.get("job")}
        missing = {
            "columns": [c for c in self._required_columns() if c not in have_cols],
            "sources": [s for s in self._required_sources() if s not in have_srcs],
            "jobs": [j for j in self._required_jobs() if j not in have_jobs],
        }
        if any(missing.values()):
            return {
                "error": "计划漏项，补全后重新 set_plan",
                **{k: v[:12] for k, v in missing.items() if v},
            }
        self.plan = norm
        return {"tasks": len(norm), "next": "add_job / add_extract"}

    def _tool_remove_job(self, job: str) -> dict:
        st = self.jobs.get(job)
        if st is None:
            return {"error": f"没有 job {job}"}
        if st.extracts or st.transforms or st.load:
            return {"error": f"job {job} 不是空的，不能删"}
        del self.jobs[job]
        return {"jobs": list(self.jobs)}

    def _tool_add_extract(
        self,
        job: str,
        alias: str,
        connector: str,
        credentials: str = "",
        main_df: bool = False,
        query: str = "",
        file_name: str = "",
        basePath: str = "",
        conn_alias: str = "",
        key_name: str = "",
        natural_key: list[str] | None = None,
        flags: dict | None = None,
    ) -> dict:
        st = self.jobs.get(job)
        if st is None:
            return {"error": f"没有 job {job}，先 add_job"}
        # 全小写的表名转 UPPER_SNAKE；已经是 SOURCE / COUNTRY_CODE_REF.CSV 的不动。
        canonical = alias.upper() if re.fullmatch(r"[a-z0-9_]+", alias) else alias
        if any(e["alias"] == canonical for e in st.extracts):
            return {"error": f"alias {canonical} 已存在"}
        self.alias_map[self._canon(alias)] = canonical
        self.alias_map[self._canon(canonical)] = canonical

        conn: dict[str, Any] = {
            "credentials": credentials or connector,
            "connector": connector,
        }
        for key, value in (
            ("query", query),
            ("file_name", file_name),
            ("basePath", basePath),
            ("alias", conn_alias),
            ("keyName", key_name),
            ("naturalKey", natural_key),
            ("requestFlags", flags),
        ):
            if value:
                conn[key] = value

        st.extracts.append(
            {
                "extractType": "default",
                "alias": canonical,
                "main_df": main_df,
                "connections": [conn],
            }
        )
        return {"extracts": len(st.extracts)}

    def _tool_add_transforms(self, job: str, steps: list[dict]) -> dict:
        st = self.jobs.get(job)
        if st is None:
            return {"error": f"没有 job {job}"}
        if not steps:
            return {"error": "steps 为空"}

        known = st.aliases() | {"SOURCE"}
        added, rejected = 0, []
        for step in steps:
            ttype = str(step.get("transformType") or "")
            objects = [self._resolve(str(x)) for x in (step.get("objectNames") or [])]
            params = step.get("params") or {}
            alias = step.get("aliasResult")

            if not ttype:
                rejected.append("缺 transformType")
                continue
            bad = [x for x in objects if x not in known]
            if bad:
                rejected.append(f"{ttype}: 未知 objectNames {bad}；可用 {sorted(known)[:8]}")
                continue

            if self.catalog:
                card = (self.catalog.get("transforms") or {}).get(ttype)
                if card is None:
                    rejected.append(f"{ttype}: 字典里没有这个类型")
                    continue
                required = [
                    p
                    for p, m in (card.get("params") or {}).items()
                    if m.get("trust") == "required"
                ]
                present = set(params) | {"objectNames"}
                if alias:
                    present.add("aliasResult")
                missing = [p for p in required if p not in present]
                if missing:
                    rejected.append(f"{ttype}: 缺必填参数 {missing}")
                    continue
                allowed = set(card.get("params") or {}) | {
                    "objectNames",
                    "aliasResult",
                }
                unknown = [k for k in params if k not in allowed]
                if unknown:
                    rejected.append(
                        f"{ttype}: 未知参数 {unknown}；可用 {sorted(allowed)}"
                    )
                    continue

            item: dict[str, Any] = {"transformType": ttype, "objectNames": objects}
            item.update(params)
            item["aliasResult"] = alias or (objects[0] if objects else "SOURCE")
            st.transforms.append(item)
            added += 1

        progress = self._progress()
        return {
            "added": added,
            "rejected": rejected,
            "transforms": len(st.transforms),
            **progress,
        }

    def _tool_remove_transform(self, job: str, index: int) -> dict:
        st = self.jobs.get(job)
        if st is None:
            return {"error": f"没有 job {job}"}
        if index < 1 or index > len(st.transforms):
            return {"error": f"index 越界：1..{len(st.transforms)}"}
        removed = st.transforms.pop(index - 1)
        return {
            "removed": removed.get("transformType"),
            "transforms": len(st.transforms),
        }

    def _tool_set_load(
        self,
        job: str,
        query: str,
        object_name: str = "",
        metadata_name: str = "",
        connector: str = "cos",
        credentials: str = "cos",
        mode: str = "overwrite",
        num_partitions: int = 2,
        partition_by: list[str] | None = None,
        conn_alias: str = "MARKETING",
    ) -> dict:
        st = self.jobs.get(job)
        if st is None:
            return {"error": f"没有 job {job}"}

        columns = self.spec.columns_of(job)
        if not columns:
            # job 名可能和文档里的不一样（模型自己起的），退到第一个有列的 job。
            for candidate in self.spec.jobs:
                columns = self.spec.columns_of(candidate)
                if columns:
                    break
        schema = [
            {
                "columnName": c.name,
                "dataType": c.data_type,
                **(
                    {"dataTypeArgs": {"precision": c.precision_num}}
                    if c.precision_num is not None
                    else {}
                ),
                "nullAble": c.nullable,
            }
            for c in columns
        ]
        conn: dict[str, Any] = {
            "credentials": credentials,
            "connector": connector,
            "alias": conn_alias,
            "mode": mode,
            "query": query,
            "numPartitions": num_partitions,
        }
        if object_name:
            conn["loadObject"] = self._resolve(object_name)
        if partition_by:
            conn["partitionBy"] = partition_by
        st.load = {
            "metadata": {
                "name": metadata_name or self.pipeline.replace("-", "_").upper(),
                "documentation": metadata_name or self.pipeline,
            },
            "schema": schema,
            "connections": [conn],
        }
        return {"load": True, "columns": len(schema)}

    def _tool_type_info(self, name: str) -> dict:
        if not self.catalog:
            return {"error": "没有字典"}
        card = (self.catalog.get("transforms") or {}).get(name)
        if card is None:
            return {"error": f"字典里没有 {name}"}
        params = {
            p: {
                "trust": m.get("trust"),
                "rate": m.get("rate"),
                "default": m.get("default"),
            }
            for p, m in (card.get("params") or {}).items()
        }
        return {
            "count": card.get("count"),
            "params": params,
            "examples": (card.get("samples") or [])[:1],
        }

    def _tool_list_types(self, keyword: str = "") -> dict:
        if not self.catalog:
            return {"error": "没有字典"}
        cards = self.catalog.get("transforms") or {}
        rows = sorted(cards.items(), key=lambda kv: -int(kv[1].get("count") or 0))
        names = [
            {"type": n, "count": c.get("count")}
            for n, c in rows
            if not keyword or keyword.lower() in n.lower()
        ]
        if not names:
            # 模型经常拿 "Job"/"SparkJob" 这种 YAML 键当类型查。
            # 返回空列表会让它换个词继续查，浪费一轮。
            return {
                "types": [{"type": n, "count": c.get("count")} for n, c in rows[:10]],
                "note": f"没有匹配 {keyword!r}；这是 Top 10 变换类型",
            }
        return {"types": names[:20]}

    def _tool_state(self) -> dict:
        return {
            "jobs": [
                {
                    "jobType": st.job_type,
                    "extracts": len(st.extracts),
                    "transforms": len(st.transforms),
                    "load": bool(st.load),
                }
                for st in self.jobs.values()
            ],
            **self._progress(),
            **self._plan_progress(),
        }

    def _tool_check(self) -> dict:
        text = emit.dump(self.assemble())
        issues = self._validate(text)
        return {"passed": not issues, "issues": issues}

    def _tool_finish(self) -> dict:
        if not self.plan:
            return {"error": "先调用 set_plan，把每列/每源/每个 job 的计划写出来"}
        open_items = [t for t in self.plan if not self._task_done(t)]
        if open_items:
            return {
                "error": f"计划还有 {len(open_items)} 项没完成",
                "open": open_items[:10],
            }
        if not self.jobs:
            return {"error": "还没有 job"}
        junk = [
            j
            for j, st in self.jobs.items()
            if not st.extracts and not st.transforms
        ]
        if junk:
            return {
                "error": f"这些 job 是空的（没有源也没有变换）: {junk}；用 remove_job 删掉"
            }
        missing_load = [j for j, st in self.jobs.items() if not st.load]
        if missing_load:
            return {"error": f"这些 job 还没 set_load: {missing_load}"}
        progress = self._progress()
        if progress.get("columns_missing_count"):
            return {
                "error": f"还有 {progress['columns_missing_count']} 个目标列没有出现在任何变换里",
                "columns_missing": progress.get("columns_missing"),
            }
        # 步数不够只提示，不阻断。
        # 实测按"提到这一列的变换数"计数会被一个宽 SparkSql 绕过，
        # 强行当门禁只会让模型拆出更多无意义的步骤。

        text = emit.dump(self.assemble())
        issues = self._validate(text)
        if issues:
            return {"passed": False, "issues": issues}
        path = self.out_dir / f"{self.pipeline}.yaml"
        path.write_text(text, encoding="utf-8")
        self.finished = True
        self.text = text
        return {"passed": True, "yaml": str(path)}

    # ---------------- 装配 / 校验 ----------------
    def assemble(self) -> dict:
        return {
            "apiVersion": API_VERSION,
            "kind": self.kind,
            "metadata": {"name": self.pipeline},
            "spec": {
                "owner": {"name": "", "github": "", "contact": ""},
                "jobs": [
                    {
                        "jobType": st.job_type,
                        "setups": {"size": st.size},
                        "extract": st.extracts,
                        "transform": st.transforms,
                        "load": st.load,
                    }
                    for st in self.jobs.values()
                ],
            },
        }

    def _validate(self, text: str) -> list[dict]:
        issues = [
            {"code": i.code, "message": i.message}
            for i in validate_text(text)
            if i.severity == "error"
        ]
        try:
            facts = parse_text(text)
        except Exception as exc:  # noqa: BLE001 - 结构错误要原样给模型
            issues.append({"code": "E_PARSE", "message": str(exc)})
            return issues
        if self.catalog:
            issues.extend(
                {"code": i.code, "message": i.message}
                for i in catalog_check(facts, self.catalog)
            )
        issues.extend(
            {"code": i.code, "message": i.message}
            for i in coverage_check(facts, strict=True)
        )
        return issues

    def _progress(self) -> dict:
        columns = self._required_columns()
        if not columns:
            return {}

        seen: set[str] = set()
        for st in self.jobs.values():
            blob: list[str] = []
            for t in st.transforms:
                blob.extend(t.get("objectNames") or [])
                blob.extend(_flatten({k: v for k, v in t.items() if k not in {"transformType", "objectNames"}}))
            text = "\n".join(blob)
            for c in columns:
                if re.search(rf"(?<![A-Za-z0-9_]){re.escape(c)}(?![A-Za-z0-9_])", text):
                    seen.add(c)

        unused: list[str] = []
        for st in self.jobs.values():
            if not st.transforms:
                continue
            payload = json.dumps(st.transforms, ensure_ascii=False, default=str)
            payload += json.dumps(st.load or {}, ensure_ascii=False, default=str)
            unused.extend(
                e["alias"]
                for e in st.extracts
                if not re.search(
                    rf"(?<![A-Za-z0-9_]){re.escape(str(e['alias']))}(?![A-Za-z0-9_])",
                    payload,
                )
            )

        missing = [c for c in columns if c not in seen]
        underbuilt = [
            {"column": c, "have": self._column_hits(c), "need": self._min_steps(c)}
            for c in columns
            if self._column_hits(c) < self._min_steps(c)
        ]
        return {
            "columns_total": len(columns),
            "columns_missing": missing[:10],
            "columns_missing_count": len(missing),
            "columns_underbuilt": underbuilt[:10],
            "columns_underbuilt_count": len(underbuilt),
            "unused_extracts": unused[:10],
        }


def run_stepwise(
    llm: Any,
    req: Any,
    spec: Any,
    *,
    out_dir: Path,
    max_steps: int = 80,
    budget: int | None = None,
    tracer: Any = None,
) -> dict:
    """逐步构建循环。终止条件：finish 通过，或步数/预算用尽。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    catalog = load_default()
    builder = Builder(
        pipeline=spec.pipeline,
        kind=spec.kind,
        spec=spec,
        catalog=catalog,
        out_dir=out_dir,
        notes=dict((getattr(spec, "facts", None) or {}).get("notes") or {}),
    )

    goal = (
        f"按下面的需求构建 pipeline。\n"
        f"job 顺序：{' -> '.join(spec.jobs)}\n\n"
        f"{req.prompt}\n\n"
        f"先 add_job / add_extract，再逐步 add_transforms，最后 set_load + finish。"
    )
    messages: list[dict] = [
        {"role": "system", "content": STEPWISE_SYSTEM},
        {"role": "user", "content": goal},
    ]

    spent = 0
    last_issue_key: tuple[str, ...] = ()
    stuck = 0
    unknown_tools = 0
    for step in range(max_steps):
        try:
            reply = llm.chat(messages, TOOLS)
        except Exception as exc:  # noqa: BLE001 - 模型/CLI 失败要原样报出来
            return {
                "status": "error",
                "steps": step,
                "tokens": spent,
                "message": f"{type(exc).__name__}: {exc}",
            }
        spent += int(getattr(reply, "tokens_in", 0)) + int(getattr(reply, "tokens_out", 0))
        if tracer is not None:
            tracer.record(
                "llm",
                getattr(llm, "name", "llm"),
                input=messages[-1].get("content", "")[:1000],
                output=reply.content,
                tokens_in=getattr(reply, "tokens_in", 0),
                tokens_out=getattr(reply, "tokens_out", 0),
            )
        if budget and spent > budget:
            return {"status": "budget_exceeded", "steps": step, "tokens": spent}

        calls = list(reply.tool_calls)
        if not calls:
            messages.append({"role": "assistant", "content": reply.content})
            messages.append(
                {
                    "role": "user",
                    "content": "请继续调用工具：add_transforms / state / finish。",
                }
            )
            continue

        messages.append(
            {
                "role": "assistant",
                "content": reply.content,
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {
                            "name": c.name,
                            "arguments": json.dumps(c.arguments, ensure_ascii=False),
                        },
                    }
                    for c in calls
                ],
            }
        )
        for call in calls:
            result = builder.call(call.name, call.arguments)
            if "error" in result:
                brief = f"ERROR {result['error']}"
            elif "added" in result:
                brief = (
                    f"加了 {result['added']} 步，共 {result['transforms']} 步，"
                    f"缺列 {result.get('columns_missing_count', '?')}，"
                    f"未用源 {len(result.get('unused_extracts') or [])}"
                )
            elif "tasks" in result:
                brief = f"计划 {result['tasks']} 项"
            elif result.get("passed"):
                brief = "通过"
            else:
                brief = json.dumps(result, ensure_ascii=False)[:120]
            print(f"[step {step + 1}] {call.name}: {brief}", file=sys.stderr, flush=True)
            payload = json.dumps(result, ensure_ascii=False, default=str)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "name": call.name,
                    "content": payload[:8000],
                }
            )
            if tracer is not None:
                tracer.record("tool", call.name, input=call.arguments, output=result)

            if str(result.get("error", "")).startswith("未知工具"):
                unknown_tools += 1
                if unknown_tools >= 3:
                    return {
                        "status": "stuck",
                        "steps": step + 1,
                        "tokens": spent,
                        "message": "连续 3 次调用不存在的工具；可用工具在 error 里",
                    }
            else:
                unknown_tools = 0

            # 卡住检测：连续 3 次同一组问题，直接停。
            # 实测模型会对着"连接器不合法"反复 finish，烧掉 100 万 token。
            issues = result.get("issues") or []
            if result.get("passed") is False and issues:
                key = tuple(sorted(str(i.get("code")) for i in issues))
                if key == last_issue_key:
                    stuck += 1
                else:
                    last_issue_key, stuck = key, 1
                if stuck >= 3:
                    return {
                        "status": "stuck",
                        "steps": step + 1,
                        "tokens": spent,
                        "issues": issues,
                    }

        if builder.finished:
            return {
                "status": "passed",
                "steps": step + 1,
                "tokens": spent,
                "yaml": str(out_dir / f"{spec.pipeline}.yaml"),
                "transforms": sum(len(st.transforms) for st in builder.jobs.values()),
            }

    return {
        "status": "step_limit",
        "steps": max_steps,
        "tokens": spent,
        "transforms": sum(len(st.transforms) for st in builder.jobs.values()),
    }
