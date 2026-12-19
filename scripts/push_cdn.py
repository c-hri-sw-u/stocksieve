"""把网页数据（site/data 下的 parquet）推到仓库里专门放数据的分支，让浏览器能从 jsDelivr 下载。

为什么：GitHub Pages 和 Release 在国内很慢；jsDelivr 有国内能用的节点，但它只代理仓库里的文件
（不代理 Release），而且同一个版本最多 150 MB、单个文件最多 20 MB。所以：
- 文件分成几包，每包一个只有数据的分支（data-cdn-1、data-cdn-2…，不和代码混在一起，也没有历史）。
  每天都变的（当年按月的文件、股票列表）单独一包 data-cdn-hot，其他文件内容不变，那几包的提交号也不变，
  jsDelivr 上的缓存一直有效
- 提交的作者、时间、说明都固定，同样的文件得到同样的提交号
- 浏览器用提交号下载（https://cdn.jsdelivr.net/gh/<仓库>@<提交号>/<文件>），jsDelivr 对提交号的缓存是永久的；
  manifest.json 里记下每包的提交号和每个文件在哪包。下载不了时浏览器退回 GitHub Pages 上同一份文件

用法（GitHub Actions 的 data 流程里，export_site_data.py 之后）：
    python scripts/push_cdn.py --data site/data --repo "$GITHUB_REPOSITORY"
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path

PACK_MAX = 100_000_000   # jsDelivr 同一个版本最多 150 MB，留余量
PREFIX = "data-cdn-"
PROBE = "probe.txt"      # 很小的文件，浏览器用它比较哪个镜像最快
ENV = {"GIT_AUTHOR_NAME": "stocksieve-data", "GIT_AUTHOR_EMAIL": "data@stocksieve.invalid",
       "GIT_COMMITTER_NAME": "stocksieve-data", "GIT_COMMITTER_EMAIL": "data@stocksieve.invalid",
       "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}


def git(*args: str, env: dict | None = None, input: bytes | None = None) -> str:
    r = subprocess.run(["git", *args], check=True, capture_output=True, input=input, env={**os.environ, **ENV, **(env or {})})
    return r.stdout.decode().strip()


def packs(files: list[dict], last_year: str) -> dict[str, list[dict]]:
    hot = [f for f in files if f["kind"] == "stocks" or (f["kind"] == "daily" and f.get("from", "")[:4] == last_year)]
    hot_names = {f["name"] for f in hot}
    # 不常变的：更早的历史、往年的日线，按时间先后装包
    rest = sorted((f for f in files if f["name"] not in hot_names), key=lambda f: (f["kind"] != "history", f.get("from", ""), f["name"]))
    out: dict[str, list[dict]] = {}
    cur: list[dict] = []
    for f in rest:
        if cur and sum(x["size"] for x in cur) + f["size"] > PACK_MAX:
            out[f"{PREFIX}{len(out) + 1}"] = cur
            cur = []
        cur.append(f)
    if cur:
        out[f"{PREFIX}{len(out) + 1}"] = cur
    out[f"{PREFIX}hot"] = hot
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True, help="export_site_data.py 的输出目录（含 manifest.json）")
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--dry-run", action="store_true", help="只算提交号，不推送")
    args = ap.parse_args()

    data = Path(args.data)
    mpath = data / "manifest.json"
    manifest = json.loads(mpath.read_text("utf-8"))
    groups = packs(manifest["files"], manifest["last_date"][:4])

    # 先取回现有的数据分支，推送时只传变了的文件
    if not args.dry_run:
        try:
            git("fetch", "--quiet", "--depth=1", args.remote, f"+refs/heads/{PREFIX}*:refs/remotes/{args.remote}/{PREFIX}*")
        except subprocess.CalledProcessError as e:
            print("取回现有数据分支失败（第一次运行时正常）：", e.stderr.decode()[-300:])

    shas: dict[str, str] = {}
    for name, fs in groups.items():
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            entries = [(f["name"], git("hash-object", "-w", str(data / f["name"]))) for f in fs]
            entries.append((PROBE, git("hash-object", "-w", "--stdin", input=name.encode())))
            for n, blob in entries:
                git("update-index", "--add", "--cacheinfo", f"100644,{blob},{n}", env=env)
            tree = git("write-tree", env=env)
        shas[name] = git("commit-tree", tree, "-m", f"StockSieve 网页数据（{name}）")
        size = sum(f["size"] for f in fs)
        print(f"{name}: {len(fs)} 个文件 {size / 1e6:.1f} MB → {shas[name][:12]}")
        for f in fs:
            f["pack"] = name

    if not args.dry_run:
        refspecs = [f"+{sha}:refs/heads/{name}" for name, sha in shas.items()]
        git("push", "--quiet", args.remote, *refspecs)
        # 包变少了：删掉多出来的旧分支
        remote = git("ls-remote", "--heads", args.remote, f"{PREFIX}*")
        stale = [ln.split("refs/heads/")[1] for ln in remote.splitlines() if ln and ln.split("refs/heads/")[1] not in shas]
        if stale:
            git("push", "--quiet", args.remote, *[f":refs/heads/{b}" for b in stale])
            print("删除旧的数据分支：", ", ".join(stale))

    manifest["cdn"] = {"repo": args.repo, "packs": shas, "probe": PROBE}
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
    print("manifest.json 已写入 jsDelivr 下载信息")


if __name__ == "__main__":
    main()
