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
| 持久试探 | `probe.issue`、`probe.complete`、`probe.sweep`、`probe.calibrate` | 恢复票由冷却和并发上限约束；占用到票据期限或完成为止。维护票另有目的绑定窗口、硬上限和期限，已用名额不返还。 |
| 证据和恢复 | `evidence.capture`、`recovery.grant`、`recovery.revoke`、`recovery.decide` | 封存当前事故的实际成功票，按独立操作员计票。新坏票可否决旧证据。`maintenance-controller` 签发维护权限，`release-controller` 签发一般开放权限，各自限定使用人和期限。 |

## 录入时刻与实际发生时刻

路由单调时钟只表示本地台账的**录入时刻**（`issued_at`、`observed_at`、`at`）：不同采集节点转交的结果先入库不等于先探测。`probe.issue` 与 `probe.complete` 可携带 `occurrence: {"domain", "reading"}`，由可信采集者证明事件在某时钟域上的实际读数；不带该字段的旧精确输入归一到内置 `route` 域、零偏差，语义不变。

`probe.calibrate` 由独立角色 `time-calibrator` 给出某域的有界整数偏差（不连接真实时间服务器），每条路由至多两个外部域，校准只能向内收紧。读数按当时校准切面展开成真实时间区间 `[reading+lo, reading+high]`；携带发生证明的票每条路由至多八张。

`evidence.capture` 封存时冻结当时的校准切面、每张票的整段发生区间与三值顺序结论（`after`/`before`/`unknown`）。同域两个读数共享同一个未知偏差：读数严格有序就在**所有可行偏差下**成立，可由 `inference: "joint"` 用于恢复；保守合同 `inference: "conservative"` 不做联合推断，任何不确定都拒绝封存。两个独立域之间只承认整段区间不相交的确定顺序，不允许各票自取有利端点。未知的先后原样写为 `unknown`。

票据的有效期与事故范围门禁核验**整段**可能发生区间：区间必须全部落在原事故内、票据有效期内且不晚于录入时刻，任一单端点都不能代替整段核验。封存之后补录真实坏结果或收到收紧校准，只会通过 `recovery.decide` 的重新评估影响后续结论；封存行、摘要与当时结论按原精度保留，后来知道的范围绝不回写旧记录。

## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放后旧代次在途流量完成仍可归档。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。
