"""三表模板编译器的测试。

为什么需要这组：

    三表模板是"正常文档"的主力。它必须**确定性**：
    0 token、可回归、schema 逐列一致。
    模型路径只负责文档里没写死的业务规则。
"""

from __future__ import annotations

from pdc.design_reader import DesignSpec, SpecColumn, SpecExtract, SpecLoad, SpecTransform
from pdc.plan_three_table import plan


def _spec() -> DesignSpec:
    columns = (
        SpecColumn(name="ID", data_type="IntegerType"),
        SpecColumn(name="X_KEY", data_type="IntegerType"),
        SpecColumn(name="SURROGATE_KEY", data_type="IntegerType"),
        SpecColumn(name="AUDIT_TIMESTAMP", data_type="TimestampType"),
    )
    return DesignSpec(
        pipeline="dim-t",
        kind="DimensionPipeline",
        jobs=("eid", "dm"),
        job_sizes=(("eid", "M"), ("dm", "M")),
        extracts=(
            SpecExtract(
                job="eid",
                alias="SOURCE",
                connector="cos",
                credentials="cos",
                query="landing/dim_t",
                main_df=True,
            ),
            SpecExtract(
                job="dm",
                alias="EID_SOURCE",
                connector="cos",
                credentials="cos",
                query="fact/DIM_T_EID",
                main_df=True,
            ),
        ),
        transforms=(
            SpecTransform(
                job="eid",
                step=1,
                transform_type="RenameColumns",
                inputs=("SOURCE",),
                output="SOURCE",
                params={"mapColumns": {"SRC_ID": "ID"}},
                target="ID",
                source="SRC_ID",
            ),
            SpecTransform(
                job="eid",
                step=2,
                transform_type="JoinByExpression",
                inputs=("SOURCE",),
                output="SOURCE",
                detail="Simple Movement and Lookup from DIM_X.CODE",
                target="X_KEY",
                source="X_CODE",
            ),
            SpecTransform(
                job="dm",
                step=1,
                transform_type="RenameColumns",
                inputs=("EID_SOURCE",),
                output="EID_SOURCE",
                params={"mapColumns": {"ID": "ID"}},
                target="ID",
                source="ID",
            ),
        ),
        loads=(
            SpecLoad(
                job="eid",
                object_name="DIM_T_EID",
                query="fact/DIM_T_EID",
                columns=columns,
            ),
            SpecLoad(
                job="dm",
                object_name="DIM_T",
                query="fact/DIM_T",
                metadata_name="DIM_T",
                columns=columns,
            ),
        ),
        profile="three_table",
    )


class TestPlan:
    def test_unknown_profile_returns_none(self) -> None:
        spec = _spec()
        assert plan(DesignSpec(**{**spec.__dict__, "profile": ""})) is None

    def test_two_jobs_and_lookup_extract(self) -> None:
        built = plan(_spec())
        assert built is not None
        eid, dm = built["spec"]["jobs"]
        assert eid["jobType"] == "eid"
        assert [e["alias"] for e in eid["extract"]] == ["SOURCE", "DIM_X"]
        assert [e["alias"] for e in dm["extract"]] == ["EID_SOURCE"]

    def test_lookup_becomes_real_join(self) -> None:
        built = plan(_spec())
        assert built is not None
        eid = built["spec"]["jobs"][0]
        join = next(t for t in eid["transform"] if t["transformType"] == "JoinByExpression")
        assert join["joinExpression"] == "SOURCE.X_CODE = DIM_X.CODE"
        assert "DIM_X.CODE AS X_KEY" in join["columnsToSelect"]

    def test_system_columns_and_select(self) -> None:
        built = plan(_spec())
        assert built is not None
        eid = built["spec"]["jobs"][0]
        types = [t["transformType"] for t in eid["transform"]]
        assert types[0] == "UniqueID"
        assert types[-1] == "Select"
        current = next(t for t in eid["transform"] if t["transformType"] == "CurrentDate")
        assert current["columnName"] == "AUDIT_TIMESTAMP"
        assert eid["transform"][-1]["columns"] == [
            "ID",
            "X_KEY",
            "SURROGATE_KEY",
            "AUDIT_TIMESTAMP",
        ]

    def test_ambiguous_key_is_warned(self) -> None:
        built = plan(_spec())
        assert built is not None
        warnings = built["_warnings"]
        assert any("X_KEY" in w and "DIM_X.CODE" in w for w in warnings)

    def test_schema_matches_doc(self) -> None:
        built = plan(_spec())
        assert built is not None
        for job in built["spec"]["jobs"]:
            names = [c["columnName"] for c in job["load"]["schema"]]
            assert names == ["ID", "X_KEY", "SURROGATE_KEY", "AUDIT_TIMESTAMP"]
