"""结构覆盖检查：参数对，不代表该做的都做了。

为什么需要这一层：

    字典（catalog）查的是"写出来的参数对不合法"。
    一个只写了 19 步、但每步参数都合法的产物，字典会给 0 问题。
    实测模型就是这样：9 个数据源、19 个变换、字典全过，
    但其中 4 个数据源一次都没被引用，第二个 job 一个变换都没有。

    这两类错误不需要懂业务就能判：

        空 job          有数据源、有落地，中间一步没写
        未引用的数据源    join 都没写，那个源取来干什么

    它们不是"参数错"，是"结构缺"。分开一层，各自说清楚。

**这一层能被"应付"，不能证明写对了。**

    同一份营销意图文档、同一个模型，实测：

        没有覆盖检查：19 个变换，6 个结构问题
        加上覆盖检查：17 个变换，0 个结构问题

    变换数反而少了 2 个。模型没有被修好，它学会了满足检查：
    给没用的维表加一个 `Trim(objectNames=[...])`（不做 join，只提一下名字），
    给空 job 加一个裸 `Union`（不做去重、不改类型）。

    所以这一层只抓"明显没写"，不保证"写对了"。
    已知家族的正确性靠确定性编译器（plan.py），不靠检查器。
"""

from __future__ import annotations

import re
from typing import Any

from pdc.catalog import Issue
from pdc.models import JobSpec, PipelineFacts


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


def _haystack(job: JobSpec) -> str:
    parts: list[str] = []
    for t in job.transforms:
        parts.extend(t.inputs)
        if t.output:
            parts.append(t.output)
        parts.extend(_flatten(t.detail))
        if t.sql:
            parts.append(t.sql)
    # 直出（extract -> load，没有变换）是合法模式：
    # 真实语料里 4,110 个 job 就是这样。loadObject 引用也算"用了"。
    if job.load:
        if job.load.object_name:
            parts.append(job.load.object_name)
        for obj in job.load.objects:
            if obj.load_object:
                parts.append(obj.load_object)
    return "\n".join(parts)


def _uses(alias: str, blob: str) -> bool:
    # 加词边界：DIM_DUNS 不能匹配 DIM_DUNS_V2。
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])", blob) is not None


def check(facts: PipelineFacts, *, strict: bool = False) -> list[Issue]:
    """检查每条流水线的结构覆盖。

    strict=False 只报"有变换链但源没被用到"——直出 job 合法。
    strict=True 额外报空 job，用于生成期：文档给了源，就不该一步不写。
    """
    out: list[Issue] = []
    for job in facts.jobs:
        if not job.extracts:
            continue
        if not job.transforms:
            if strict:
                out.append(
                    Issue(
                        "C_EMPTY_JOB",
                        f"{job.job_type}: 有 {len(job.extracts)} 个数据源，但没有任何变换",
                        "补上取数之后的处理链；只取不处理等于没写",
                    )
                )
            continue

        # Template 会把整条链藏进模板，看不到引用了哪些源。
        # 这种情况跳过未引用检查，避免误报。
        if any(t.transform_type == "Template" for t in job.transforms):
            continue

        blob = _haystack(job)
        for e in job.extracts:
            if _uses(e.alias, blob):
                continue
            out.append(
                Issue(
                    "C_UNUSED_EXTRACT",
                    f"{job.job_type}: 数据源 {e.alias} 没有被任何变换引用",
                    "要么补上使用它的 join/lookup，要么删掉这个数据源",
                )
            )
    return out


def check_text(text: str, *, strict: bool = False) -> list[Issue]:
    from pdc.parser import PipelineParseError, parse_text

    try:
        return check(parse_text(text), strict=strict)
    except PipelineParseError:
        return []
