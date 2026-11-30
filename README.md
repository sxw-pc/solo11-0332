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
| 统计恢复合同 | `contract.freeze`、合同化的 `evidence.capture`、`recovery.decide` | 可选的合成试验抽样账。首个结果前冻结零假设、1/8 误开风险、停止规则与合格操作员；每事故一份风险额度，见下。 |

## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放后旧代次在途流量完成仍可归档。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。

## 可选统计恢复合同

操作员票数路由保持默认且完全兼容；统计合同是叠加在合成试探上的可选抽样账，只处理最多 16 次合成试验，不宣称从现实数据证实独立性。零假设是：每个合格试验在已知历史下的条件成功概率至多 1/2，误开风险上限 1/8，全部风险以精确有理数（`fractions.Fraction`）表示。

合同必须在该事故第一张恢复票之前用 `contract.freeze` 冻结，封存内容绑定零假设、风险、停止规则、最多试验数与去重后的合格操作员集合。每起事故 `(route, epoch)` 至多一份合同，即一份误开额度；多次 capture、多张 grant 共用同一账户，不能重新获得额度。

合格试验按操作员去重：同一操作员的重试票不能成为新的独立试验，封存时账户自动纳入该操作员第一张已完成票据的全部结果，成功与失败都进只追加账本，无法挑选成功票或漏掉坏票。

两条互斥路线选择的是可承诺的停止时刻，数学不混用：

- `fixed_six`：预先承诺 6 次完整抽样，仅在终点做一次检验，6 次全成功才开放，零假设下误开概率至多 (1/2)^6 = 1/64 ≤ 1/8。前三次成功仍为 `waiting`，反复查看不产生任何检验。
- `sequential`：非负证据过程 E₀=1，成功乘 2、失败乘 0。零假设下它是非负上鞅，Ville 不等式保证任意（含数据相关）停止时刻越过边界 E≥8 的概率 ≤ 1/8。连续三个不同操作员成功即到边界，可随时合法停止；任何失败使证据永久归零（拒绝边界）。这不是把固定样本尾概率塞进随时分支。

`evidence.capture` 带 `contract_id` 时把封存时刻的账本序号快照写入案例；`recovery.decide` 只复核该固定前缀，封存后才到的票据不能改动证明。证明通过并一般开放后合同置为 `consumed`，其成功序列与已消费额度不可复用；之后真实再次熔断会产生新的 `(route, epoch)` 事故，必须冻结全新账户，原证明与开放结果仍可独立回放。
