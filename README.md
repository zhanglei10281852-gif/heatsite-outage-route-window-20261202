# 岸桥地热供暖联调站

用于区域供暖站的离线联调。值班员从热源探头、支路阀位和两端累积热量计的报告判断是否能承诺供热，发起换源，在收到现场确认之后办理热量签收。所有样本和单位均为合成输入。项目不会连接实际控制器。

## 运行

需要 Python 3.11 或以上，使用标准库及 Python 自带的 SQLite。仓库根目录运行以下命令。

```sh
python -m unittest discover -s tests -v
python -m compileall -q heatsite
python -m heatsite --compact exercise examples/shift.json
python -m heatsite --compact exercise examples/maintenance.json
```

`maintenance.json` 演练的是管段检修全过程：运行期新增管段与同源第二条路径、申请检修窗口、按区域分批改路、取得施工许可并开工、完工后复供；最后回查班次热量表对原承诺、计划切换、实际改路和供热空档的解释，以及施工许可的最终状态。

演练使用独立临时台账。初始站点有两个热源、三个换热区和共用干管。演练先预约并办理供热，再接收双表读数；一条迟报断链使原验收证据失效，签收链保留两个版本。可将演练替换为同格式的其他站点和事件。运行可持久的本地台账时，将文件放在可写目录。

```sh
python -m heatsite --db station.sqlite3 init examples/site.json
python -m heatsite --db station.sqlite3 query station
python -m heatsite --db station.sqlite3 submit report.json
python -m heatsite --db station.sqlite3 batch reports.json
python -m heatsite --db station.sqlite3 query handoff
```

`submit` 接受一个 JSON 对象，`batch` 接受数组，在一个事务中处理。查询体和操作都可使用 `-` 从标准输入读取。成功返回 JSON 和退出码 0，输入或业务拒绝输出结构化错误和退出码 2。系统 IO 和存储问题使用退出码 3。Python 调用方可以用 `Station.opened(path)`，调用 `submit`、`submit_many` 和 `query`。

## 站点协议

- 配置定义设备装位、共用管段、热源到区域的允许路径和容量。温度使用合成的十分之一度，功率使用整数单位，热量为每刻功率单位的累积。时间为单调仿真整数。窗口左闭右开，测量值区间两端包含。
- 操作外形为 `id`、`kind`、`now`、`body`。相同操作号和同一请求重试返回原结果。接收时钟递增，迟报仍携带原 `captured`。报文的 `device/generation/boot/seq` 确定现场身份，`boot` 操作登记有效启动点。设备的定时断链和真实重连分别报告。恢复连接后必须再次收到真实工况。
- `reserve` 绑定一个区域、一项时间窗和一条路径。其 `demand` 接受出力需求、最低可接受量与最低温度，也可带 `route`。同一热源到同一区域只有一条路径时，可用热源名；出现第二条同源路径后必须显式指出路径编号，否则拒绝为 `route-ambiguous`。共用管段按同时预约的实际区间计入。所有热源能力来自当前证据，预约时的估计须在换路时重新查证；到期且未实关的路径仍占容量。
- `pipe`、`route` 在运行期新增管段和路径，写入站点配置并保留既有历史。`retire-pipe` 停用管段，要求每个换热区与热源都还有不经过该管段的路径；历史预约仍可停留在原管段上以便回查原承诺。
- `transfer` 为预约申请现场换路，目标是预约所绑定的路径；也可用 `target_route` 指向同区另一条路径。关闭并收到真实稳位后才申请打开；`accepted` 只表示命令已收到。设备反馈必须是同一代次、相应命令、命令有效时内采集。超过命令时限未确认的操作进入人工核对，迟到的实况可作为核对材料。路径标识：同源唯一时用热源名，同源多路时必须用路径编号；只回报热源而无法区分支路时，区间仍建立但不记路径，按“可能仍占原管段”处理。 `recover` 使用当前最新实际阀位，处理继续或放弃。 `isolate` 走同样的实际关闭流程，不受预约是否已结束影响。
- `maintenance` 提交管段检修窗口，返回计划与评估。评估列出经过该管段的支路、独立区域、未来可能重新启用该管段的预约与换路，以及区域允许中断时长；计划中的替代路只作候选，不计为已可用容量。`stage-maintenance` 逐个区域改路：已形成物理区间时先结束原区间，再按新预约发起换路，必须等关闭与开启两份现场回证；尚未送热时直接改绑。`adjust-booking` 在授权下缩减受影响的预约，原承诺保留。`extend-maintenance` 延续窗口、`defer-maintenance` 推迟（已完成的改路保留、许可撤销）、`resume-maintenance` 恢复计划、`cancel-maintenance` 取消。
- `request-permit` 只在所有相关支路已由路径编号证实离开、且没有未来安排重新启用该管段、备用路能履行现有最低供温供量时签发许可；开工时 `start-maintenance` 重新核查，条件变化即作废。`finish-maintenance` 记录完工，`restore-maintenance` 逐段经换路回原路径并在全部到位后关闭许可。许可一经撤回或关闭，后续申请必须依赖此后新的现场观察，旧回报不能使许可重新成立。
- `sign` 绑定预约和单个标准账期。热量签收需要在账期端点有两端累计读数，表启动代次、断链、最大采样间隔和实际供热路径均影响结论。差额超过限制或归属未知时等待更多证据。温度履约与热量签收分别报告。补报影响历史时可带原因签新的版本，旧版本可查。
- 值守事项可用 `open-case`、`assign-case`、`note-case`、`close-case` 办理。当班人交接需要提交当前负责人。阀位、供热与有争议的账期各有自己的解除条件，以实际证据核查。备注不能自行解除现场阻塞。

查询接口包括 `quote`、`station`、`district`、`device`、`transfer`、`calendar`、`energy`、`receipt`、`receipts`、`commands`、`history`、`handoff`、`statement`、`trace`、`case`、`cases`、`signals`、`check`、`forecast`、`windows`、`routes`、`maintenance`、`maintenances` 和 `permit`。`statement` 按实际采信的路径解释每个账期，区分计划切换、真切换与供热空档，并给出每个预约的原承诺。`trace` 除 `receipt`、`transfer`、`booking` 外也接受 `maintenance` 与 `permit`。容量前看基于当时读数与已登记占用，给出候选边界与风险，不会实际发新预约。审计、签收链和历史报文可以独立读取；日常办理以数据库中最新状态为准。
