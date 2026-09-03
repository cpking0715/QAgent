# QAgent 产品评审报告（2026-09-02）

> 评审人视角：资深产品经理 + 全栈工程师
> 评审范围：`qagent/`（服务端 / Agent 流水线 / 解析导出 / Web 前端）、`deploy/`、`tests/`、文档
> 结论先行：**产品核心价值链路（文档 → 测试资产）成立、工程底子好，但存在 6 个 P0 级正确性/安全缺陷与一批体验硬伤，本评审已全部修复 P0 与主要 P1（附回归测试），并给出后续路线图。**

---

## 1. 产品定位与现状盘点

**一句话定位**：面向测试团队的"需求文档进、可执行测试资产出"的确定性流水线 Agent，主打内网多人 Web 协作 + CLI/CI + IDE Skill 三入口。

**核心资产**：
- 9 步固定流水线（需求 → 方案 → 风险 → 矩阵 → 用例 → 评审 → 校验 → 导出），脚本侧兜底保证结构合法；
- 分阶段人工确认工作流（分段生成 → 在线编辑 → 续跑），切中真实评审节奏；
- 批次并行 + 断点续跑 + 秒级取消 + 流式尾流，长任务的可用性设计超出同类内网工具平均水准。

**主要风险面**：正确性静默劣化（结构合法掩盖内容缺失）、异常兜底链不完整导致卡死、内网部署的鉴权与数据边界、单文件前端的健壮性。

**评审基线**：`pytest` 163 例中 1 例因测试自身竞态失败（`test_phase4.py` 断言写死批次编号，并行下首个失败的 LLM 调用来自哪个批次不确定）。

---

## 2. 本次已修复（P0 / 主要 P1，均附回归测试）

### 2.1 正确性（最严重）

| # | 问题 | 影响 | 修复 |
|---|------|------|------|
| P0 | **跨批次用例 ID 冲突**：各批次 LLM 自编号 `TC-XXX-001`，`merge_cases` 按 id 后写覆盖，真实用例被占位 stub 静默替换，`success=True` 无任何提示 | 交付物内容级丢失，且丢哪批取决于完成顺序（不可复现） | 批次内按场景 SC 确定性重写 id（`rekey_cases_by_scenario`，`parsing.py`）+ 合并后按场景号排序；prompt 同步明确 `SC-001 → TC-SC-001` 规则 |
| P0 | **LLM 读体阶段网络异常未包装**：`socket.timeout`/`IncompleteRead`/`ConnectionResetError` 绕过重试（消息前缀协议不匹配）与批次容错（非 RuntimeError） | 长流式生成期间任何一次网络抖动 = 整任务失败，与"单批失败不拖垮整轮"的设计目标直接矛盾 | `_complete_once`/`_read_stream` 统一包装为可重试 `RuntimeError`；`content=None`/空流也按可重试处理；`finish_reason=length` 打 WARNING |
| P0 | **start_run 无互斥**：并发两个 run 请求都读到非运行态 → 双跑、日志互清、产物二次覆盖、双倍计费 | 多人/双击场景真实可触发 | 状态检查与置 running 移入 `job_lock`（`service.start_run`） |
| P1 | `retry_limit=0` 时 `_step_matrix` 引用未定义变量 `m_rows` 崩溃 | 配置即崩 | 循环前初始化 + `retry_limit<=0` 走"跳过校验直接采用"路径（与 `_step_validate` 旧行为一致） |
| P1 | `parse_requirement_items` 的 ValueError 穿透为裸 traceback | 方案格式小滑坡 = 整跑硬崩且无中间产物提示 | 矩阵/用例规整入口转为可读 RuntimeError；CLI 异常捕获扩为 `(RuntimeError, ValueError, OSError)` |
| P1 | `_repair_cases` 修正循环的 LLM 调用无保护 | 收尾阶段一次抖动毁掉全部已生成产物 | 失败保留当前用例进入下一轮校验 |
| P1 | **docx 摄入丢失全部表格**（python-docx `paragraphs` 不含表格） | Word 版 PRD 的 API 清单/字段约束"合法地漏测"，最难发现的漏测源 | 遍历 `doc.tables` 拼接（保持表格行结构）；`.doc` 旧格式从支持列表移除并给出明确指引 |
| P1 | yaml 围栏只认 ```` ```yaml ```` 精确写法 | ```` ``` yaml ```` / ```` ```YAML ```` 变体导致解析失败重试耗尽 | 围栏正则宽容大小写与空白 |
| P2 | `SC-\d{3}` 在 4 位编号（≥1000 场景）下 findall 只咬前三位 | 大矩阵覆盖判定与校验互相矛盾 | 统一 `SC-\d{3,}` |

### 2.2 安全

| # | 问题 | 影响 | 修复 |
|---|------|------|------|
| P0 | **飞书回调空 token 绕过**（`if expected and token and ...`）且处理器异常直接 500 | 伪造事件注入文档/消耗 API Key/线程 DoS；飞书按 5xx 重推造成重复消费 | token 缺失或不匹配均拒绝（常量时间比较）；`handle_feishu_event` 整体兜底永远返回 200；飞书文件加扩展名白名单与非空校验 |
| P0 | **非回环绑定 + 无口令 = 完全开放**，且 `/api/settings` 可改 `base_url` 把本机 API Key 发往任意地址 | 部署即触发 | `serve()` 对非 127.0.0.1 且无 token 的启动直接拒绝（`QAGENT_ALLOW_NO_TOKEN=1` 显式跳过）；上传体积上限 50MB；SSE token 比较改 `hmac.compare_digest` |
| P1 | Markdown 链接未过滤协议，`javascript:` XSS 注入面（输入文档预览） | 诱导上传恶意"需求文档"即可注入 | 链接目标协议白名单（http/mailto/#//相对路径），其余降级纯文本 |

### 2.3 可靠性

| # | 问题 | 修复 |
|---|------|------|
| P0 | 异常处理器自身写盘失败 → 任务永久卡 running | `_ensure_terminal` 兜底复查 + 强制置 failed |
| P1 | chat.jsonl 单行损坏 → 接口永久 500 + SSE 重连风暴 | 坏行跳过；读取容错 `errors="replace"` |
| P1 | meta.json 断电半写 → 任务不可见不可删 | 坏文件隔离为 `.corrupt` 并重建最小 meta（status=failed，错误信息可见），任务可删 |
| P1 | SSE 无心跳：死连接/卡死任务线程永久泄漏 | 15s 心跳注释帧 + 6h 连接生命周期上限 |
| P1 | Ctrl+C/SIGTERM 后进程挂数分钟（executor 等在途 600s LLM 调用） | `service.shutdown()`（`cancel_futures=True`）+ SIGTERM 处理；只关自建的 executor |
| P1 | chat/review 把 failed 任务"洗白"成 ready | 保留进入 revising 前的 failed/cancelled 状态 |
| P2 | `save_artifact` 运行中可写、非原子 | 运行/修订中拒绝编辑；tmp+replace 原子写 |
| P2 | delete 与 start_run 竞态 | delete 持 `job_lock` 后复查状态 |
| P2 | 坏 job_id / 坏 JSON 导致 500 而非 400 | GET/DELETE/PUT/POST 各路径补 ValueError/JSONDecodeError → 400 |
| P2 | `stop_after` 延迟到流水线线程内才校验 | `start_run` 入口校验，接口直接 400 |

### 2.4 前端体验（index.html）

| # | 问题 | 修复 |
|---|------|------|
| P0 | **IME 组词 Enter 误发**：中文输入法选词回车把半成品消息发给 LLM | `isComposing`/`keyCode 229` 守卫（聊天框 + 口令弹窗） |
| P0 | **系统性无错误捕获**：后端 500 = 按钮没反应；上传失败文件队列已被清空无法恢复 | `createAndRun` 失败退还文件与文字；`send/run/select/refreshJobs` 全链路 try/catch + toast；全局 `unhandledrejection` 兜底；`run` 启动失败从静默吞掉改为可见 toast |
| P1 | SSE 断线 600ms 固定重连、任务删除后死循环 | 指数退避（600ms→10s 上限）+ 404 自动回欢迎页 + 连接提示 |
| P1 | 预览/编辑绕过 `api()`：错误 HTML 灌进编辑框，一保存即覆盖产物 | `apiText()` 统一 401/错误通道；编辑载入失败不进编辑态 |
| P1 | 输入文档与产物同名时预览二义（产品文案鼓励上传同名种子文件） | 下拉 value 加 `input:`/`artifact:` 前缀，同名双入口都可达（产物侧标注"（生成产物）"） |
| P1 | SSE 每秒全量重建对话流 DOM：选中文本被反复清掉、长任务卡顿 | 结构签名未变走轻量路径：只替换状态卡（含尾流/日志滚动锚定），聊天记录 DOM 不动 |
| P1 | 移动端侧栏 `display:none`，新对话/历史完全不可达 | 汉堡菜单 + 遮罩抽屉；顶栏显示当前任务标题 |
| P1 | 拖文件拖偏 → 浏览器用文件替换整页 | 页面级 dragover/drop 拦截，拖到任意位置视为添加附件 |
| P2 | 文件不做前端预校验 | 扩展名/大小（50MB）即时过滤并提示忽略原因 |
| P2 | 并发 401 叠弹、前一 Promise 永久悬挂 | 口令弹窗共享同一 in-flight Promise |
| P2 | 深色主题 8 处硬编码色值游离令牌体系、注释漂移 | 收编为 `--raise/--raise-strong/--raise-line/--sunk` 令牌；注释同步为青瓷主色 |
| P2 | settings/openWith 无 Esc 关闭 | Esc 统一关闭最上层浮层；生成中离开页面 beforeunload 提醒 |

### 2.5 测试体系

- 修复竞态测试 `test_case_batch_partial_llm_failure_does_not_abort`（不再断言具体批次编号）；
- 更新 `test_list_jobs_skips_corrupt_meta_without_crash` → 新语义"坏 meta 隔离重建、可见可删"；
- 新增 `tests/test_hardening.py`（24 例）：LLM 读体异常/空内容/空流重试、跨批 ID 冲突消除与确定性排序、围栏变体、SC-1000、BOM/docx 表格/.doc 拒绝、chat 坏行、并发 start_run 互斥、failed 不被洗白、飞书鉴权三态与文件过滤、HTTP 4xx 语义、飞书处理器异常回 200、上传忽略报告、stop_after 入口校验；
- **当前全量 187 例通过**（两轮验证）。

---

## 3. 遗留问题（按优先级排序）

### P1（建议下一迭代完成）

1. ~~**Web chat 同步阻塞模型**~~ → **已修复**（2026-09-02 第二迭代）：Web chat 本就走异步 `start_chat`；本迭代进一步消除了"chat 终态 → start_run"之间的瞬变终态（SSE 曾会据此提前断流，e2e 复现），`revising → running` 现已无缝衔接；飞书同步路径保留（补 message_id 去重防重推重复消费）。
2. ~~**上下文护栏**~~ → **已修复**（第二迭代）：`full` 模式合计超 `prompt_full_max_chars`（默认 120k 字符）自动降级 sliced；`_bounded` 改为章节边界截断（先预留全部章节标题，再分配正文预算），消除"后半章节被系统性丢弃"的偏置。
3. ~~**stub 质量护栏**~~ → **已修复**（第二迭代）：QA Review 对占位用例标注 `WEAK` 并统计占比；生成路径占比超 `quality.stub_ratio_max`（rules.yaml，默认 20%）即校验失败进修正循环（错误携带 SC 编号，定向重生成）；复用用户自带产物的任务只出 WARNING 不拦截。
4. **IDOR/权限模型**：owner 仅用于列表过滤，知道 job id 即可读写删。单口令共享池是明确的取舍，但建议至少提供"任务级只读分享"能力。

### P2（择机）

5. 任务列表 API 无分页/搜索，目录全量扫描（上千任务后线性变慢）——**清理 CLI 已就位**（`qagent jobs list/prune`，第二迭代），API 分页待做；
6. ~~`data/jobs` 无保留策略~~ → **已修复**：`qagent jobs prune --before 30d [--yes]`（默认 dry-run，运行中任务跳过）；
7. chat.jsonl 无限增长且 stat 变更即全量重读；
8. `parsing.py` 职责过载，`infer_requirement_ref` 硬编码业务关键词应移入 rules.yaml；
9. `runner.py` 五张平行顺序表应合并为单表驱动的 `StepSpec`；
10. ~~死代码清理~~ → **已完成**：`build_qa_review_prompt`、`merge_documents_legacy`、`_START_CHOICES`、`_SC_IN_TEXT` 已移除；
11. xmind 仅 XMind 2020+ 格式（XMind 8 不兼容），可考虑 OPML 兜底；
12. `_PERF_HINTS`/文档关键词启发式换业务域即失准，配置化；
13. ~~SSE 终态无显式 `event: done` 帧~~ → **已修复**（第二迭代）：终态发送 `event: done`（载荷为最终快照），第三方客户端不再陷入重连循环；
14. 前端 `STEPS`/`ART_LABELS` 与后端双份硬编码，建议 job payload 下发元数据。

---

## 4. 迭代路线图

> **v2（2026-09-02 审核修订）**：v1 的框架（三阶段 + 北极星定位）经审核成立，但存在已过时条目、缺失依赖标注与验收口径、以及 4 个真实缺口。v2 逐项修订，每项附完成判据与依赖；已完成的 v1 条目移入 §6 记录，不再占位。
>
> 审核依据的事实核查：Web chat 本为异步（缺陷实为瞬变终态，已修，见 §6）；`bind_feishu` 为 1 会话↔1 任务且新文档重绑覆盖旧绑定；CI 仅跑 Python 3.11 单容器（README 承诺 3.9+）；`get_exporter` 仅有薄注册层（`ExportContext` 无方案/矩阵上下文）；MockLLM 不感知 `requirement_ids`，多批次真实形状集成测试无法构造。

### 已完成（v1 近期项，详见 §6）

- ~~Web chat 后台化~~ → 复核后不成立：Web 本异步，瞬变终态已修；飞书同步路径保留（需拿 reply 回消息）并补 message_id 去重；
- ~~上下文 token 护栏~~ → full 超限自动降级 + 章节边界截断已完成；
- ~~stub 占比护栏 + qa-review 低置信度标注~~ → 已完成（WEAK 标注 + 生成路径硬门禁）；
- ~~`qagent jobs prune` 清理 CLI~~ → 已完成（dry-run 默认）。

### 近期（1-2 周）——可靠性尾巴 + 数据地基（✅ 已全部完成，见 §6 第三迭代）

| 项 | 完成判据 | 状态 |
|---|---|---|
| 任务列表分页/搜索 API | `/api/jobs` 支持 `limit/offset/q`，只对返回页做逐任务装饰；前端侧栏搜索框 + 总数提示 | ✅ |
| chat.jsonl 增量读取 | 字节游标增量解析，长会话不再整文件重解析；追加前补换行防半截行粘行 | ✅ |
| 最小运行指标落盘 | 每次 run 落 `run-metrics.json`（步骤耗时、批次成功率、stub 占比、LLM 调用/token/字符量），失败/取消也记录 | ✅ |
| 安全审计 + IDOR 决策 | 深度扫描已出封印结论（见 §6）；IDOR 决策=维持单口令共享池 + 新增**任务级只读分享**（分享凭证仅授予详情/产物/输入预览三个只读端点，可撤销） | ✅ |
| CI 矩阵补齐 | `.gitlab-ci.yml` parallel matrix 覆盖 Python 3.9 / 3.11 / 3.12 | ✅ |

后续动作顺延至中期清单。

### 中期（1-2 月）——质量、规模与协作入口

- **生成质量回归评测集**（✅ 已完成，见 §7）：MockLLM 批次合成 + 20 需求多批次集成测试 + 结构基线 JSON 对比；此后 prompt/批次/解析改动跑基线再合入。中期其余项顺延。
- **多需求并发工程化**：输入文档集管理、按模块拆任务、批量运行面板。完成判据：一个 PRD 目录一键拆多任务并行跑，聚合页看进度。
- **知识沉淀（rules 全量配置化）**：启发式关键词（`_PERF_HINTS`/卡证票据等）移入 rules.yaml、团队规则包导入导出。依赖：**parsing.py 拆分与 runner StepSpec 重构搭车进行**（不单独排期，避免配置化代码落错模块）。
- **飞书会话模型**：~~内网长连接接入~~（✅ 已完成，2026-09-03：`FEISHU_WS=1` 出站 WebSocket 接收事件，复用既有事件处理链路，SDK 作为可选依赖 `qagent[feishu]`，见 §9）；群聊多任务（一个会话绑多个任务）或回复卡片带任务链接跳 Web，解决"群聊发第二份文档导致旧任务失联"。
- **导出生态**：Jira/Xray/TestRail 插件。落地子项：`ExportContext` 扩展（带上方案/矩阵/映射配置）+ 注册制插件表；需要各系统真实实例做联调环境。
- **可观测可视化**：基于近期落盘的运行指标做任务详情页图表；据此**决策** sliced 是否转正、CASE_BATCH_SIZE/MATRIX_REQ_BATCH 是否调整。
- OPML/Freeplane 导图兜底（小项，顺带）。

### 远期（季度）——从"生成工具"到"测试资产平台"

- **产物版本历史 → diff 式修订**（依赖链明确化）：先做产物快照/版本（重生成可回滚），再做需求变更的 R 级影响分析与受影响链路重生成。v1 把两者并列在多人协作下，v2 显式标注先后。
- **用例质量评分**：基于矩阵覆盖率、stub 占比、审阅问题与**评测集基线**的量化评分。依赖：中期评测集（没有基线的评分是拍脑袋）。
- **自动化衔接**：Playwright 脚手架生成、Allure 报告回灌（README 二期规划兑现）。
- **多人协作深化**：审阅批注、并发编辑冲突提示（当前同名产物 last-write-wins 静默覆盖）。

### 路线图风险登记

- 单维护者巴士系数低：近期/中期项均已按"可独立交付的最小块"切分；
- LLM 网关不稳：重试/流式取消/批次容错已兜底，剩余风险由运行指标暴露；
- token 成本随批次数线性放大：sliced 已可手动启用，转正决策等指标数据。

---

## 5. 验证记录

| 项 | 结果 |
|---|---|
| `python3 -m pytest`（多轮） | 第一迭代后 187 例全绿；第二迭代后 **200 例全绿**（新增 tests/test_quality_guards.py 13 例） |
| `python3 -m qagent.skills_gen --check` | 通过（SKILL.md 与 templates 同步） |
| 前端内联 JS `node --check` | 语法通过 |
| 浏览器冒烟 | 上传/范围确认/失败可见性/抽屉预览/删除 404 兜底/移动端导航 全部符合预期（第一迭代） |

## 6. 第二迭代记录（2026-09-02，同日跟进）

按"近期路线图"完成，回归测试见 `tests/test_quality_guards.py`：

| 主题 | 内容 |
|---|---|
| 质量护栏 | stub 判定（`is_stub_case`）+ QA Review `WEAK` 标注与占比统计；生成路径超阈值（rules.yaml `quality.stub_ratio_max`，默认 20%）→ 硬门禁进修正循环（错误含 SC 编号定向重生成）；复用路径仅 WARNING——"全套产物复用零 LLM"的产品保证不被破坏 |
| 上下文护栏 | `full` 模式超 `prompt_full_max_chars`（默认 120k）自动降级 sliced；`_bounded` 章节边界截断（标题全保留）；test-plan prompt 的 `[:8000]` 静默截断改为带标注的 `_bounded` |
| chat→重跑竞态 | 消除"chat 终态(ready 无产物) → start_run(running)"瞬变：确认重跑时跳过 chat 终态写入，`start_run(allow_revising=True)` 接管（e2e 曾稳定复现 SSE 提前断流） |
| 飞书去重 | message_id 内存去重（LRU 1000/24h），重推事件不再重复建任务/扣费 |
| SSE done 帧 | 终态发送 `event: done`（载荷为最终快照），前端双保险监听 |
| 任务运维 | `qagent jobs list/prune`（默认 dry-run，运行中跳过，统计释放空间） |
| 死代码 | 移除 `build_qa_review_prompt`（连同其测试）、`merge_documents_legacy`、`_START_CHOICES`、`_SC_IN_TEXT` |

> 第二迭代涉及文件：`qagent/agent/{prompts,runner}.py`、`qagent/{parsing,validation,rules,config,cli}.py`、`qagent/server/{service,app,feishu,jobs}.py`、`qagent/server/static/index.html`、`templates/rules.yaml`、`qagent.yaml`、`skills/qa-orchestrator/templates/rules.yaml`、`tests/`。

## 7. 第三迭代记录（2026-09-03，近期路线图五项全部落地）

| 主题 | 内容 | 回归 |
|---|---|---|
| 分页/搜索 | `list_jobs` 支持 `limit/offset/q`（标题/ID 过滤），只对返回页做逐任务装饰；`/api/jobs` 返回 `{jobs, total}` 向后兼容；前端侧栏搜索框（防抖）+ 总数提示 | `test_iteration3.py` |
| chat 增量读取 | `load_chat` 改字节游标：只解析上次消费位置之后的新增完整行，游标不越过半截行；`append_chat` 追加前补换行，杜绝崩溃半截行把后续消息粘行吞掉 | 同上 |
| 运行指标落盘 | `OpenAILLM.stats`（调用/失败/字符量/token usage，重试不重复计数）+ runner 步骤计时/批次成功度/stub 与用例计数；服务层无论成功失败落 `run-metrics.json` | 同上 |
| 只读分享 | `POST/DELETE /api/jobs/{id}/share` 生成/撤销 token；分享凭证仅授予任务详情（脱敏视图，无 owner/日志）、产物下载、输入预览三个只读 GET；写端点绝不接受；前端分享模式（隐藏全部可变入口 + 横幅）与"复制/撤销分享"菜单 | 同上 + 浏览器冒烟 |
| 安全审计 | Mimosa 深度扫描完成：`findingCount: 0`，封印 `sha256:34cb…93f3`（scanId `scan-2026-09-03T10-02-04.093Z-ef64a576dbfa`）。**结论有边界**：static_only、依赖覆盖 not_applicable，不构成整体安全保证 |
| CI 矩阵 | parallel matrix：Python 3.9 / 3.11 / 3.12，兑现 README 的 3.9+ 承诺 |

冒烟中发现并当场修复：分享视图下拉预览输入文档 401（inputs 端点加入分享白名单）、前端 `q` 变量块级作用域引用错误（搜索签名构建越界）。

## 8. 第四迭代记录（2026-09-03，中期第一项：生成质量回归评测集）

| 主题 | 内容 | 回归 |
|---|---|---|
| MockLLM 批次合成 | 新增 `__matrix_batch__` / `__cases_batch__` 哨兵键（opt-in，不影响既有测试）：从 prompt 的批次标记（矩阵 prompt 既有的"本批只覆盖这些需求"、用例 prompt 新增的"【本批场景】"）提取本批范围，按批合成结构合法的矩阵行与用例 YAML——任意规模的多批次真实形状集成测试成为可能 | `tests/test_quality_baseline.py` |
| 评测主用例 | 20 需求 → 矩阵 2 批（16+4）→ 用例 2 批（12+8）全流程；度量矩阵行/用例数、1:1、id 唯一、stub 占比、Review GAP/WEAK、校验错误、批次失败数、步骤完整性、xlsx 产出 | 同上 |
| 结构基线 | `tests/fixtures/quality-baseline.json` 固化上述指标；配置型（批次数/行数）相等、缺陷型（stub/GAP/WEAK/错误）不高于。基线漂移是显式动作：调整 CASE_BATCH_SIZE/MATRIX_REQ_BATCH/批次 prompt 时必须有意识更新并说明 | 同上 |

边界声明：评测守的是**管线机制**（分批/合并/覆盖契约/finalize/校验/导出），非 LLM 语义质量——语义评分依赖真实运行数据积累（run-metrics.json），属远期目标。测试计划 prompt 同步新增"【本批场景】"显式批次标记（对真实模型也有益：批次范围零歧义）。

## 9. 第五迭代记录（2026-09-03，飞书内网长连接接入）

| 主题 | 内容 | 回归 |
|---|---|---|
| 长连接客户端 | `qagent/server/feishu_ws.py`：出站 WebSocket 通道（官方 SDK `lark-oapi` ws 客户端，自动重连），事件转交与 HTTP 回调相同的 `handle_feishu_event`——建任务/对话修订/去重/文件过滤全链路复用 | `tests/test_feishu_ws.py`（7 例） |
| 鉴权语义 | ws 通道由 App 凭证认证、事件体不带明文 token：`handle_feishu_event` 增加 `verify_token` 参数，桥接层传 False（HTTP 回调保持 True 不变） | 同上 |
| 心跳保护 | 事件处理队列化（2 工作线程）：文本修订的分钟级 LLM 调用不阻塞 ws 收发线程 | 同上 |
| 降级与接线 | SDK 为可选依赖（`qagent[feishu]`，Docker 镜像已含）；缺失/未配凭证时记日志并跳过启动，Web 服务不受影响；`FEISHU_WS=1` 开关 + compose 透传 | 同上 |

内网判定依据：部署机 `curl -sI https://open.feishu.cn` 有响应（出站通）即可用长连接模式，无需公网域名/证书/穿透。使用指引见 `deploy/README.md`。
