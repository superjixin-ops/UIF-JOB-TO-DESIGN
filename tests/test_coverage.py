"""结构覆盖检查的测试。

为什么需要这一层：

    参数全合法的产物，可能只写了 19 步（该写 71 步）。
    字典查不出来——少一步不是"错"，是"缺"。
    这里查两类：空 job、数据源没被任何变换引用。
"""

from __future__ import annotations

from pathlib import Path

from pdc.coverage import check
from pdc.parser import parse_pipeline


def _pipeline(tmp_path: Path, body: str) -> str:
    path = tmp_path / "p.yaml"
    path.write_text(
        "apiVersion: crd.ibm.k8s.io/v1\n"
        "kind: FactPipeline\n"
        "metadata: {name: t}\n"
        "spec:\n"
        "  jobs:\n" + body,
        encoding="utf-8",
    )
    return str(path)


def _extract(alias: str) -> str:
    return (
        f"        - alias: {alias}\n"
        "          connections:\n"
        "            - connector: cos\n"
        "              credentials: cos\n"
        f"              query: {alias.lower()}/data\n"
    )


class TestEmptyJob:
    def test_lenient_ignores_passthrough(self, tmp_path) -> None:
        """直出 job 合法：7,000 条真实语料里大量存在。"""
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("SRC")
            + "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n"
            "            loadObject: SRC\n",
        )
        assert check(parse_pipeline(path)) == []

    def test_strict_flags_empty_job(self, tmp_path) -> None:
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("SRC")
            + "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n",
        )
        codes = [i.code for i in check(parse_pipeline(path), strict=True)]
        assert codes == ["C_EMPTY_JOB"]


class TestUnusedExtract:
    def test_flags_source_never_referenced(self, tmp_path) -> None:
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("A")
            + _extract("B")
            + "      transform:\n"
            "        - transformType: FilterData\n"
            "          objectNames: [A]\n"
            "          whereClause: X = 1\n"
            "          aliasResult: A\n"
            "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n",
        )
        issues = check(parse_pipeline(path))
        assert [i.code for i in issues] == ["C_UNUSED_EXTRACT"]
        assert "B" in issues[0].message

    def test_join_columns_count_as_usage(self, tmp_path) -> None:
        """columnsToSelect 里的 `B.COL` 也算引用了 B。"""
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("A")
            + _extract("B")
            + "      transform:\n"
            "        - transformType: JoinByExpression\n"
            "          objectNames: [A, B]\n"
            "          joinExpression: A.ID = B.ID\n"
            "          joinType: left\n"
            "          columnsToSelect: [A.*, B.COL]\n"
            "          aliasResult: A\n"
            "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n",
        )
        assert check(parse_pipeline(path)) == []

    def test_load_object_counts_as_usage(self, tmp_path) -> None:
        """直出 job：extract 直接落到 loadObject，没有变换。"""
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("SRC")
            + "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n"
            "            loadObject: SRC\n",
        )
        assert check(parse_pipeline(path)) == []

    def test_template_job_is_skipped(self, tmp_path) -> None:
        """Template 把链藏进模板，看不到引用了谁，不能误报。"""
        path = _pipeline(
            tmp_path,
            "    - jobType: eid\n"
            "      setups: {size: T}\n"
            "      extract:\n"
            + _extract("A")
            + _extract("B")
            + "      transform:\n"
            "        - transformType: Template\n"
            "          templateSource: pre-processing\n"
            "      load:\n"
            "        connections:\n"
            "          - connector: cos\n"
            "            credentials: cos\n"
            "            query: a/b\n",
        )
        assert check(parse_pipeline(path)) == []


def test_fake_join_is_not_a_use(tmp_path) -> None:
    """`SELECT 1 ... FROM A, B` 只是提了一下名字，不算使用 B。"""
    path = _pipeline(
        tmp_path,
        "    - jobType: eid\n"
        "      setups: {size: T}\n"
        "      extract:\n"
        + _extract("A")
        + _extract("B")
        + "      transform:\n"
        "        - transformType: SparkSql\n"
        "          objectNames: [A]\n"
        "          query: SELECT 1 AS _p FROM A, B\n"
        "          aliasResult: A\n"
        "      load:\n"
        "        connections:\n"
        "          - connector: cos\n"
        "            credentials: cos\n"
        "            query: a/b\n",
    )
    codes = [i.code for i in check(parse_pipeline(path))]
    assert "C_WEAK_EXTRACT_REF" in codes
