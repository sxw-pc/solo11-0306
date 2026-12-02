# 协议协商服务路由台

地图印版服务接收不同版本的请求与回执。编辑端要知道，在本地印版满载、异地只接旧格式或替代设备换代时，哪些请求还能完整交付，哪些字段可按批准的契约省略，哪些新的回执能接管原绑定。输入为虚构的消息、授权、端点和回执。

在项目根目录用 Python 3.11+ 运行。运行时依赖标准库和 SQLite。

```powershell
python -B -c "import wireroute; print(wireroute.__file__)"
python -B -m wireroute --db routes.sqlite demo
python -B -m wireroute --db routes.sqlite audit
python -B -m unittest discover -s tests -v
```

演示先证明无权丢水印的原始消息没有可用异地路由，随后同一消息在批准可省水印的预览契约下绑定异地。另一个绑定为本地 relay 保留席位，拒绝回执串单，再用有效回执完成切换。每个 `fixtures/*.json` 数组都能用 `apply FILE` 单独执行，文件名给出顺序。CLI 的单事件入口接受 `DESK ACTION EVENT_ID JSON_ARGS`。下例可在演示结束后查询版本 2 之后的变化。

```powershell
python -B -m wireroute --db routes.sqlite resolver delta inspect-coast '{"binding":"coast","after":2}'
```

| 入口 | 独立工作 | 业务状态 |
| --- | --- | --- |
| `wire` | `codec` 和 `transform` 定义模型，`grant` 批准契约，`preview` 在无端点的情况下裁定交集 | 线协议规范、方向化转换、独立签发的字段义务 |
| `placement` | `endpoint` 发布下一代端点，`check` 解释位置、访问范围、容量和协议适配 | 端点世代、当前指针、按物理端点计算的席位 |
| `resolver` | `bind` 建立绑定，`offer` 暂留候选，`confirm` 核对活跃回执，`promote` / `cancel` 处理切换，`release` 释放席位，`delta` 返回变更 | 活跃及候选票据、回执、绑定状态、带前后帧的增量视图 |
| `intake` | `receive` 登记缺 codec 标识的回收帧并裁定歧义，`evidence` 登记绑定原文件的独立证明，`admit` 把已确认解释写成原版/派生请求，`fetch` / `inspect` 取回 | 原文件与内容哈希、候选解释、证据批准、固定到 codec 的导入请求及显式派生身份 |

## 线协议和路径

一个线协议 ID 是不可变版本。请求和应答分别定义语义字段、线上键和表示类型。`folio1.rev` 使用 JSON 整数，`relay2.r` 使用规范十进制字符串。布尔位可以在 JSON 布尔值和整数位之间转换。字段数量、可识别类型和事件批大小均受输入契约约束。

转换边是单向且按作用域授权的，只能保留两端都有的字段。搜索在「当前协议、剩余字段集、跳数」上进行，最多六跳，优先少丢字段，再比转换成本、跳数与稳定字典顺序。请求保留实际输入字段，除非调用方、服务方及独立字段管理方明确批准例外。应答方向有独立的必选字段与路径。投递跑过每一跳的解码和重新编码，最终帧必须匹配计划。

## 放置和交接

端点必须启用、服务及访问范围匹配，并在本地限定或跨区许可下有足够容量。满足门槛后优先保留内容，其次优先同区，再按转换成本、剩余容量和端点标识稳定决策。端点发布只能推进一代，旧票据仍计入物理端点的容量。已占有的世代发生变化时，视图立即标出 `generation_changed`。

手动切换先开一张候选票，占用其容量。转换回执必须带候选挑战值，应答转换后还须提供全部必需字段，业务标识与版次要和原请求一致。遇到不匹配、变代或容量不足，旧票仍有效地占有席位。候选可以取消并重新放置，确认有效后以一个事务交接指针和释放旧容量。版本游标只在绑定视图真实变化时前进，失败不吞变更，退出后保留撤回记录。

## 缺 codec 标识的旧柜帧导入

从旧机柜收回的印版请求只有线上键（例如 `{"x":"coast","y":"winter","rev":7}`），没有 codec 标识；两个合法 folio 版本可以都解码它，却把 `x`/`y` 分别解释成 `job`/`layer`（语义互换）。`intake` 桌只在已注册请求 codec 上做稳定顺序的解码探测，最多处理两种解释，绝不按排序取第一个：

- `intake receive ID {"file":...,"frame":{...},"draft":...}` 登记原文件（保存原始帧与内容哈希）。两种语义都可解码且后续语义不同时返回 `ambiguous`，文件保持 `pending_review`，不产生请求。
- `intake evidence ID {"evidence":...,"file":...,"codec":...,"role":"sender|archivist|content_owner","approver":...,"approval":...,"content_hash":...}` 登记独立证明。授权沿用角色声明模型：`approver == approval` 才算有效批准；证据按文件与哈希绑定，针对另一份原文件的证明不能背书本文件。
- `intake admit ID {"request":...,"file":...,"lane":"original|derived","derived_from":...}` 发证请求。原版车道需要一份绑定该文件、指向发送端原版 codec 的 `sender` 证据；派生车道需要档案管理员与内容负责人两个独立主体对**同一目标 codec** 的有效批准，并显式链接到原版请求。证据不足或批准权威不符返回 `pending_review` 与 `blockers`；选定 codec 无法按其词汇读取实际帧（例如 `rev` 是整数而 schema 要求十进制字符串）时返回 `request_withheld/interpretation_unreadable`，不写请求。
- 导入请求固定为 `{"origin":<codec>,"frame":<原始线上帧>,"message":<语义消息>}`，可直接交给 `placement check`（`origin`/`frame` 参数）选配端点；请求 ID 是业务键，派生请求使用独立 ID 并带 `derived_from`，两份请求不会归并。已导入请求按 ID 取回时直接返回旧批准固定的记录，不再对增长后的候选集重新裁定；后续同形 schema 或新证明只追加历史，不回写原版语义。新文件仍按当前 codec 集合判定。

所有 `intake` 事件与其他桌一样进入事件日志和批次，`apply` 可重放，`audit` 比较全部业务表（含 `frame_files`、`frame_evidence`、`frame_requests`）。验收场景见 `tests/test_frame_intake.py`。

## 重放和运行边界

`apply` 一次提交一个数组。无效事件使整批回滚。重复的事件 ID 携带内容相同可复用既有结果，冲突内容拒绝。业务拒绝会作为结果保留。`audit` 另建空库，只重演原始批次并比较决定和所有业务表；非零退出表示核验失败。`snapshot` 查询当前投影。

本地模型以角色声明代表授权，以确定性挑战绑定票据和消息。它不建立真实会话、不会发包，不模拟 RPC 截止时间或入口连接排空。已注册的编码词汇、确定性路径策略及本地逻辑容量是运行边界。
