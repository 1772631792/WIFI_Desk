"""发布 GitHub Release：python release.py

直接调用 GitHub API 上传 dist/ 里的产物，不依赖 gh CLI，也不执行 git push。
代理默认取 HTTPS_PROXY，取不到时用本机 127.0.0.1:7897（Clash）。

令牌顺序：GH_TOKEN / GITHUB_TOKEN / WIFIDESK_TOKEN，最后回退到
git credential fill（只读取已保存的凭据，不做任何 git 操作）。

用法：
    python release.py --dry-run     # 只检查令牌、产物和连通性
    python release.py               # 创建 / 复用 V{版本} Release 并上传
    python release.py --tag V2.0    # 指定 tag
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
API = "https://api.github.com"
UPLOAD = "https://uploads.github.com"
DEFAULT_REPO = "1772631792/WIFI_Desk"
DEFAULT_PROXY = "http://127.0.0.1:7897"
TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "WIFIDESK_TOKEN")


class ReleaseError(RuntimeError):
    pass


def _version_tuple(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name)) or (0,)


def latest_remote_version(
    opener: urllib.request.OpenerDirector, repo: str, token: str
) -> str | None:
    """以远程最新 tag 为准，避免本地 dist 或旧 tag 把版本带偏。"""
    try:
        _status, data = request(opener, "GET", f"{API}/repos/{repo}/tags?per_page=100", token)
    except ReleaseError:
        return None
    if not isinstance(data, list):
        return None
    names = [str(item.get("name", "")) for item in data if item.get("name")]
    if not names:
        return None
    return max(names, key=_version_tuple).lstrip("vV")


def latest_local_version() -> str | None:
    try:
        out = subprocess.run(
            ["git", "tag", "--list"], cwd=ROOT, capture_output=True, text=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = [name.strip() for name in out.splitlines() if name.strip()]
    return max(names, key=_version_tuple).lstrip("vV") if names else None


def read_version(
    override: str | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    repo: str | None = None,
    token: str | None = None,
) -> str:
    if override:
        return override.lstrip("vV")
    if opener and repo and token:
        remote = latest_remote_version(opener, repo, token)
        if remote:
            return remote
    local = latest_local_version()
    if local:
        return local
    archives = sorted(DIST.glob("WiFiDesk_V*_portable.zip"))
    if not archives:
        raise ReleaseError("没有可用版本：用 --version 指定，或先运行 python build.py <版本>")
    match = re.search(r"WiFiDesk_V([0-9.]+)_portable\.zip", archives[-1].name)
    if not match:
        raise ReleaseError(f"无法从 {archives[-1].name} 解析版本号")
    return match.group(1)


def update_build_version(version: str) -> None:
    path = ROOT / "build.py"
    text = path.read_text(encoding="utf-8")
    updated = re.sub(r'(APP_VERSION\s*=\s*")[^"]*(")', rf"\g<1>{version}\g<2>", text, count=1)
    if updated != text:
        path.write_text(updated, encoding="utf-8")
        print(f"已更新 build.py：APP_VERSION = {version}")
    else:
        print("build.py 的 APP_VERSION 已是目标版本")


def git_commit_push(version: str, message: str | None = None) -> None:
    def run(args: list[str]) -> subprocess.CompletedProcess:
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        output = (result.stdout + result.stderr).strip()
        if output:
            print(output)
        if result.returncode != 0:
            raise ReleaseError(f"{' '.join(args)} 失败（返回码 {result.returncode}）")
        return result

    run(["git", "add", "-A"])
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=ROOT, capture_output=True
    )
    if staged.returncode == 0:
        print("没有需要提交的改动")
    else:
        run(["git", "commit", "-m", message or f"发布 V{version}"])
    run(["git", "push", "origin", "main"])


def find_token() -> tuple[str, str]:
    for name in TOKEN_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    try:
        result = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"读取 git 凭据失败：{exc}") from exc
    for line in result.stdout.splitlines():
        if line.startswith("password="):
            value = line.split("=", 1)[1].strip()
            if value:
                return value, "git credential"
    raise ReleaseError(
        "未找到 GitHub 令牌：设置 GH_TOKEN，或先在本机完成一次 GitHub 登录 / push。"
    )


def build_opener(proxy: str | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    token: str,
    payload: dict | bytes | None = None,
    content_type: str = "application/json",
    timeout: float = 600,
) -> tuple[int, dict | list]:
    if payload is None:
        body = None
    elif isinstance(payload, bytes):
        body = payload
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "WiFiDesk-release")
    if body is not None:
        req.add_header("Content-Type", content_type)
    try:
        with opener.open(req, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise ReleaseError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ReleaseError(f"{method} {url} 连接失败：{exc.reason}") from exc


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect_assets(version: str, *, write_sums: bool = True) -> list[Path]:
    bundle = DIST / f"WiFiDesk_V{version}_portable.zip"
    if not bundle.exists():
        raise ReleaseError(f"缺少发布产物：{bundle}\n先运行 python build.py {version}。")
    sums = DIST / "SHA256SUMS.txt"
    content = f"{sha256_of(bundle)}  {bundle.name}\n"
    if write_sums:
        sums.write_text(content, encoding="ascii")
        return [bundle, sums]
    if not sums.exists():
        print("提示：dry-run 未生成 SHA256SUMS.txt（正式发布时会写入）。")
        return [bundle]
    if sums.read_text(encoding="ascii") != content:
        print("提示：dry-run 未更新 SHA256SUMS.txt（校验值与当前产物不一致）。")
    return [bundle, sums]


def release_body(version: str, assets: list[Path]) -> str:
    rows = "\n".join(
        f"| `{path.name}` | {path.stat().st_size / (1024 * 1024):.1f} MB |"
        for path in assets
        if path.suffix != ".txt"
    )
    return f"""**WiFiDesk V{version}** — Windows 局域网远程桌面，DXGI 抓屏 + H.265/H.264 编码 + UDP 直连。

### 本次更新
- 自动 / 清晰优先档持续以原分辨率传输 4:4:4 视频，保留小字和彩色边缘。
- 双网卡下 Wi-Fi 与网线可同时使用；地址冲突时按网段广播回复，发现列表可显示对端。
- 自动发现为空时可直接填写对端局域网 IP 或公网端点连接。
- 采集与编码独立运行，发送端直接取最新采集帧；丢包用 NACK 逐片重传。

### 下载
| 文件 | 大小 |
| --- | --- |
{rows}

- `WiFiDesk_V{version}_portable.zip`：解压后运行 `WiFiDesk_V{version}\\WiFiDesk.exe`
- `SHA256SUMS.txt`：上面压缩包的 SHA-256 校验值
"""


def ensure_release(
    opener: urllib.request.OpenerDirector,
    repo: str,
    tag: str,
    title: str,
    body: str,
    token: str,
) -> dict:
    url = f"{API}/repos/{repo}/releases"
    payload = {
        "tag_name": tag,
        "target_commitish": "main",
        "name": title,
        "body": body,
        "draft": False,
        "prerelease": False,
    }
    try:
        status, data = request(opener, "POST", url, token, payload)
        return data  # type: ignore[return-value]
    except ReleaseError as exc:
        text = str(exc)
        if "HTTP 422" not in text or "already_exists" not in text:
            raise
    status, data = request(opener, "GET", f"{API}/repos/{repo}/releases/tags/{tag}", token)
    if not isinstance(data, dict):
        raise ReleaseError("读取已存在的 Release 失败")
    release_id = data.get("id")
    if not release_id:
        raise ReleaseError("已存在的 Release 缺少 id")
    # 已存在时也更新标题和说明，保证远程显示的是最新版本信息。
    _status, updated = request(
        opener, "PATCH", f"{API}/repos/{repo}/releases/{release_id}", token,
        {"name": title, "body": body},
    )
    if isinstance(updated, dict):
        print(f"Release {tag} 已存在，已更新说明 #{release_id}")
        return updated
    print(f"Release {tag} 已存在，复用 #{release_id}")
    return data


def delete_asset(
    opener: urllib.request.OpenerDirector,
    repo: str,
    release_id: int,
    name: str,
    token: str,
) -> None:
    status, assets = request(
        opener, "GET", f"{API}/repos/{repo}/releases/{release_id}/assets", token
    )
    if not isinstance(assets, list):
        return
    for asset in assets:
        if asset.get("name") == name:
            request(opener, "DELETE", asset["url"], token)
            print(f"  覆盖旧附件 {name}")


def _curl_upload(curl: str, url: str, path: Path, token: str,
                 proxy: str | None, timeout: float) -> dict:
    """用系统 curl 流式上传，避免把大文件整体读进内存。"""
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as handle:
        response_path = handle.name
    cmd = [
        curl, "-sS", "--fail-with-body", "-X", "POST",
        "-H", f"Authorization: Bearer {token}",
        "-H", "Accept: application/vnd.github+json",
        "-H", "X-GitHub-Api-Version: 2022-11-28",
        "-H", "Content-Type: application/octet-stream",
        "--data-binary", f"@{path}",
        "--max-time", str(int(timeout)),
        "-o", response_path,
        "-w", "%{http_code} %{speed_upload}",
        url,
    ]
    if proxy:
        cmd[1:1] = ["--proxy", proxy]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        parts = result.stdout.strip().split()
        code = parts[0] if parts else ""
        speed = float(parts[1]) if len(parts) > 1 else 0.0
        if result.returncode != 0 or not code.startswith("2"):
            detail = Path(response_path).read_text("utf-8", "replace")[:300]
            raise ReleaseError(f"上传 {path.name} 失败：HTTP {code} {detail}")
        data = json.loads(Path(response_path).read_text("utf-8") or "{}")
        if speed:
            print(f"  curl 上传速度 {speed / 1024:.0f} KB/s")
        return data if isinstance(data, dict) else {}
    finally:
        try:
            os.remove(response_path)
        except OSError:
            pass


def upload_asset(
    opener: urllib.request.OpenerDirector,
    repo: str,
    release_id: int,
    path: Path,
    token: str,
    timeout: float = 600,
    proxy: str | None = None,
) -> dict:
    delete_asset(opener, repo, release_id, path.name, token)
    url = (
        f"{UPLOAD}/repos/{repo}/releases/{release_id}/assets?"
        + urllib.parse.urlencode({"name": path.name})
    )
    curl = shutil.which("curl")
    if curl:
        return _curl_upload(curl, url, path, token, proxy, timeout)
    status, data = request(
        opener,
        "POST",
        url,
        token,
        path.read_bytes(),
        "application/octet-stream",
        timeout,
    )
    if not isinstance(data, dict):
        raise ReleaseError(f"上传 {path.name} 返回异常")
    return data


def uploaded_names(
    opener: urllib.request.OpenerDirector,
    repo: str,
    release_id: int,
    token: str,
) -> set[str]:
    status, assets = request(
        opener, "GET", f"{API}/repos/{repo}/releases/{release_id}/assets", token
    )
    if not isinstance(assets, list):
        return set()
    return {asset.get("name") for asset in assets if asset.get("state") == "uploaded"}


def main() -> None:
    parser = argparse.ArgumentParser(description="发布 WiFiDesk GitHub Release")
    parser.add_argument("--version", help="版本号（如 2.1）；默认取远程最新 tag")
    parser.add_argument("--tag", help="Release tag，默认 V{版本}")
    parser.add_argument("--update-build", action="store_true", help="把版本写回 build.py 的 APP_VERSION")
    parser.add_argument("--commit", action="store_true", help="发布前 git add/commit/push 当前改动")
    parser.add_argument("--message", help="--commit 使用的提交信息，默认 发布 V{版本}")
    parser.add_argument("--repo", default=os.environ.get("WIFIDESK_REPO", DEFAULT_REPO))
    parser.add_argument("--proxy", default=os.environ.get("HTTPS_PROXY") or DEFAULT_PROXY)
    parser.add_argument("--no-proxy", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不创建")
    parser.add_argument("--skip-existing", action="store_true", help="跳过已上传的同名附件")
    parser.add_argument("--timeout", type=float, default=1800, help="单个附件上传超时秒数")
    parser.add_argument("--retries", type=int, default=3, help="附件上传失败重试次数")
    args = parser.parse_args()

    proxy = None if args.no_proxy else args.proxy
    token, token_source = find_token()
    opener = build_opener(proxy)
    version = read_version(args.version, opener, args.repo, token)
    tag = args.tag or f"V{version}"
    title = f"WiFiDesk V{version}"
    if not args.dry_run and args.update_build:
        update_build_version(version)
    assets = collect_assets(version, write_sums=not args.dry_run)
    if not args.dry_run and args.commit:
        git_commit_push(version, args.message)

    print(f"仓库：{args.repo}")
    print(f"版本：{version}（tag {tag}）")
    print(f"代理：{proxy or '直连'}")
    print(f"令牌：来自 {token_source}（已隐藏）")
    for path in assets:
        print(f"附件：{path.name}  {path.stat().st_size / (1024 * 1024):.2f} MB")

    status, repo_info = request(opener, "GET", f"{API}/repos/{args.repo}", token)
    if not isinstance(repo_info, dict):
        raise ReleaseError("仓库信息读取失败")
    print(f"连通性：HTTP {status} · {repo_info.get('full_name')}")

    if args.dry_run:
        print("dry-run：未创建 Release，也未上传附件。")
        return

    release = ensure_release(
        opener, args.repo, tag, title, release_body(version, assets), token
    )
    release_id = int(release["id"])
    print(f"Release #{release_id} · {release.get('html_url')}")

    done = (
        uploaded_names(opener, args.repo, release_id, token)
        if args.skip_existing
        else set()
    )
    for path in assets:
        if path.name in done:
            print(f"  跳过已上传 {path.name}")
            continue
        for attempt in range(1, max(1, args.retries) + 1):
            try:
                data = upload_asset(opener, args.repo, release_id, path, token,
                                    args.timeout, proxy=proxy)
            except ReleaseError as exc:
                if attempt >= args.retries:
                    raise
                print(f"  {path.name} 上传失败（{str(exc)[:120]}），第 {attempt} 次重试…")
                time.sleep(3)
            else:
                print(f"  已上传 {path.name}（{data.get('size', 0) / (1024 * 1024):.1f} MB）")
                break

    print(f"\n完成：{release.get('html_url')}")
    print("提示：Release 附件由 GitHub 直接托管，不需要 git push 产物文件。")


if __name__ == "__main__":
    try:
        main()
    except ReleaseError as exc:
        print(f"发布失败：{exc}", file=sys.stderr)
        sys.exit(1)
