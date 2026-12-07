# 档案装具规格与供应商资料检索

广陆市档案装裱组要给一批旧相片找到尺寸合适的封套。内控规格规定基材和工作湿度，供应商表列了可采购的实际尺寸，但两个来源的单位和朝向可能不同。

将装具内控规格和在有效期内、允许引用的供货资料按材料身份对齐，统一换算为毫米后比较四边净空与尺寸，给出附原文的采购备选。

## 数据与在线操作

- `collections` 保存馆员已确认的材料时点和目录代数。只有可信接入方可登记时点、更新来源及授权。时间用同一个业务时钟的整数刻度表示，样例的 10 和 20 对应资料台账的两次收件处理。
- `source_versions` 保存来源修订、接收时点、生效区间、范围和引用摘要。当前已知的头版本若过期、撤下或尚未启用，旧版不会回填。`postings` 对标题、原文和业务字段生成带权倒排词项。
- `authority` 保存操作人的范围与可交付渠道。调用方需要校验真实操作人身份，示例的 `actor` 仅为可信接入方所填写的标识。访问历史问答时照常核对当前权限。
- `reader_turns` 保存问题和答复证明，`handoff_receipts` 绑定原问答回合。在预览、交付或再次获取时重新合成当前引用，生成带版本指印的答复。

| 操作 | 用途 |
| --- | --- |
| `establish-collection` | 登记收件台账和初始业务时点 |
| `register-enclosure-references` | 单事务导入来源修订，按行隔离脏数据 |
| `grant-reader-scope`、`revoke-reader-scope` | 增加或关闭指定操作人的授权纪元 |
| `find-documented-enclosure`、`citation-coverage` | 依据 `words`、`substrate`、`humidity`、`object`、`clearance`、`fit` 归集证据并检查引用命中 |
| `open-enclosure-inquiry`、`refine-question`、`reread-answer` | 开展追问，按原回合刷新实时答复 |
| `allocate-enclosure-inquiry`、`answer-enclosure-inquiry`、`reread-enclosure-inquiry` | 把当天唯一一条供应商答复归给一个批次，并冻结候选原文供答复后回查 |
| `prepare-handoff`、`issue-handoff` | 根据可交付判断生成并核验交接凭证 |
| `advance-reading-clock` | 按预期时点原子前移有效窗口 |

### 单条答复的批次归属

`allocate-enclosure-inquiry` 每批给出 `query` 与不可逆损失档位 `loss_if_missed`
（`procurement_halt` > `event_slot` > `schedule_slip` > `rework`），一次事务算完所有批次，
只把答复判给一个批次。排序先看损失档位，再看 `deadline`，最后才用 `submitted`；
提交早晚不能压过材料断供这类更重的损失。`allocation_id` 是这条答复的槽位：相同输入
重试复用原结果并标 `replayed`，换输入复用同一槽位返回 409 `inquiry_conflict`；
`answer-enclosure-inquiry` 只把状态推进到 `answered`，原批和当时可见的内规、供货原文
都沿 `patches` 冻结保存，`reread-enclosure-inquiry` 按冻结原文回查，另以 `changed`
标出内控已更新。

从空数据库运行 `python3 -m service --db state/demo.sqlite3 demo`，逐项检查正常答复、导入拒绝、未来修订、旧回执失效与撤权结果。可以保留两次导入结果核对幂等性，若要完整重放请换用一个全新的数据库路径。

## 边界与退化

- 混用厘米与毫米时统一为毫米，像素等无法换算的单位隔离。
- 净空应分别为对象四边预留，恰好等宽可以通过。
- 旋转要求查询、供应商说明和全部馆内规范共同允许。
- 环境湿度按两类资料中收紧的要求校验。
- 供应商资料缺失或失效时无法仅凭内部规范出候选。
- 适用基材不匹配的记录不进入比较。
- 面积余量相同时按材料和货号稳定排序。
- 新版内控证据会使旧交付记录失效，但已答复的问询按冻结原文回查，只标记 `changed`。
- 一个 `allocation_id` 只归一个批次；重试不占用新槽位，换批次内容复用同一槽位会被拒绝。
