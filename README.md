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
| 有界扩流 | `ramp.plan`、`ramp.advance`、`ramp.sweep`、`ramp.status` | 一般恢复不直接放开全部流量，先由 `release-controller` 独立签发绑定事故与新流量代次的扩流承诺，最多三个阶段。每阶段持有独立签发的累计请求额度与在途上限；已用额度不因请求结束返还。 |

## 有界扩流承诺

一般开放裁决（`recovery.decide` 的 general 分支）必须携带一个处于 `planned` 状态的扩流承诺，否则以 `ramp_required` 拒绝。承诺在新代次激活时把第一阶段置为 `active`，`traffic.admit` 因而只在当前阶段的累计额度和在途上限内放行；额度耗尽返回 `ramp_quota_exhausted`，在途占满返回 `ramp_inflight_cap`，承诺已停止返回 `ramp_halted`。承诺完成后该代次恢复自由准入。

阶段健康只统计该阶段真实准入的普通请求及其完整结论，维护票与旧代次迟到结果（`late_outcome_archived`）不能充数。尚有未决请求时不能把已完成的成功样本当作整阶段健康。

- **完整批次（`full_batch`）**：当前阶段额度全部放出且所有请求结清、无坏结果后，`ramp.advance` 才升档；存在未决时拒绝新增请求。
- **预留损失预算（`loss_budget`）**：扩流负责人可为后继阶段预留损失预算。当旧阶段的未决量已被剩余预算全额覆盖（`failed + reserved ≤ loss_budget`）时允许提前升档；预算不足返回 `ramp_budget_insufficient`。所有未决请求的最终失败都计入原承诺，总损失上限是硬边界。

一个阶段已放出真实请求后，坏结果或阶段期限届满都会改变后续准入：承诺置 `failed`、停止新流量，在途请求保留原阶段归属，并就新代次打开新事故。再次恢复必须取得当前事故的新证据，并由独立签发的新授权与新承诺支撑；旧授权已关闭、旧承诺不可重置或沿用。`ramp.sweep` 可在没有新请求到达时显式记录期限届满。


## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放前先签发三阶段扩流承诺，开放后普通流量按第一阶段的额度（4 次）与在途上限（2 个）有界进入新代次，而不是一次性放开。旧事故的三个样本留在历史表里，新窗口从零开始。

一般开放后旧代次在途流量完成仍可归档。扩流阶段的迟到结果同样按其准入代次归档，不能掩盖所属阶段的失败。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。
