# 熔断试探与恢复窗口台

固定路由发生故障时，值班人员可用离线 SQLite 台记录实际请求结果、裁决熔断、申领试探和签发恢复动作。时间来自原始命令的整数秒，角色来自夹具中的本地可信录入。项目处理的是固定路由的准入以及事故恢复。

## 运行

需要 Python 3.11+。从仓库根目录运行。demo 要使用空文件。

````text
python -B -m probe_recovery --db incident.sqlite demo
python -B -m probe_recovery --db incident.sqlite snapshot traffic_outcomes
python -B -m probe_recovery --db incident.sqlite snapshot general_openings
python -B -m probe_recovery --db incident.sqlite audit
python -B -m unittest discover -s tests -t . -v
````

用 `operations` 列出命令。`command input.json` 应用文件，`command -` 读取 stdin。命令包形如 `{"id":"read-payments","op":"traffic.evaluate","args":{"route":"payments","evaluation":"after-incident","at":13}}`。命令 ID 重投返回原结论。不同输入重用同 ID 会拒绝。业务拒绝回滚业务写入，保留原始决定，CLI 返回 2。

## 三类工作

| 工作 | 入口 | 数据与判定 |
| --- | --- | --- |
| 配置和流量 | `policy.define`、`policy.activate`、`traffic.admit`、`traffic.observe`、`traffic.evaluate` | 策略版本、准入、完成、窗口裁决和事故分别保存。窗口取当前代次的 `(at-window, at]` 实际完成，达到最小样本数后再比坏结果比例。阻断的请求无资格提交样本。 |
| 持久试探 | `probe.issue`、`probe.complete`、`probe.sweep` | 恢复票由冷却和并发上限约束；占用到票据期限或完成为止。维护票另有目的绑定窗口、硬上限和期限，已用名额不返还。 |
| 证据和恢复 | `evidence.capture`、`recovery.grant`、`recovery.revoke`、`recovery.decide` | 封存当前事故的实际成功票，按独立操作员计票。新坏票可否决旧证据。`maintenance-controller` 签发维护权限，`release-controller` 签发一般开放权限，各自限定使用人和期限。 |
| 资格长轮询 | `recovery.subscribe`、`recovery.poll` | 只读订阅某份证据对维护或一般恢复是否仍可用，不消费授权也不开放路由。订阅在同一命令事务内原子取得业务快照与等待位置；证据寿命、坏票否决、授权撤销和代次构成依赖版本。共享模式在业务有效期限与依赖版本证明未变时向同案订阅交付同一结论；独占模式每次在自己的读取切面完整重算。每次轮询携带重算预算，预算耗尽的订阅明确等待，不交付未经证明的状态。订阅上限 100 个。 |

## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放后旧代次在途流量完成仍可归档。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。
