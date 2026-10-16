# ai_platform/scheduler · 周期任务引擎

定时任务，**仅在 48h 窗口内执行；窗口外自动标记为转人工**。

## 客户定时提醒（方案打卡）

客户说「上午9点你发消息提醒我吧」时，管道把钟点写入 `plan_reminder`（Asia/Shanghai），并立刻确认到点会发什么。

生产发送钩子：

- 网关 `gateway/webhook/main.py` 调用 `install_plan_reminder_scheduler(app, pipeline.kf)`，只挂 `plan_reminder_dispatch`（每分钟第 5 秒）。09:00 巡检、顾问任务、知识推送仍不随网关启动。
- 依赖 `APScheduler`（`requirements.txt`）。没装时进程照常起来，日志写明提醒不会自动发；装上后重启即可。
- 到点调用 `make_kf_sender(kf)`：先 `trans_service_state(service_state=1)`，有启用方案则 `send_msgmenu`（方案 `reminder_script` + 已吃/未吃），没有方案则发一条短文本。需要企微客服密钥，CI 不打真实接口。
- 干跑：`run_due_plan_reminders(session, send_fn=None)` 只计 `due`，不改下次触发、不记已发。单测传入假 `send_fn`。
- 同一北京日不发第二次。当日已吃/未吃/依从不明，或 24h 打卡窗还开着，跳过。企微 48h 窗外跳过当天，不记成已发。钟点过后 6 小时仍没发出，放弃当天改排明天。发送失败不推进 `next_fire_at`，下一分钟再试。

| 任务 | 频率 | 说明 |
|---|---|---|
| 周保活小结 | 每周一 09:00 | 轻触点总结，刷新会话活跃度 |
| 30 天月报触发 | 入组满 30 天 | 触发 `generate/monthly_report.py`，草稿写入月报草稿箱 |
| 7 天断录扫描 | 每日 10:00 | 沉默 > 7 天 → 打断录标签，推送 workbench 待办 |
| 沟通策略草稿 | 每日 10:00 | 按优先级为客户生成 followup（漏服/新数据/报告待审/间隔关怀）；**默认不发送**；报告由营养师决定是否发、何时发 |
