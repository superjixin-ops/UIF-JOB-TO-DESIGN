"""批量检查设计文档能不能读：一份一行，失败返回非零。

用法：
    uv run python scripts/check_designs.py ~/Downloads/*.xlsx
    uv run python scripts/check_designs.py --dir ~/Downloads

为什么单独写一个脚本：

    每来一批真实文档，先跑这个，比直接跑生成便宜得多。
    读不出来的文档，生成一定读不出来；先修解析器，再谈生成。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pdc.design_reader import SpecReadError, read_design


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*")
    ap.add_argument("--dir", default="")
    args = ap.parse_args()

    paths = [Path(f) for f in args.files]
    if args.dir:
        root = Path(args.dir)
        paths.extend(sorted(root.glob("*.xlsx")) + sorted(root.glob("*.xlsm")))
    if not paths:
        print("没有输入文件", file=sys.stderr)
        return 2

    failed = 0
    print(f"{'文档':44} {'kind':18} {'job':10} {'源':>2} {'变换':>3} {'列':>8}")
    for p in paths:
        try:
            spec = read_design(p)
        except SpecReadError as exc:
            failed += 1
            print(f"{p.name[:42]:44} 读不了: {str(exc)[:60]}")
            continue
        cols = "/".join(str(len(load.columns)) for load in spec.loads)
        print(
            f"{p.name[:42]:44} {spec.kind:18} {','.join(spec.jobs):10} "
            f"{len(spec.extracts):>2} {len(spec.transforms):>3} {cols:>8}"
        )

    print(f"\n共 {len(paths)} 份，失败 {failed} 份")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
