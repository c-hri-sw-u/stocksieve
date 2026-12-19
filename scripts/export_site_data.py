"""把 data/cn_a 里的行情导出成给网页用的静态数据（site/data/）。

- 日线按年拆成文件，当年按月拆（每天只有当月那个小文件会变，浏览器只需重新下载它）
- 列精简、价格等存成定点整数 + zstd（见 site_format.py；无损，比 float32 小约 30%），单个文件不超过 18 MB（jsDelivr 的上限是 20 MB）
- manifest.json 记录每个文件的大小、sha256、日期范围，浏览器据此只下载缺的或变了的文件
- --history：把 export_history.py 准备好的更早历史（hist-YYYY.parquet）一起放进网站，记为 kind=history，
  浏览器只在用户往前补全时才下载。Release 里的历史是旧写法（float32），这里换成新写法

用法：
    python scripts/export_site_data.py                     # 全量
    python scripts/export_site_data.py --limit 200 --years 1   # 本地测试用的小切片
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.data import DAILY_COLUMNS, STOCK_COLUMNS  # noqa: E402
from site_format import decode, write, write_daily  # noqa: E402

F32 = ["open", "high", "low", "close", "volume", "amount", "pct_chg", "turnover"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "data" / "cn_a"))
    ap.add_argument("--out", default=str(ROOT / "site" / "data"))
    ap.add_argument("--limit", type=int, default=0, help="只导出前 N 只（测试用）")
    ap.add_argument("--years", type=float, default=0, help="只导出最近 N 年（测试用）")
    ap.add_argument("--history", default="", help="更早历史所在的目录（里面有 history.json），没有就跳过")
    args = ap.parse_args()

    src, out = Path(args.src), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for f in out.glob("*.parquet"):
        f.unlink()

    daily = pd.read_parquet(src / "daily.parquet")
    stocks = pd.read_parquet(src / "stocks.parquet")
    if "industry2" not in stocks:
        stocks["industry2"] = ""
    meta = json.loads((src / "meta.json").read_text("utf-8")) if (src / "meta.json").exists() else {}

    if args.limit:
        keep = sorted(daily["code"].unique())[: args.limit]
        daily = daily[daily["code"].isin(keep)]
    if args.years:
        daily = daily[daily["date"] >= daily["date"].max() - pd.Timedelta(days=int(365 * args.years))]
    stocks = stocks[stocks["code"].isin(set(daily["code"]))]

    daily = daily[DAILY_COLUMNS].copy()
    daily["date"] = pd.to_datetime(daily["date"]).astype("datetime64[ms]")
    for c in F32:
        daily[c] = daily[c].astype("float32")
    daily = daily.sort_values(["date", "code"])

    files = []
    last = daily["date"].max()
    for year, g in daily.groupby(daily["date"].dt.year):
        if year < last.year:
            parts = [(f"daily-{year}.parquet", g)]
        else:  # 当年按月拆
            parts = [(f"daily-{year}-{m:02d}.parquet", gm) for m, gm in g.groupby(g["date"].dt.month)]
        for name, part in parts:
            for info in write_daily(part, out / name):
                files.append({**info, "kind": "daily"})
    st = stocks[STOCK_COLUMNS].copy()
    for c in ["price", "pe", "pb", "total_mv", "float_mv"]:
        st[c] = st[c].astype("float64")
    info = write(st, out / "stocks.parquet")
    info.update(kind="stocks")
    files.append(info)

    history = {}
    hdir = Path(args.history) if args.history else None
    if hdir and (hdir / "history.json").exists():
        h = json.loads((hdir / "history.json").read_text("utf-8"))
        first = daily["date"].min().strftime("%Y-%m-%d")
        # 历史必须和现有数据重叠（最后一个文件比现有数据的第一天多几周），浏览器靠重叠的那几天拼接
        if h["to"] >= first and not args.limit and not args.years:
            hist = []
            for f in h["files"]:
                g = decode(pq.read_table(hdir / f["name"])).to_pandas()
                g["date"] = pd.to_datetime(g["date"]).astype("datetime64[ms]")
                for info in write_daily(g, out / f["name"]):
                    hist.append({**info, "kind": "history", "year": f["year"]})
            files += hist
            history = {"from": h["from"], "to": h["to"], "size": sum(f["size"] for f in hist), "generated_at": h["generated_at"]}
        else:
            print(f"跳过历史数据：历史到 {h['to']}，现有数据从 {first} 开始，两段没有重叠")
    manifest = {
        "version": 1,
        "market": "cn_a",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "first_date": daily["date"].min().strftime("%Y-%m-%d"),
        "last_date": last.strftime("%Y-%m-%d"),
        "stocks": int(daily["code"].nunique()),
        "total_size": sum(f["size"] for f in files if f["kind"] != "history"),
        "history": history,
        "meta": {k: meta.get(k) for k in ("synced_at", "list_source", "daily_source", "industry_source", "years", "last_mode") if k in meta},
        "files": files,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
    if history:
        print(f"含更早的历史 {history['from']} ~ {history['to']}，{history['size'] / 1e6:.1f} MB（按需下载）")
    print(f"导出 {len(files)} 个文件，共 {manifest['total_size'] / 1e6:.1f} MB，{manifest['stocks']} 只，{manifest['first_date']} ~ {manifest['last_date']}")


if __name__ == "__main__":
    main()
