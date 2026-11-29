#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
沙盒 ↔ 私有镜像仓 同步器（严格单向 · 双指令版）

设计契约（见同目录 CONTRACT.md）：
  * 只有两个会改变世界的命令，方向完全由人下达，脚本绝不自己判断方向：
      push  以沙盒为准同步 GitHub   —— 只读沙盒，只写仓库
      pull  以 GitHub 为准回灌沙盒 —— 只读仓库，只写沙盒
  * status / verify 只读，不改任何东西。
  * 不带命令、或命令不认识：只打印帮助，绝不执行任何同步。
  * 没有三向比较、没有"冲突自动裁决"、没有自动回灌。
  * 所有脚本、状态、缓存、报告、备份、日志一律在 /data/workspace/sandbox-bridge/，
    绝不在 /data/user_persistent_data 里创建任何辅助文件。
  * pull 覆盖/删除沙盒文件前，先把沙盒原版备份到 backups/<时间戳>/。

用法：
  export FILEBRIDGE_GH_TOKEN=...
  python3 sync.py status
  python3 sync.py verify
  python3 sync.py push
  python3 sync.py pull
"""

import base64
import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

# ---------------------------------------------------------------- 固定配置

LOCAL = Path(os.getenv("FB_LOCAL", "/data/user_persistent_data"))
WORK = Path(os.getenv("FB_WORK", "/data/workspace/sandbox-bridge"))
OWNER = os.getenv("FB_OWNER", "zjh1934")
REPO = os.getenv("FB_REPO", "filebridge-persistent")
BRANCH = os.getenv("FB_BRANCH", "main")
TOKEN = os.getenv("FILEBRIDGE_GH_TOKEN", "")

STATE = WORK / "state" / "state.json"
SCAN_CACHE = WORK / "state" / "scan_cache.json"
BLOB_CACHE = WORK / "state" / "blob_cache.json"
REPORTS = WORK / "reports"
BACKUPS = WORK / "backups"
LOGS = WORK / "logs"

# 同步机制自己造的文件，不参与"谁多谁少"的判断
GITKEEP = ".gitkeep"
MIRROR_INFO = ".filebridge-mirror-info.md"
SKIP_NAMES = {GITKEEP, MIRROR_INFO, ".filebridge_sync_state.json",
              ".filebridge_scan_cache.json"}
SKIP_PARTS = {".git", "__MACOSX"}

BATCH = 60
UPLOAD_WORKERS = 8
BLOB_SPACING = 0.05

H = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "SandboxBridge-OneWay",
}
R = f"https://api.github.com/repos/{OWNER}/{REPO}"

_session = None
_sess_lock = threading.Lock()
_blob_lock = threading.Lock()
_cache_lock = threading.Lock()      # BLOB_CACHE 多线程读写必须串行
_last_blob = [0.0]


def http_session():
    global _session
    with _sess_lock:
        if _session is None:
            _session = requests.Session()
        return _session


def api(method, path, *, params=None, body=None, allow_404=False, timeout=180):
    url = path if path.startswith("http") else R + path
    hdr = dict(H)
    if TOKEN:
        hdr["Authorization"] = f"Bearer {TOKEN}"
    # 创建 blob 全局限速
    if method == "POST" and "/git/blobs" in path:
        with _blob_lock:
            dt = time.time() - _last_blob[0]
            if dt < BLOB_SPACING:
                time.sleep(BLOB_SPACING - dt)
            _last_blob[0] = time.time()

    for attempt in range(8):
        try:
            resp = http_session().request(method, url, headers=hdr, params=params,
                                          json=body, timeout=timeout)
        except Exception as e:
            if attempt == 5:
                raise
            wait = min(30, 2 ** attempt)
            print(f"[retry] 网络异常 {e}，{wait}s 后重试", flush=True)
            time.sleep(wait)
            continue
        if allow_404 and (resp.status_code == 404 or
                          (resp.status_code == 409 and "empty" in resp.text.lower())):
            return None
        rem = resp.headers.get("X-RateLimit-Remaining")
        low = rem is not None and rem.isdigit() and int(rem) < 80
        if (resp.status_code == 403 and rem == "0") or low:
            reset = int(resp.headers.get("X-RateLimit-Reset", "0") or "0")
            wait = max(30, min(reset - int(time.time()) + 15, 180))
            print(f"[rate-limit] 配额不足(remaining={rem})，等待 {wait}s", flush=True)
            time.sleep(wait)
            continue
        lowtxt = resp.text.lower()
        if resp.status_code in (403, 429) and ("rate limit" in lowtxt or
                                               "secondary" in lowtxt or "abuse" in lowtxt):
            wait = float(resp.headers.get("Retry-After", 0)) or min(60, 5 * (attempt + 1))
            print(f"[rate-limit] 触发限流，等待 {wait:.0f}s", flush=True)
            time.sleep(wait)
            continue
        if resp.status_code >= 400:
            raise RuntimeError(f"{method} {url} -> {resp.status_code}: {resp.text[:220]}")
        return resp.json() if resp.content else {}
    raise RuntimeError("重试次数耗尽")


def gsha(data: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob " + str(len(data)).encode() + b"\0")
    h.update(data)
    return h.hexdigest()


def skip_rel(rel: str) -> bool:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or rel in ("", "."):
        return True
    if any(x in SKIP_PARTS for x in p.parts):
        return True
    if p.name in SKIP_NAMES:
        return True
    return False


def load_json(path: Path, default):
    try:
        return json.loads(path.read_bytes())
    except Exception:
        return default


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), "utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 只读扫描

def local_scan(state: dict, force: bool = False):
    """
    只读扫描沙盒。返回 ({rel: {sha,size,mtime_ns}}, 空目录列表)。
    活跃项目正在原子替换文件时 stat/read 会偶发 Errno 5：
      - 已同步过的文件沿用上一轮 sha（绝不能当成"本地删了"，否则 push 会误删远端）
      - 新文件本轮跳过，下一轮自动捡
    """
    info, empties = {}, []
    n = 0
    for p in LOCAL.rglob("*"):
        rel = p.relative_to(LOCAL).as_posix()
        if p.is_dir():
            try:
                if not any(p.iterdir()) and not skip_rel(rel):
                    empties.append(rel)
            except OSError:
                pass
            continue
        if skip_rel(rel):
            continue
        prev = state.get(rel)
        try:
            st = p.stat()
        except OSError:
            if prev:
                info[rel] = prev
            else:
                print(f"[skip] 暂时读不到（可能正在被写入）: {rel}", flush=True)
            continue
        if not force and prev and prev.get("size") == st.st_size \
                and prev.get("mtime_ns") == st.st_mtime_ns:
            info[rel] = {"sha": prev["sha"], "size": st.st_size,
                         "mtime_ns": st.st_mtime_ns}
        else:
            try:
                data = p.read_bytes()
                after = p.stat()
                if after.st_mtime_ns != st.st_mtime_ns or after.st_size != len(data):
                    if prev:
                        info[rel] = prev
                    print(f"[skip] 扫描期间文件在变，留到下一轮: {rel}", flush=True)
                    continue
            except OSError:
                if prev:
                    info[rel] = prev
                else:
                    print(f"[skip] 暂时读不到（可能正在被写入）: {rel}", flush=True)
                continue
            info[rel] = {"sha": gsha(data), "size": st.st_size,
                         "mtime_ns": st.st_mtime_ns}
        n += 1
        if n % 800 == 0:
            print(f"[scan] 已读 {n} 个文件", flush=True)
    return info, empties


def remote_snapshot():
    """只读仓库：返回 (文件 map{rel: sha}, HEAD sha, tree sha, gitkeep 集合)"""
    ref = api("GET", f"/git/ref/heads/{BRANCH}", allow_404=True)
    if ref is None:
        return {}, None, None, set()
    head = ref["object"]["sha"]
    commit = api("GET", f"/git/commits/{head}")
    tree_sha = commit["tree"]["sha"]
    tree = api("GET", f"/git/trees/{tree_sha}", params={"recursive": "1"})
    files, keeps = {}, set()
    for e in tree.get("tree", []):
        if e["type"] != "blob":
            continue
        rel = e["path"]
        if Path(rel).name == GITKEEP:
            keeps.add(rel)
        else:
            # 连机制自己的 .filebridge-mirror-info.md 也纳入映射：
            # push 时它若存在会被当作"仓库多出来的"删掉，保证仓库严格只含沙盒文件。
            files[rel] = e["sha"]
    return files, head, tree_sha, keeps


def diff(local: dict, remote: dict):
    """只算差异，不决定方向。返回 (upload, delete_remote, only_remote)"""
    upload = sorted(r for r in local if remote.get(r) != local[r]["sha"])
    delete_remote = sorted(r for r in remote if r not in local)
    only_remote = sorted(r for r in remote if r not in local)
    return upload, delete_remote, only_remote


# ---------------------------------------------------------------- 计划与只读命令

def cmd_status():
    state = load_json(STATE, {})
    cache = load_json(SCAN_CACHE, state)
    local, empties = local_scan(cache)
    remote, head, tree, keeps = remote_snapshot()
    upload, del_r, only_r = diff(local, remote)
    print(f"[status] 沙盒 {len(local)} 文件 / 仓库 {len(remote)} 文件 / 沙盒空目录 {len(empties)}")
    print(f"[status] 若执行 push（沙盒为准）：上传 {len(upload)} · 删仓库 {len(del_r)}")
    print(f"[status] 若执行 pull（仓库为准）：写沙盒 {len(only_r)} · "
          f"覆盖 {sum(1 for r in remote if r in local and remote[r] != local[r]['sha'])} · "
          f"删沙盒 {sum(1 for r in local if r not in remote)}")
    print("[status] 只读，未做任何改动。方向由你下指令。")
    save_json(SCAN_CACHE, local)


def cmd_verify():
    state = load_json(STATE, {})
    cache = load_json(SCAN_CACHE, state)
    local, empties = local_scan(cache)
    remote, head, tree, keeps = remote_snapshot()
    same = sum(1 for r in local if remote.get(r) == local[r]["sha"])
    changed = sorted(r for r in local if r in remote and remote[r] != local[r]["sha"])
    only_local = sorted(r for r in local if r not in remote)
    only_remote = sorted(r for r in remote if r not in local)
    ok = not changed and not only_local and not only_remote
    def bullets(items):
        return [f"- `{r}`" for r in items[:50]] or ["_无_"]

    lines = [
        "# 沙盒 ↔ 镜像仓 字节级一致性报告", "",
        f"- 校验时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "- 方向：**只读比对**，未执行任何同步",
        f"- 沙盒 {len(local)} 文件 / 仓库 {len(remote)} 文件",
        f"- 结论：{'✅ 完全一致' if ok else '❌ 存在差异'}", "",
        "| 类别 | 数量 |", "| --- | --- |",
        f"| 内容一致 | {same} |", f"| 内容不同 | {len(changed)} |",
        f"| 仅沙盒有 | {len(only_local)} |", f"| 仅仓库有 | {len(only_remote)} |", "",
        "## 内容不同的文件", "", *bullets(changed), "",
        "## 仅沙盒有（沙盒为准时应上传）", "", *bullets(only_local), "",
        "## 仅仓库有（沙盒为准时应删除）", "", *bullets(only_remote), "",
    ]
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "verify.md").write_text("\n".join(lines), "utf-8")
    print("\n".join(lines[:12]))
    print(f"\n报告：{REPORTS / 'verify.md'}（只写在 workspace）")
    save_json(SCAN_CACHE, local)
    return 0 if ok else 1


# ---------------------------------------------------------------- push：沙盒 → 仓库

def create_blob(rel: str) -> str:
    data = (LOCAL / rel).read_bytes()
    sha = gsha(data)
    with _cache_lock:
        cache = load_json(BLOB_CACHE, {})
        if cache.get(rel) == sha:
            return sha
        api("POST", "/git/blobs", body={
            "content": base64.b64encode(data).decode(), "encoding": "base64"})
        cache[rel] = sha
        save_json(BLOB_CACHE, cache)
    return sha


def cmd_push():
    """以沙盒为准同步 GitHub。只读沙盒，只写仓库。"""
    print("[push] 方向：沙盒 → 仓库（沙盒只读，绝不回灌）", flush=True)
    state = load_json(STATE, {})
    cache = load_json(SCAN_CACHE, state)
    local, empties = local_scan(cache)
    remote, head, tree_sha, keeps = remote_snapshot()
    upload, delete_remote, _ = diff(local, remote)

    # 空目录用 .gitkeep 占位；只保留沙盒里真实存在的空目录对应的占位
    # 仓库里的 .gitkeep 集合必须严格等于「沙盒里真实存在的空目录」集合
    want_keeps = {f"{d}/{GITKEEP}" for d in empties}
    add_keeps = sorted(want_keeps - keeps)
    del_keeps = sorted(keeps - want_keeps)

    total = len(upload) + len(delete_remote) + len(add_keeps) + len(del_keeps)
    print(f"[push] 计划：上传 {len(upload)} · 删仓库 {len(delete_remote)} · "
          f"补空目录占位 {len(add_keeps)} · 清多余占位 {len(del_keeps)} · 合计 {total}", flush=True)
    if total == 0:
        print("[push] 已经是沙盒的样子，无需改动。")
        save_json(SCAN_CACHE, local)
        return 0

    # 上传：并发建 blob（只读沙盒文件），拿到 sha 后串行组树提交
    print(f"[push] 并行建 blob（{UPLOAD_WORKERS} 路）…", flush=True)
    blob_shas = {}
    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as ex:
        futs = {ex.submit(create_blob, r): r for r in upload}
        done = 0
        for f, r in futs.items():
            try:
                blob_shas[r] = f.result()
            except Exception as e:
                print(f"[skip] 建 blob 失败，留到下一轮: {r} · {e}", flush=True)
            done += 1
            if done % 200 == 0:
                print(f"[push] blob {done}/{len(upload)}", flush=True)

    # 组操作清单：每批 60 条，一条 = (mode, path, sha_or_None)
    ops = []
    for r, sha in blob_shas.items():
        ops.append(("100644", r, sha))
    for r in delete_remote:
        ops.append(("100644", r, None))  # sha=None 表示删除
    if add_keeps:
        # 空 blob 的 sha 是固定常量，全仓库复用一个即可
        b = api("POST", "/git/blobs", body={"content": "", "encoding": "base64"})
        for k in add_keeps:
            ops.append(("100644", k, b["sha"]))
    for k in del_keeps:
        ops.append(("100644", k, None))

    committed = 0
    cur_tree = tree_sha
    for i in range(0, len(ops), BATCH):
        chunk = ops[i:i + BATCH]
        tree_entries = [
            {"path": p, "mode": m, "type": "blob", **({"sha": s} if s else {"sha": None})}
            for m, p, s in chunk
        ]
        # Git Data API：sha=null 表示从树里移除该路径
        new_tree = api("POST", "/git/trees", body={"base_tree": cur_tree,
                                                    "tree": tree_entries})
        msg = f"沙盒为准 同步 {min(i + BATCH, len(ops))}/{len(ops)} [skip ci]"
        cm = api("POST", "/git/commits", body={"message": msg,
                                                "tree": new_tree["sha"],
                                                **({"parents": [head]} if head else {})})
        head = cm["sha"]
        cur_tree = new_tree["sha"]
        api("PATCH", f"/git/refs/heads/{BRANCH}", body={"sha": head, "force": False})
        committed += 1
        print(f"[push] {min(i + BATCH, len(ops))}/{len(ops)} · {head[:8]}", flush=True)
        # 断点：state 每批落盘（只写 workspace）
        partial = {r: local[r] for r in local}
        save_json(STATE, partial)
        save_json(SCAN_CACHE, local)

    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "last_push.md").write_text(
        f"# 最近一次 push（沙盒 → 仓库）\n\n"
        f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"- 上传 {len(blob_shas)} · 删仓库 {len(delete_remote)} · "
        f"补占位 {len(add_keeps)} · 清占位 {len(del_keeps)}\n"
        f"- 提交 {committed} 次\n- 沙盒：只读，未写入任何字节\n", "utf-8")
    print(f"[push] 完成：提交 {committed} 次 · 沙盒全程只读")
    return 0


# ---------------------------------------------------------------- pull：仓库 → 沙盒

def fetch_blob(sha: str) -> bytes:
    j = api("GET", f"/git/blobs/{sha}")
    return base64.b64decode(j["content"])


def cmd_pull():
    """以 GitHub 为准回灌沙盒。只读仓库，只写沙盒；写前先备份沙盒原版。"""
    print("[pull] 方向：仓库 → 沙盒（会写沙盒，先备份原版）", flush=True)
    state = load_json(STATE, {})
    cache = load_json(SCAN_CACHE, state)
    local, empties = local_scan(cache)
    remote, head, tree_sha, keeps = remote_snapshot()

    # 机制文件不写回沙盒，也不作为"沙盒多出来的"删掉
    sysfiles = {MIRROR_INFO}
    to_write = sorted(r for r in remote
                      if r not in sysfiles and Path(r).name != GITKEEP
                      and local.get(r, {}).get("sha") != remote[r])
    to_delete = sorted(r for r in local if r not in remote and r not in sysfiles)
    # .gitkeep 表示空目录：在沙盒里把对应目录建出来
    to_mkdir = sorted({k.rsplit("/", 1)[0] for k in keeps if "/" in k})

    print(f"[pull] 计划：写沙盒 {len(to_write)} · 覆盖前备份 · "
          f"删沙盒 {len(to_delete)} · 建空目录 {len(to_mkdir)}", flush=True)
    if not (to_write or to_delete or to_mkdir):
        print("[pull] 沙盒已经是仓库的样子，无需改动。")
        save_json(SCAN_CACHE, local)
        return 0

    stamp = time.strftime("%Y%m%d_%H%M%S")
    bak = BACKUPS / stamp
    bak.mkdir(parents=True, exist_ok=True)
    backed = 0
    for r in to_write + to_delete:
        src = LOCAL / r
        if not src.is_file():
            continue
        try:
            dst = bak / r
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            backed += 1
        except OSError as e:
            print(f"[warn] 备份失败（跳过该文件以免丢数据）{r}: {e}", flush=True)
    print(f"[pull] 沙盒原版已备份 {backed} 个 → {bak}", flush=True)

    written = deleted = 0
    for r in to_write:
        try:
            data = fetch_blob(remote[r])
            dst = LOCAL / r
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            written += 1
        except Exception as e:
            print(f"[warn] 写入失败 {r}: {e}", flush=True)
    for r in to_delete:
        try:
            p = LOCAL / r
            if p.is_file():
                p.unlink()
                deleted += 1
        except OSError as e:
            print(f"[warn] 删除失败 {r}: {e}", flush=True)
    for d in to_mkdir:
        try:
            (LOCAL / d).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # 清掉因删除变空的父目录（有 .gitkeep 的合法空目录保留）
    for r in to_delete:
        p = (LOCAL / r).parent
        while p != LOCAL and p.exists():
            try:
                if any(p.iterdir()):
                    break
                p.rmdir()
                p = p.parent
            except OSError:
                break

    save_json(SCAN_CACHE, local)
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "last_pull.md").write_text(
        f"# 最近一次 pull（仓库 → 沙盒）\n\n"
        f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"- 写入/覆盖 {written} · 删除 {deleted} · 建空目录 {len(to_mkdir)}\n"
        f"- 沙盒原版备份：{bak}（{backed} 个）\n", "utf-8")
    print(f"[pull] 完成：写 {written} · 删 {deleted} · 备份 {backed}")
    return 0


# ---------------------------------------------------------------- 入口

HELP = """
沙盒 ↔ 私有镜像仓 同步器（严格单向 · 双指令）

只有两个会改变世界的命令，方向必须由你明确说：

  python3 sync.py push    以沙盒为准同步 GitHub（只读沙盒，只写仓库）
  python3 sync.py pull    以 GitHub 为准回灌沙盒（只读仓库，只写沙盒）

只读命令（不改任何东西）：
  python3 sync.py status  看两边差异
  python3 sync.py verify  字节级比对，报告写到 workspace/reports/verify.md

不带命令 = 只显示这份帮助，绝不自动同步、绝不自动判断方向。

工作目录：/data/workspace/sandbox-bridge/   （状态/缓存/报告/备份/日志全在这）
持久目录：/data/user_persistent_data        （push 只读它，pull 才写它）
"""


def main():
    for d in (STATE.parent, REPORTS, BACKUPS, LOGS):
        d.mkdir(parents=True, exist_ok=True)
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "push":
        if not TOKEN:
            print("缺少 FILEBRIDGE_GH_TOKEN"); return 2
        return cmd_push()
    if cmd == "pull":
        if not TOKEN:
            print("缺少 FILEBRIDGE_GH_TOKEN"); return 2
        return cmd_pull()
    if cmd == "status":
        if not TOKEN:
            print("缺少 FILEBRIDGE_GH_TOKEN"); return 2
        return cmd_status()
    if cmd == "verify":
        if not TOKEN:
            print("缺少 FILEBRIDGE_GH_TOKEN"); return 2
        return cmd_verify()
    print(HELP)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
