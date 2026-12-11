# T-6 生产接线审计（2026-11-20）

两份可直接替换的完整 prompt：
- ``(local-ops-notes-omitted)``
- ``(local-ops-notes-omitted)``

父代理必须最终重新 get 两条 routine，合并保留原 WakeParent/所有变化通知和原授权；本执行器不 UpdateRoutine，不宣称已正式启用。先更新 cron 再切 webhook；旧的不带 cycle 的 writer 在有效 cycle 存在时被拒绝，以 pending 兜底。切换前需确认旧一轮执行已结束，不让旧提示并行绕开新协议。

## 修复模型
- shell monitor 专用 `on_order_monitor.lock`，Python pipeline 独立 `on_order_pipeline.lock`，绝不跨 exec 继承同一 inode 后重开 flock。旧 monitor 和 canonical 都经过同一个 monitor mutex。
- Python flock 一律 NONBLOCK+真实deadline；同线程可重入，fork 后重置缓存，不继承假所有权。
- writer 全流程 `pipeline -> write`，最终租约/claim 检查在取得 write 锁后，锁覆盖状态读取到POST+ledger+receipt；持锁过程中即使 lease 时钟过期也不能被别人抢占。
- 新事件 artifact.P_previous_target 必须等于锁内刚读到的 ledger，解决同房型/日期后到事件复用旧基线；每次 LLM。
- journal 先写 prepared 冻结绝对目标；部分/未知结果不提交ledger、不mark-done，拦住后续事件。重试相同artifact/绝对价，完成receipt后同event零POST重入。ledger提交后receipt前崩溃不二次加价/版本。不是对外 exactly-once 请求：未知结果可能重复发送相同绝对价，但不会再涨一档。
- morning writer 同样先 pipeline->write 再读ledger/protection；有效/待回收on-order cycle和未完成journal存在时拒绝冲突写入。不改变早晨政策。
- WriteLock 用稳定guard flock序列化创建/回收；只回收明确死PID，不按30分钟年龄偷活跃锁。未知/损坏锁人工检查，失败关闭。
- pending/processed/claim/cycle/fingerprint JSON损坏不当空；所有pending变更共享pipeline锁；fsync文件+目录后原子替换；processed先写再删pending，去重记录不再截断4000条。
- `_pending_count_safe` NameError 已最小修复并做full-main回归。

## 边界
不改routine、VPS/密钥/webhook、held队列；不真实写价。只做已获授权的官方只读监测验证。国内转发、微信标识、仓库不是本次改动。
不要把离线绿灯解释为真实价写入验收；生产切换与真实订单观察仍由父代理完成。


额外审计修正：首次见到但已取消的订单归为 cancelled；已有 pending 的 status_bucket=cancelled 也强制走取消不写分支，避免误当新入住。canonical live 缺失当前策略ledger时明确拒绝，不从历史freeze自动补种。

回滚注意：最初备份含原 NameError，不可原样恢复该文件。保留最小恢复版 ``(local-ops-notes-omitted)``；完整备份其余文件在同目录。回滚旧链路不等于 webhook 生产安全，旧 canonical shell 自锁缺陷仍不得重新启用。

## 2026-11-20 日期范围授权增补（pt77u）
旧22–30写价窗口已取消；pending列表从未按日期过滤，mark-done现在对所有有入住夜的非取消canonical事件要求持久成功receipt。不得按“全窗外”直接完成。其余cycle/claim/冻结事务规则保持，平台提示待父代理更新，准确最小替换见 ``(local-ops-notes-omitted)``。不重放processed或15条隔离事件、不因本次改动即时写价。
