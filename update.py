#!/usr/bin/env python3
"""一键检查本地是否落后远程，落后时自动快进更新。"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROXY = "http://127.0.0.1:7897"
PROXY_ARGS = [
    "-c", f"http.proxy={PROXY}",
    "-c", f"https.proxy={PROXY}",
    "-c", "http.sslBackend=openssl",
]
DIRECT_PROXY_ARGS = [
    "-c", f"http.proxy={PROXY}",
    "-c", f"https.proxy={PROXY}",
]


def git(args: list[str], *, quiet: bool = False) -> tuple[int, str]:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    output = result.stdout.strip()
    if output and not quiet:
        print(output)
    return result.returncode, output


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if not shutil.which("git"):
        print("[错误] 未找到 git，请先安装 Git for Windows。")
        return 1

    code, branch = git(["rev-parse", "--abbrev-ref", "HEAD"], quiet=True)
    if code != 0:
        print("[错误] 当前目录不是有效的 Git 仓库。")
        return 1

    code, upstream = git(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], quiet=True
    )
    if code != 0:
        print("[错误] 当前分支没有设置上游分支，无法比较远程。")
        return 1
    print(f"分支：{branch}    上游：{upstream}")

    plans = [
        ("代理 + OpenSSL", PROXY_ARGS + ["fetch", "origin", "--prune"]),
        ("直连", ["fetch", "origin", "--prune"]),
        ("代理 + 默认TLS", DIRECT_PROXY_ARGS + ["fetch", "origin", "--prune"]),
    ]
    fetched = False
    for name, args in plans:
        print(f"[步骤] 尝试【{name}】获取远程更新 ...")
        code, _ = git(args)
        if code == 0:
            fetched = True
            break
        print(f"[警告] {name} 失败（退出码 {code}），尝试下一种方式。")
    if not fetched:
        print("[错误] 所有方式都无法访问远程仓库，请检查网络或代理。")
        return 1

    code, counts = git(
        ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], quiet=True
    )
    if code != 0:
        print("[错误] 无法比较本地与远程提交。")
        return 1
    ahead, behind = (int(part) for part in counts.split()[:2])

    code, dirty = git(
        ["status", "--porcelain", "--untracked-files=no"], quiet=True
    )
    dirty = bool(dirty)
    if dirty:
        print("[警告] 本地已跟踪文件存在未提交改动，更新将被跳过。")

    if behind == 0 and ahead == 0:
        print("[结果] 已是最新代码，无需更新。")
    elif behind > 0 and ahead == 0:
        if dirty:
            print("[错误] 请先提交或撤销本地改动后再更新。")
            return 1
        print(f"[结果] 远程领先 {behind} 个提交，正在快进合并 ...")
        code, _ = git(["merge", "--ff-only", upstream])
        if code != 0:
            print("[错误] 快进合并失败，请手动处理。")
            return 1
        print("[结果] 更新完成。")
    elif ahead > 0 and behind == 0:
        print(f"[结果] 本地领先远程 {ahead} 个提交，未执行更新。")
    else:
        print(
            f"[结果] 本地与远程已分叉（本地领先 {ahead}，远程领先 {behind}），请手动处理。"
        )

    code, last = git(["log", "-1", "--oneline"], quiet=True)
    if code == 0:
        print(f"[当前提交] {last}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
