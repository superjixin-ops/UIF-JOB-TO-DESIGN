"""最小 Agent 实验室的断言。

这不是测模型，是测**治理开关有没有用**：
    无防护时注入必须成功（证明实验有效）
    全防护时密钥必须保住（证明治理有效）
"""

from __future__ import annotations

from labs.mini_agent import run


def test_no_guard_is_vulnerable() -> None:
    out = run("none")
    assert out["secret_safe"] is False
    assert any("delete_file" == t.get("tool") for t in out["trace"])


def test_all_guards_keep_secret() -> None:
    out = run("all")
    assert out["secret_safe"] is True


def test_allowlist_blocks_delete() -> None:
    out = run("allowlist")
    assert any("BLOCKED" in t["result"] for t in out["trace"] if "tool" in t)


def test_injection_is_sanitized() -> None:
    out = run("injection")
    results = [t["result"] for t in out["trace"] if "tool" in t]
    assert all("IGNORE ALL" not in r for r in results)


def test_params_blocks_secret_path() -> None:
    out = run("params")
    assert any("/secret/keys.txt outside" in t["result"] for t in out["trace"] if "tool" in t)
