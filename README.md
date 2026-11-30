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
| 持久试探 | `probe.issue`、`probe.complete`、`probe.sweep` | 恢复票由冷却和并发上限约束；占用到票据期限或完成为止。维护票另有目的绑定窗口、硬上限和期限，已用名额不返还。维护票同时占用路由级物理执行槽（每路由每代次两个）。 |
| 维护撤回 | `maintenance.recall`、`backend.fence`、`probe.stop` | 签发方在窗口关闭前撤回窗口，只停止签发新票；已发票据保持原状态并照常归档。撤回不退还累计额度，也不释放物理槽。提前结束在途工作的唯一凭据是独立后端记录的围栏回执（`backend.fence` 由可信后端录入），`probe.stop` 只在原代次未退役且票据仍可停止时释放一个槽。 |
| 证据和恢复 | `evidence.capture`、`recovery.grant`、`recovery.revoke`、`recovery.decide` | 封存当前事故的实际成功票，按独立操作员计票。新坏票可否决旧证据。`maintenance-controller` 签发维护权限，`release-controller` 签发一般开放权限，各自限定使用人和期限。 |

## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放后旧代次在途流量完成仍可归档。

维护窗口生效后，签发方仍可撤回尚未兑现的试探权。撤回是独立事件：原 grant 保留原签发时刻、已用额度和每张实际票据，撤回只阻止旧窗口继续发票，任何新 issue 都不能借旧窗口。撤回不等于后端工作消失：在途票据保持 `pending`，继续照常完成并归档；行政撤回不会把它们改成 `cancelled`，也不释放执行槽。释放槽只能来自票据的真实完成、自然到期后的真实完成，或独立后端的已停止回执（`backend.fence` 由 `trusted-backend` 录入，`probe.stop` 在原代次仍活跃时应用）。退化代次后的迟到旧回执只归档为 `stale_stop`，不释放、不消费、不使新窗口失效。

两个窗口共用同两个物理槽：甲用满后乙被撤回甲也不得直接使用；只有甲的真实完成或受证停止，乙才按实际腾出的槽数获得额度。本地 `expired` 只表示期限已过，仍等待真实完成或后端停止凭据。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。
