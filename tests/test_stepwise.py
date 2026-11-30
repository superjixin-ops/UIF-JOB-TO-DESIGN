"""逐步构建 agent 的测试。

测三件事：
    1. 工具真的改状态（不是让模型写整份 YAML）
    2. 非法步骤会被拒绝：未知 alias、缺必填参数
    3. 循环能从空状态走到 finish
"""

from __future__ import annotations

from pathlib import Path

from pdc.design_reader import DesignSpec, SpecColumn, SpecExtract, SpecLoad
from pdc.stepwise import Builder, run_stepwise


def _spec() -> DesignSpec:
    return DesignSpec(
        pipeline="t",
        kind="FactPipeline",
        jobs=("eid",),
        extracts=(
            SpecExtract(
                job="eid",
                alias="SRC",
                connector="cos",
                credentials="cos",
                query="a/b",
                main_df=True,
            ),
        ),
        loads=(
            SpecLoad(
                job="eid",
                object_name="T",
                query="fact/T",
                columns=(SpecColumn(name="X", data_type="StringType"),),
            ),
        ),
    )


def _builder(
    tmp_path: Path,
    catalog: dict | None = None,
    notes: dict | None = None,
) -> Builder:
    return Builder(
        pipeline="t",
        kind="FactPipeline",
        spec=_spec(),
        catalog=catalog,
        out_dir=tmp_path,
        notes=notes or {},
    )


class TestPlan:
    def test_plan_rejects_missing_column(self, tmp_path) -> None:
        b = _builder(tmp_path)
        res = b.call("set_plan", {"tasks": [{"job": "eid", "op": "build"}]})
        assert "计划漏项" in res["error"]
        assert res["columns"] == ["X"]

    def test_plan_accepts_full_coverage(self, tmp_path) -> None:
        b = _builder(tmp_path)
        res = b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        assert res["tasks"] == 2

    def test_finish_requires_plan(self, tmp_path) -> None:
        b = _builder(tmp_path)
        b.call("add_job", {"jobType": "eid"})
        assert "set_plan" in b.call("finish", {})["error"]


class TestTools:
    def test_happy_path(self, tmp_path) -> None:
        b = _builder(tmp_path)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        assert b.call("add_job", {"jobType": "eid"})["jobs"] == ["eid"]
        assert b.call("add_extract", {
            "job": "eid", "alias": "SRC", "connector": "cos", "main_df": True, "query": "a/b",
        })["extracts"] == 1
        res = b.call("add_transforms", {
            "job": "eid",
            "steps": [
                {
                    "transformType": "Trim",
                    "objectNames": ["SRC"],
                    "aliasResult": "SRC",
                    "params": {"columns": ["X"]},
                }
            ],
        })
        assert res["added"] == 1
        assert res["columns_missing_count"] == 0
        assert b.call("set_load", {"job": "eid", "query": "fact/T"})["columns"] == 1
        done = b.call("finish", {})
        assert done["passed"] is True
        assert Path(done["yaml"]).exists()

    def test_unknown_alias_is_rejected(self, tmp_path) -> None:
        b = _builder(tmp_path)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        res = b.call("add_transforms", {
            "job": "eid",
            "steps": [{"transformType": "Trim", "objectNames": ["TYPO"], "aliasResult": "TYPO"}],
        })
        assert res["added"] == 0
        assert "未知 objectNames" in res["rejected"][0]

    def test_missing_required_param_is_rejected(self, tmp_path) -> None:
        catalog = {
            "transforms": {
                "Trim": {
                    "count": 10,
                    "params": {"columns": {"trust": "required", "rate": 1.0}},
                    "samples": [],
                }
            }
        }
        b = _builder(tmp_path, catalog)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        res = b.call("add_transforms", {
            "job": "eid",
            "steps": [{"transformType": "Trim", "objectNames": ["SRC"], "aliasResult": "SRC"}],
        })
        assert res["added"] == 0
        assert "缺必填参数" in res["rejected"][0]

    def test_unknown_tool_lists_allowed(self, tmp_path) -> None:
        err = _builder(tmp_path).call("remove", {})["error"]
        assert "未知工具" in err
        assert "add_job" in err

    def test_type_info_reads_catalog(self, tmp_path) -> None:
        catalog = {
            "transforms": {
                "Trim": {
                    "count": 10,
                    "params": {"columns": {"trust": "required", "rate": 1.0, "default": None}},
                    "samples": [{"columns": ["X"]}],
                }
            }
        }
        info = _builder(tmp_path, catalog).call("type_info", {"name": "Trim"})
        assert info["count"] == 10
        assert info["params"]["columns"]["trust"] == "required"

    def test_finish_requires_load(self, tmp_path) -> None:
        b = _builder(tmp_path)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        b.call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "Trim",
                "objectNames": ["SRC"],
                "aliasResult": "SRC",
                "params": {"columns": ["X"]},
            }],
        })
        # 计划里的 job 任务要求 load，所以这里卡在计划上
        assert "计划还有" in b.call("finish", {})["error"]


class _Call:
    def __init__(self, name: str, args: dict) -> None:
        self.id = f"call-{name}"
        self.name = name
        self.arguments = args


class _Reply:
    def __init__(self, calls: list[_Call]) -> None:
        self.tool_calls = calls
        self.content = ""
        self.tokens_in = 1
        self.tokens_out = 1


class _FakeLLM:
    name = "fake"

    def __init__(self, script: list[list[_Call]]) -> None:
        self.script = script
        self.i = 0

    def chat(self, messages, tools):
        calls = self.script[self.i] if self.i < len(self.script) else []
        self.i += 1
        return _Reply(calls)


def test_run_stepwise_reaches_finish(tmp_path) -> None:
    llm = _FakeLLM([
        [_Call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})],
        [_Call("add_job", {"jobType": "eid"})],
        [_Call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos", "main_df": True, "query": "a/b"})],
        [_Call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "Trim",
                "objectNames": ["SRC"],
                "aliasResult": "SRC",
                "params": {"columns": ["X"]},
            }],
        })],
        [_Call("set_load", {"job": "eid", "query": "fact/T"})],
        [_Call("finish", {})],
    ])
    result = run_stepwise(llm, type("Req", (), {"prompt": "build"})(), _spec(), out_dir=tmp_path)
    assert result["status"] == "passed"
    assert result["transforms"] == 1
    assert (tmp_path / "t.yaml").exists()


def test_add_job_rejects_unknown(tmp_path) -> None:
    # 模型会把文档名误读成 jobType；不能让它在状态里留垃圾。
    b = _builder(tmp_path)
    b.call("set_plan", {"tasks": [
        {"column": "X", "op": "rename"},
        {"job": "eid", "op": "build"},
    ]})
    res = b.call("add_job", {"jobType": "SparkJob"})
    assert "不在文档里" in res["error"]


def test_remove_job_recovers(tmp_path) -> None:
    b = _builder(tmp_path)
    b.call("set_plan", {"tasks": [
        {"column": "X", "op": "rename"},
        {"job": "eid", "op": "build"},
    ]})
    b.call("add_job", {"jobType": "eid"})
    assert b.call("remove_job", {"job": "eid"})["jobs"] == []


def test_finish_rejects_missing_columns(tmp_path) -> None:
    b = _builder(tmp_path)
    b.call("set_plan", {"tasks": [
        {"column": "X", "op": "rename"},
        {"job": "eid", "op": "build"},
    ]})
    b.call("add_job", {"jobType": "eid"})
    b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
    b.call("add_transforms", {
        "job": "eid",
        "steps": [{"transformType": "Trim", "objectNames": ["SRC"], "aliasResult": "SRC"}],
    })
    b.call("set_load", {"job": "eid", "query": "fact/T"})
    # Trim 没有 columns，目标列 X 没出现 -> 计划里的列任务没完成
    err = b.call("finish", {})["error"]
    assert "计划还有" in err or "目标列" in err


def test_parse_multiple_actions() -> None:
    from pdc.llm import _parse_action

    text = '{"actions": [{"tool": "add_job", "args": {"jobType": "eid"}}, {"tool": "state", "args": {}}]}'
    calls = _parse_action(text)
    assert [c.name for c in calls] == ["add_job", "state"]



class TestDepth:
    def test_min_steps_from_numbered_note(self, tmp_path) -> None:
        b = _builder(tmp_path, notes={"X": "1. find\n2. score\n3. pick"})
        assert b._min_steps("X") == 3

    def test_min_steps_from_keywords(self, tmp_path) -> None:
        b = _builder(tmp_path, notes={"X": "join with A, then lookup B and max(date)"})
        assert b._min_steps("X") >= 2

    def test_underbuilt_is_reported(self, tmp_path) -> None:
        b = _builder(tmp_path, notes={"X": "1. find\n2. score\n3. pick"})
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "join+score"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        b.call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "Trim",
                "objectNames": ["SRC"],
                "aliasResult": "SRC",
                "params": {"columns": ["X"]},
            }],
        })
        progress = b._progress()
        assert progress["columns_underbuilt_count"] == 1
        assert progress["columns_underbuilt"][0]["need"] == 3

    def test_underbuilt_clears(self, tmp_path) -> None:
        b = _builder(tmp_path, notes={"X": "1. find\n2. score\n3. pick"})
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "join+score"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        for ttype, params in (
            ("Trim", {"columns": ["X"]}),
            ("AddColumns", {"columns": ["X"], "value": "lit(1)"}),
            ("FillNA", {"columns": ["X"], "value": "Unassigned"}),
        ):
            b.call("add_transforms", {
                "job": "eid",
                "steps": [{
                    "transformType": ttype,
                    "objectNames": ["SRC"],
                    "aliasResult": "SRC",
                    "params": params,
                }],
            })
        assert b._progress()["columns_underbuilt_count"] == 0


class TestParamGuard:
    def _ready(self, tmp_path, catalog=None):
        b = _builder(tmp_path, catalog)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        return b

    def test_unknown_param_rejected_at_add_time(self, tmp_path) -> None:
        # 实测模型给 UniqueID 写了 outputColumn；等 check 再报就晚了，
        # 它没有改/删的工具，只能反复 finish。
        catalog = {
            "transforms": {
                "UniqueID": {
                    "count": 10,
                    "params": {
                        "columns": {"trust": "required", "rate": 1.0},
                        "mode": {"trust": "conventional", "rate": 0.9},
                    },
                    "samples": [],
                }
            }
        }
        b = self._ready(tmp_path, catalog)
        res = b.call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "UniqueID",
                "objectNames": ["SRC"],
                "aliasResult": "SRC",
                "params": {"columns": ["X"], "outputColumn": "Y"},
            }],
        })
        assert res["added"] == 0
        assert "未知参数" in res["rejected"][0]
        assert "outputColumn" in res["rejected"][0]

    def test_remove_transform_recovers(self, tmp_path) -> None:
        b = self._ready(tmp_path)
        b.call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "Trim",
                "objectNames": ["SRC"],
                "aliasResult": "SRC",
                "params": {"columns": ["X"]},
            }],
        })
        res = b.call("remove_transform", {"job": "eid", "index": 1})
        assert res["removed"] == "Trim"
        assert res["transforms"] == 0

    def test_remove_transform_index_bounds(self, tmp_path) -> None:
        b = self._ready(tmp_path)
        assert "越界" in b.call("remove_transform", {"job": "eid", "index": 1})["error"]


class TestAliasCasing:
    def _ready(self, tmp_path):
        b = _builder(tmp_path)
        b.call("set_plan", {"tasks": [
            {"column": "X", "op": "rename"},
            {"job": "eid", "op": "build"},
        ]})
        b.call("add_job", {"jobType": "eid"})
        return b

    def test_lowercase_table_becomes_upper_snake(self, tmp_path) -> None:
        b = self._ready(tmp_path)
        b.call("add_extract", {
            "job": "eid",
            "alias": "marketing_spend_line_item_dimension",
            "connector": "cos",
        })
        assert b.jobs["eid"].extracts[-1]["alias"] == "MARKETING_SPEND_LINE_ITEM_DIMENSION"

    def test_references_resolve_case_insensitively(self, tmp_path) -> None:
        b = self._ready(tmp_path)
        b.call("add_extract", {"job": "eid", "alias": "SRC", "connector": "cos"})
        b.call("add_extract", {
            "job": "eid",
            "alias": "marketing_spend_line_item_dimension",
            "connector": "cos",
        })
        res = b.call("add_transforms", {
            "job": "eid",
            "steps": [{
                "transformType": "JoinByExpression",
                "objectNames": ["SRC", "marketing_spend_line_item_dimension"],
                "aliasResult": "SRC",
                "params": {
                    "joinExpression": "SRC.ID = marketing_spend_line_item_dimension.ID",
                    "columnsToSelect": ["SRC.*"],
                },
            }],
        })
        assert res["added"] == 1
        assert b.jobs["eid"].transforms[-1]["objectNames"] == [
            "SRC",
            "MARKETING_SPEND_LINE_ITEM_DIMENSION",
        ]

    def test_dotted_alias_is_preserved(self, tmp_path) -> None:
        b = self._ready(tmp_path)
        b.call("add_extract", {
            "job": "eid",
            "alias": "COUNTRY_CODE_REF.CSV",
            "connector": "box",
        })
        assert b.jobs["eid"].extracts[-1]["alias"] == "COUNTRY_CODE_REF.CSV"
        assert b._resolve("country_code_ref.csv") == "COUNTRY_CODE_REF.CSV"
