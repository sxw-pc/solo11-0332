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
| 联合能力 | `dependency.define`、`seed.register`、`seed.verify`、`recovery.joint_decide`、`recovery.isolation_permit`、`recovery.isolation_verify`、`recovery.isolation_open`、`traffic.adjudicate` | 至多 4 条路由可声明依赖能力合同，每条路由至多两个依赖槽，槽内是按顺序替代的服务组。能力只来自当前可用的外部种子（独立合成验证）或已证明可启动的联合成员。 |

## 联合依赖能力合同

支付路由自身试探通过，只证明本路由票足，不代表整条调用链可用。持有合同的路由必须通过联合恢复重开；普通 `recovery.decide` 对其拒绝（`joint_contract_required`）。

能力以最小不动点求解，允许依赖图有环：

- 外部种子由 `seed.register` 登记、`seed.verify` 记录独立可信的合成验证，最新一条记录决定其 `available`/`open`。联合成员只有在已经封存依赖切片、建立能力且当前仍处 `general` 模式时，才能向他人供给。
- 环内成员不能互相引用尚未成立的恢复结论制造第一份能力。A 依赖外部 C 或 B、B 依赖 A 时，C 开路则 A、B 各自的成功票不能把环自证为可启动（`ungrounded_dependency`）；C 可用时先由 C 支撑 A，再由 A 恢复 B。
- 恢复成功后 C 再次开路，按当时 A、B 已成立的能力重新裁决：A 可切换到 B，环不被机械撤销。
- `recovery.joint_decide` 封存一个依赖切片（`joint_slices`/`slice_supplies`），切片内每个依赖的供给都对应同一份已封存切面，并记录采用依据（`seed:`、`route:` 或 `isolation:` 前缀）。

### 两种启动协议

1. **逐个恢复（有独立外部种子）**：按真实接地顺序对每个成员执行 `recovery.joint_decide`。没有外部种子的环会一直等待，不会放行。
2. **全组隔离启动窗口（独立批准）**：`isolation-controller` 通过 `recovery.isolation_permit` 批准一个有界窗口；窗口内普通流量一律阻断，`recovery.isolation_verify` 记录有界合成调用。每个成员至少一次成功合成调用、且组内依赖在同一隔离不动点内可解析后，`recovery.isolation_open` 整组一起开放。隔离许可本身不代替能力验证；引用窗口外未成立成员仍返回 `ungrounded_dependency`。

### 恢复后的开路与替代

联合能力建立后，被实际采用的依赖再次开路时，`traffic.admit` 对每个**新**请求重新裁决：按合同顺序寻找仍可用的替代，触发 `substituted`；全部替代失效则该槽 `lost`，新请求以 `reason=dependency_open` 阻断。`traffic.adjudicate` 可在不放行流量的情况下显式裁决并落事件。已经完成的准入请求归属和结论保持原样，替代失效不会重写历史 `traffic_admissions`。

## 夹具发生的事

payments 在 t=3 已有一次异常、一次成功、一次超时，因此以 2/3 坏样本打开熔断器。t=5 的恢复票申请仍在冷却期。t=6 的第一张票在 t=9 边界到期。随后 north 和 south 各完成一张恢复票，值班人员把两票封存。维护授权允许 lead 在五秒及两张票的范围内工作，普通请求仍阻断。一般开放授权在同份证据上通过后，活跃旧票退出，普通流量进入新代次。旧事故的三个样本留在历史表里，新窗口从零开始。

维护试探的完成只记录维护动作。证据使用已完成且未过期的恢复票。成功票的签发时刻必须晚于仍在证据寿命内的最后一次坏试探。一般开放后旧代次在途流量完成仍可归档。

`audit` 对输入库只读，在独立空库重放原始命令并逐条核对原结果、命令链和业务投影；发现差异返回 1。角色由本地可信调用方提供，运行范围仅限模拟数据。
