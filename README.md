# 岸桥地热供暖联调站

用于区域供暖站的离线联调。值班员从热源探头、支路阀位和两端累积热量计的报告判断是否能承诺供热，发起换源，在收到现场确认之后办理热量签收。所有样本和单位均为合成输入。项目不会连接实际控制器。

## 运行

需要 Python 3.11 或以上，使用标准库及 Python 自带的 SQLite。仓库根目录运行以下命令。

```sh
python -m unittest discover -s tests -v
python -m compileall -q heatsite
python -m heatsite --compact exercise examples/shift.json
```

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
- `reserve` 绑定一个区域、一项时间窗和一个热源。其 `demand` 接受出力需求、最低可接受量与最低温度。共用管段按同时预约的实际区间计入。所有热源能力来自当前证据，预约时的估计须在换源时重新查证；到期且未实关的路径仍占容量。
- `transfer` 为预约申请现场换源。关闭并收到真实稳位后才申请打开；`accepted` 只表示命令已收到。设备反馈必须是同一代次、相应命令、命令有效时内采集。超过命令时限未确认的操作进入人工核对，迟到的实况可作为核对材料。 `recover` 使用当前最新实际阀位，处理继续或放弃。 `isolate` 走同样的实际关闭流程，不受预约是否已结束影响。
- `sign` 绑定预约和单个标准账期。热量签收需要在账期端点有两端累计读数，表启动代次、断链、最大采样间隔和实际供热路径均影响结论。差额超过限制或归属未知时等待更多证据。温度履约与热量签收分别报告。补报影响历史时可带原因签新的版本，旧版本可查。
- 值守事项可用 `open-case`、`assign-case`、`note-case`、`close-case` 办理。当班人交接需要提交当前负责人。阀位、供热与有争议的账期各有自己的解除条件，以实际证据核查。备注不能自行解除现场阻塞。

查询接口包括 `quote`、`station`、`district`、`device`、`transfer`、`calendar`、`energy`、`receipt`、`receipts`、`commands`、`history`、`handoff`、`statement`、`trace`、`case`、`cases`、`signals`、`check`、`forecast` 和 `windows`。容量前看基于当时读数与已登记占用，给出候选边界与风险，不会实际发新预约。审计、签收链和历史报文可以独立读取；日常办理以数据库中最新状态为准。
