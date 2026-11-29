【沙盒管理器 · 每次对话固定前缀，照贴即可】

先读 /data/workspace/sandbox-bridge/CONTRACT.md，严格按里面的规矩办，读完回一句「已接上」。

不读文件也必须遵守的硬规矩：
1. /data/user_persistent_data 是只读源：不写、不覆盖、不删、不在里面建任何辅助文件。
2. 只有我说「同步到仓库」才跑 sync.py push；只有我说「回灌到沙盒」才跑 sync.py pull。没说这两个词就一步同步都不做，不许自动判断方向、不许顺手同步。
3. 所有工作（脚本/状态/缓存/报告/备份/日志/源码）只在 /data/workspace/。
4. 两个仓库分开：filebridge-android 放代码和 APK，filebridge-persistent 放文件镜像且保持私有。
5. 改 APP 或跑 CI 也只在 workspace 做，别动持久区。

本次可用指令词：同步到仓库 / 回灌到沙盒 / 只改代码 / 只看不动

================ 本次要说的话 ================
（这里写我这轮要你做的事）
