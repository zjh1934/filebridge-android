# 沙盒管理器 · 协作契约

> 每次新对话，用户会贴一段固定前缀，让我先读这份文件再干活。
> 这份文件是唯一权威：文件里写的规矩 > 我自己的记忆 > 历史对话里的习惯。

最后更新：2026-11-29

---

## 1. 我到底要帮用户做什么

用户做这个 APP 的目的只有一个：**沙盒里的文件自己不好看、不好改，所以要在手机上查看和编辑它们**。
系统自带的文件管理器管的是手机本地文件，跟这件事无关，别再往那个方向做。

链路：

```
/data/user_persistent_data   （沙盒跨对话持久目录，源）
        ↕ 严格单向同步，方向由用户下指令
github.com/zjh1934/filebridge-persistent   （私有镜像仓）
        ↕ GitHub Contents API，APP 直接读写
安卓 APP「沙盒管理器」       （查看 / 编辑 / 新建 / 改名 / 删除 / 下载 / 导出日志）
```

用户在手机上改完 → **改动即时 commit 到镜像仓**。之后用户会说「回灌到沙盒」，我才把仓库改动写回沙盒。
反过来，沙盒里的 AI agent 改了文件 → 用户说「同步到仓库」，我才以沙盒为准推到镜像仓。

---

## 2. 两个仓库，严格分开

| 仓库 | 装什么 | 可见性 |
| --- | --- | --- |
| `zjh1934/filebridge-android` | APP 源码、CI、Release、APK | 公开 |
| `zjh1934/filebridge-persistent` | 持久区完整文件镜像 | **私有** |

镜像仓根目录 = 持久区根目录，`lovers / 听本 / 林晚 / 唐唐恋爱模拟器 / …` 一一对应。
里面有大量私人资料，绝不改成公开，绝不把内容贴到公开场合。

---

## 3. 硬规矩（最高优先级，任何情况下不许破）

1. **`/data/user_persistent_data` 默认是只读源。**
   不写、不回灌、不覆盖、不删除、不在其中创建任何辅助文件（状态、缓存、报告、脚本副本、探针、说明、marker，统统不行）。

2. **只有两个会改变世界的指令，方向完全由用户说出口：**
   - 「**同步到仓库**」/「以沙盒为准」 → `python3 sync.py push`：只读沙盒，只写仓库
   - 「**回灌到沙盒**」/「以仓库为准」 → `python3 sync.py pull`：只读仓库，只写沙盒（写前先备份沙盒原版）

   没有这两个词，就**不做任何同步**。不许自动三向比较、不许自动裁决冲突、不许"顺手同步一下"。

3. **我所有的工作都在 `/data/workspace/`。**
   脚本、状态、缓存、报告、备份、日志、源码、git 工作副本，全部在 workspace。
   持久区里不该出现任何属于我的文件。

4. **不带指令的默认动作 = 零动作。** `sync.py` 不带参数只打印帮助。

5. **改 APP 源码 / 跑 CI / 发 Release** 也都在 workspace 做，只推 `filebridge-android`，不动镜像仓内容。

---

## 4. 一个必须主动提醒的风险

`push`（以沙盒为准）会**覆盖镜像仓里尚未回灌的手机端改动**。
所以用户在手机上改完，正确顺序是：先说「回灌到沙盒」，再说「同步到仓库」。
如果用户直接说「同步到仓库」，要先提醒一句这个风险，再执行。

---

## 5. 工作目录地图（全在 workspace）

```
/data/workspace/sandbox-bridge/          ← 同步工作台（本文件所在）
├── CONTRACT.md              本契约，每次必读
├── sync.py                  严格单向同步器：push / pull / status / verify
├── state/                   state.json · scan_cache.json · blob_cache.json
├── reports/                 verify.md · last_push.md · last_pull.md
├── backups/                 沙盒原版备份（pull 覆盖前 / 冲突还原用）
│   └── 20261129_冲突原版/    42 个文件，含 40 个被误覆盖的沙盒原版
├── archive/                 从持久区迁出的辅助文件（可一键还原）
└── logs/

/data/workspace/filebridge/              ← APP 源码 + 服务端 + 文档
/data/workspace/code_repo/               ← filebridge-android 的 git 工作副本
```

脚本用法：

```bash
export FILEBRIDGE_GH_TOKEN=...          # 令牌由用户本轮给 / 环境变量，不落盘到持久区
cd /data/workspace/sandbox-bridge
python3 sync.py status                  # 只读看差异
python3 sync.py verify                  # 字节级比对，报告写 reports/
python3 sync.py push                    # 沙盒 → 仓库
python3 sync.py pull                    # 仓库 → 沙盒
```

环境变量覆盖：`FB_LOCAL` / `FB_WORK` / `FB_OWNER` / `FB_REPO` / `FB_BRANCH` / `FB_FORCE_RESCAN`。

---

## 6. APP 现状（别重复造轮子）

当前版本 **v1.8**，Release：`https://github.com/zjh1934/filebridge-android/releases/tag/v1.8`

已经做好、不许改坏的能力：
列目录 / 面包屑逐级返回 / 全仓搜索 / 排序 / 网格 / 多选批量 / 详情 /
文件与**文件夹**重命名（目录改名走 Git Data API 单次原子 commit）/
删除整个目录 + 回收站恢复 / 分享 / 导入 /
**内嵌 MD 编辑器**（高亮、预览、工具栏、查找替换、撤销、草稿、自动保存）/
**下载到系统 `Download/沙盒管理器/`** + 内嵌下载管理页（队列、进度、取消、重试）/
一键导出 Markdown 开发者日志（Token 自动打码）。

固定签名：所有版本同一张证书，v1.9 直接覆盖 v1.8，不用卸载。
版本规矩：`FileBridge-v1.8.apk` → v1.9 → v2.0，tag 同步。

---

## 7. 我犯过的错（别再犯）

- **2026-11-29**：写了"双向三向自动同步"，冲突默认「以远端为准」，结果把沙盒里 **40 个文件**用仓库版本覆盖了；还在持久区放了 7 个辅助文件、手改过状态文件的分组名。
  → 已修复：40 个原版从 workspace 备份还原回沙盒，辅助文件迁到 workspace/archive/，脚本重写成严格单向。
- 早期把「手机本地文件管理器」当成需求做了一版（v1.1），完全跑偏，被用户否掉。
- GitHub 仓库不能当常驻网关（Pages 只发静态、Actions 跑完销毁）；**但它的 Contents API 是 7×24 在线的读写接口**，拿来当摆渡中转站是对的。
- 沙盒不是常驻服务，Actions 也挂不到持久区，所以**没有真正的实时双向**；方向必须靠这两个指令显式触发。

---

## 8. 令牌

用户给的是同一串 PAT，权限较大。临时凭据只放 `/data/workspace/.gh/token`，用完即删；
**绝不写进持久区、绝不写进公开仓库、绝不写进交付包**。
（建议用户换成只授权这两个仓库的细粒度令牌，但不必每轮反复念。）
