"""网页版数据文件的写法（export_site_data.py 和 export_history.py 共用）。

为了在国内也能快点下载，文件要尽量小，而且单个文件要小于 jsDelivr 的 20 MB 上限：
- 价格、成交量等原本是 float32。这里按列乘上固定倍数存成整数（价格 ×1000、成交量 ×100、成交额 ×1、
  涨跌幅和换手率 ×100），配合 BYTE_STREAM_SPLIT + zstd 19，比直接压 float32 小 25～30%
- 无损：每个值都检查「整数 ÷ 倍数」换回 float32 后和原值完全一样；换不回来的个别值（极少数）
  原样放在旁边的「列名__x」列里（其他行是空值，几乎不占空间），读的时候优先用它
- 涨跌幅大多是两位小数；补的历史数据里是算出来的长小数，这些都进「__x」列，仍然无损
- 倍数写在文件的元数据 xg_scale 里。网页读文件时（web/xg_web.py 的 _read）按它换回 float32；
  没有这个元数据的旧文件照常读
- 单个文件超过 MAX_FILE 时按月份拆成几份（名字后加 -1、-2…）
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

SCALES = {"open": 1000, "high": 1000, "low": 1000, "close": 1000, "volume": 100, "amount": 1, "pct_chg": 100, "turnover": 100}
MAX_FILE = 18_000_000  # jsDelivr 单个文件最多 20 MB，留点余量
LEVEL = 19


def encode(df: pd.DataFrame) -> pa.Table:
    cols, names = [], []
    for name in df.columns:
        if name not in SCALES:
            cols.append(pa.array(df[name].to_numpy() if name != "code" else df[name].astype(str).to_numpy()))
            names.append(name)
            continue
        s = SCALES[name]
        x = df[name].to_numpy(dtype=np.float32)
        nan = np.isnan(x)
        r = np.round(x.astype(np.float64) * s)
        big = 2.0**62 if s == 1 else 2.0**31 - 1
        ok = ~nan & (np.abs(np.nan_to_num(r)) < big)
        ri = np.where(ok, r, 0).astype(np.int64 if s == 1 else np.int32)
        ok &= (ri.astype(np.float32) / np.float32(s)).astype(np.float32) == x
        cols.append(pa.array(ri, mask=~ok))
        names.append(name)
        exc = ~ok & ~nan
        if exc.any():
            cols.append(pa.array(x, mask=~exc))
            names.append(name + "__x")
    return pa.table(cols, names=names).replace_schema_metadata({b"xg_scale": json.dumps(SCALES).encode()})


def decode(t: pa.Table) -> pa.Table:
    """encode 的逆过程（网页里 xg_web._read 有一份一样的实现）。"""
    import pyarrow.compute as pc

    sc = json.loads((t.schema.metadata or {}).get(b"xg_scale", b"{}"))
    if not sc:
        return t
    cols, names = [], []
    for name in t.column_names:
        if name.endswith("__x"):
            continue
        v = t[name]
        if name in sc:
            v = pc.divide(v.cast(pa.float32(), safe=False), pa.scalar(sc[name], pa.float32()))
            if name + "__x" in t.column_names:
                v = pc.coalesce(t[name + "__x"], v)
        cols.append(v)
        names.append(name)
    return pa.table(cols, names=names)


def _write_one(df: pd.DataFrame, path: Path) -> dict:
    t = encode(df)
    ints = [c for c in t.column_names if c in SCALES]
    pq.write_table(t, path, compression="zstd", compression_level=LEVEL, use_dictionary=["code"] if "code" in t.column_names else False,
                   use_byte_stream_split=ints, row_group_size=1 << 22)
    data = path.read_bytes()
    return {"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "rows": len(df)}


def write(df: pd.DataFrame, path: Path) -> dict:
    """写一个非日线的小文件（股票列表）：普通 zstd。"""
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), path, compression="zstd", compression_level=LEVEL)
    data = path.read_bytes()
    return {"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "rows": len(df)}


def write_daily(df: pd.DataFrame, path: Path) -> list[dict]:
    """写一段日线（已按 date 排好范围）。太大就按月份拆成几份，每份内按 (code, date) 排序。

    返回每个文件的信息（含 from / to）。
    """
    def go(part: pd.DataFrame, p: Path) -> dict:
        info = _write_one(part.sort_values(["code", "date"]), p)
        info.update({"from": part["date"].min().strftime("%Y-%m-%d"), "to": part["date"].max().strftime("%Y-%m-%d")})
        return info

    info = go(df, path)
    if info["size"] <= MAX_FILE:
        return [info]
    path.unlink()
    months = sorted(df["date"].dt.to_period("M").unique())
    n = int(np.ceil(info["size"] / (MAX_FILE * 0.9)))
    while True:
        groups = [g for g in np.array_split(np.array(months, dtype=object), min(n, len(months))) if len(g)]
        stem, out = path.stem, []
        for i, g in enumerate(groups, 1):
            part = df[df["date"].dt.to_period("M").isin(list(g))]
            out.append(go(part, path.with_name(f"{stem}-{i}{path.suffix}")))
        if all(f["size"] <= MAX_FILE for f in out) or n >= len(months):
            return out
        for f in out:
            path.with_name(f["name"]).unlink()
        n += 1
