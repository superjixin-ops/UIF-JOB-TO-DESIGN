"""Marketing 模板导入器的测试。

用合成数据，不依赖任何真实文档。

为什么必须有这组测试：

    规则表的**顺序**曾经写错过——"simple movement" 放在
    "lookup from" 前面，导致 "simple movement and lookup from X"
    被误判成"不需要变换"，join 全丢了。
    这种错误不会报错，只会让产物少一步，所以必须用测试钉住。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from pdc.design_reader import SpecReadError, read_design
from pdc.import_marketing import detect, map_transform, parse_ddl


# ---------------------------------------------------------------- 规则表
def test_lookup_wins_over_simple_movement():
    """具体的规则必须排在前面。

    "simple movement and lookup from X" 同时包含两个关键词，
    顺序错了就会把 join 丢掉。
    """
    assert map_transform("Simple Movement and Lookup from DIM.CODE") == ("JoinByExpression",)


def test_simple_movement_means_no_transform():
    assert map_transform("Simple Movement") == ()
    assert map_transform("simple movement") == ()


def test_rename_and_trim_before_rename():
    assert map_transform("rename and trim") == ("RenameColumns", "Trim")
    assert map_transform("rename") == ("RenameColumns",)


def test_unknown_returns_empty():
    assert map_transform("For historical data, assign the value as ...") == ()


# ---------------------------------------------------------------- DDL
def test_parse_ddl_ignores_trailing_statements():
    """建表语句后面还有 ALTER / COMMENT，不能把它们当成列。"""
    ddl = """
    CREATE TABLE S.T (
        A INTEGER NOT NULL,
        B DECIMAL(18, 2),
        C TIMESTAMP NOT NULL
    );
    ALTER TABLE S.T ADD PRIMARY KEY (A);
    COMMENT ON COLUMN S.T.A IS '说明';
    """
    table, cols = parse_ddl(ddl)
    assert table == "S.T"
    assert [c[0] for c in cols] == ["A", "B", "C"]
    assert cols[0][2] is False      # NOT NULL
    assert cols[1][2] is True       # 可空


# ---------------------------------------------------------------- 端到端
def _make_workbook(
    path: Path,
    *,
    ddl_col: str = "B",
    table: str = "S.T",
    with_ddl: bool = True,
    suffix: bool = True,
    a_type: str = "INTEGER",
    ddl_order: tuple[str, str] = ("A", "B"),
    duplicate_a: bool = False,
) -> None:
    wb = Workbook()

    ws = wb.active
    ws.title = "Source to EID - Dim, Fact name" if suffix else "Source to EID"
    ws.append([
        "Source", "Source Columns", "Transformation 1", "Intermediate Result 1",
        "Transformation 2", "Target Column", "Column Type", "Length", "Null", "Example", "Target",
    ])
    ws.append(["sys", "a", "Simple Movement", "", "", "A", a_type, "", "N", "1", ""])
    ws.append(["sys", "b", "Simple Movement and Lookup from DIM.CODE", "", "", "B", "STRING", "", "Y", "x", ""])
    if duplicate_a:
        ws.append(["sys", "a2", "Simple Movement", "", "", "A", a_type, "", "N", "1", ""])

    ws2 = wb.create_sheet("EID to DM - Dim, Fact name" if suffix else "EID to DM")
    ws2.append([
        "EID Source", "Source Columns", "Transformation 1", "Intermediate Result 1",
        "Transformation 2", "Target Column", "Column Type", "Length", "Null",
        "Example", "Business Description", "Target",
    ])
    ws2.append(["eid", "A", "Simple movement", "", "", "A", a_type, "", "N", "1", "", ""])
    ws2.append(["eid", "B", "Simple movement", "", "", ddl_col, "STRING", "", "Y", "x", "", ""])

    if with_ddl:
        lines = {
            "A": f"  A {a_type} NOT NULL",
            "B": "  B STRING",
        }
        ws3 = wb.create_sheet("DDL")
        ws3["A1"] = (
            f"CREATE TABLE {table} (\n"
            + ",\n".join(lines[c] for c in ddl_order)
            + "\n);\n"
        )

    wb.save(path)


def test_detect_template(tmp_path: Path) -> None:
    from openpyxl import load_workbook

    p = tmp_path / "x.xlsm"
    _make_workbook(p)
    wb = load_workbook(p, data_only=True, read_only=True)
    try:
        assert detect(wb) is True
    finally:
        wb.close()


def test_parse_marketing_workbook(tmp_path: Path) -> None:
    p = tmp_path / "x.xlsm"
    _make_workbook(p)

    spec = read_design(p)
    assert spec.pipeline == "t"
    assert spec.jobs == ("eid", "dm")
    assert [len(l.columns) for l in spec.loads] == [2, 2]
    assert {t.transform_type for t in spec.transforms} == {"JoinByExpression"}
    # load 的 query 不能为空，否则解析器会把整个 load 丢掉
    assert all(l.query for l in spec.loads)


def test_character_type_is_accepted(tmp_path: Path) -> None:
    """真实文档里有 CHARACTER(10)，不能因为类型不在枚举里就拒读。"""
    p = tmp_path / "c.xlsm"
    _make_workbook(p, a_type="CHARACTER(10)")
    spec = read_design(p)
    assert spec.loads[0].columns[0].data_type == "StringType"


def test_duplicate_target_columns_are_deduped(tmp_path: Path) -> None:
    """多分支写同一目标列：schema 只保留一次，并告警。"""
    p = tmp_path / "dup.xlsm"
    _make_workbook(p, duplicate_a=True)
    spec = read_design(p)
    names = [c.name for c in spec.loads[0].columns]
    assert names.count("A") == 1
    assert any("重复目标列" in w for w in spec.warnings)


def test_ddl_order_can_differ(tmp_path: Path) -> None:
    """同一组列，DDL 和表格顺序不同是合法的。按集合比，不按列表比。"""
    p = tmp_path / "o.xlsm"
    _make_workbook(p, ddl_order=("B", "A"))
    spec = read_design(p)
    # 顺序以 DDL 为准
    assert [c.name for c in spec.loads[1].columns] == ["B", "A"]


def test_no_ddl_variant(tmp_path: Path) -> None:
    """没有 DDL、表名不带后缀的变体：列契约降级为弱校验。"""
    p = tmp_path / "EPMC-1-DIM_X.xlsm"
    _make_workbook(p, table="S.DIM_X", with_ddl=False, suffix=False)
    spec = read_design(p)
    assert spec.kind == "DimensionPipeline"
    assert spec.pipeline == "dim-x"
    assert any("没有 DDL" in w for w in spec.warnings)


def test_ddl_mismatch_raises(tmp_path: Path) -> None:
    """DDL 里有、表格里没有的列，必须报错而不是静默通过。"""
    p = tmp_path / "x.xlsm"
    _make_workbook(p, ddl_col="MISSING")

    with pytest.raises(SpecReadError, match="DDL 和 EID to DM 表对不上"):
        read_design(p)


# ---------------------------------------------------------------- 单表模板
def _make_single_sheet(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Source to EID - Bombora"
    ws.append([
        "Source note", "Landing source", "Json Source Columns", "Historical Intent",
        "Transformation 1", "Intermediate Result 1", "Transformation 2",
        "Target Column", "Column Type", "Null", "Null handling", "Output loaded to EID: fact/FACT_DEMO",
    ])
    ws.append([None, None, "Company", "Company", "Simple Movement", "Company", None,
               "COMPANY_NAME", "STRING", "N", None, None])
    ws.append([None, None, None, "Domain", "Simple Movement and Lookup from DIM.CODE", None, None,
               "DOMAIN_NAME", "STRING", "Y", None, None])
    ws.append([None, None, None, None, "Incremental integer automatically generated by UIF service using uniqueue column", None, None,
               "SURROGATE_KEY", "INTEGER", "N", None, None])
    wb.save(path)


def test_single_sheet_detected_and_parsed(tmp_path: Path) -> None:
    from openpyxl import load_workbook

    from pdc.import_marketing import detect_single

    p = tmp_path / "demo.xlsx"
    _make_single_sheet(p)

    wb = load_workbook(p, data_only=True, read_only=True)
    try:
        assert detect_single(wb) is True
    finally:
        wb.close()

    spec = read_design(p)
    assert spec.pipeline == "fact-demo"
    assert spec.jobs == ("eid",)
    assert [c.name for c in spec.loads[0].columns] == [
        "COMPANY_NAME", "DOMAIN_NAME", "SURROGATE_KEY",
    ]
    assert {t.transform_type for t in spec.transforms} == {"JoinByExpression", "UniqueID"}


def test_single_sheet_warns_about_missing_ddl(tmp_path: Path) -> None:
    p = tmp_path / "demo.xlsx"
    _make_single_sheet(p)
    spec = read_design(p)
    assert any("没有 DDL" in w for w in spec.warnings)
