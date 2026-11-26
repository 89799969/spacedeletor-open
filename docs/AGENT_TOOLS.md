# 给 Agent 使用的领域工具

2026-10-27 源码增加已返回候选页的会话内复用，最多 8 页、512 KiB 序列化有效载荷；超大页不缓存，不截断。核验、深入和草稿仍读取后端。新页仍下载完整快照，缓存不代表文件当前未变。局部实测与代价。此改动已进入新桌面运行包，独立 MCP 0.3.3 ZIP 沿用此前版本，不能把源码优化视为旧 ZIP 的能力。

2026-10-23：0.3.3 增加候选的 `detail_limit` 投影，区分单文件证据过大与本轮证据字节额度不足。单文件上限不能靠重复深入绕过，保留人工核验；输入参数、八工具数量和审批/执行边界不变。字节限制由新后端实现，会话的 `bounded_evidence_reads=true` 表示已具备该合同；连接较旧后端时不能据适配器版本假定已有字节上限。完整预算见 [普通证据读取限制](EVIDENCE_READ_LIMITS.md)。

2026-10-23：0.3.2 的定向深入结果直接返回包含目标的候选页，提供 `offset`、`total_candidates`、`next_offset`，每页仍最多 50 项。对已知本地任务的状态读取最多补做 19 次只读查询、每次间隔 50 ms，约一秒内尽量取得完成结果；这不是硬端到端时限，单次网络请求仍有原超时。不重复提交，不扩大扫描或工具预算。主应用助手还支持两个同快照独立核验的受限批次，顺序执行、各自计入预算；MCP 宿主的模型编排仍由宿主管理。2026-10-22 更新：0.3.1 保持八工具，创建草稿前要求后端提供 [计划内容绑定](PLAN_CONTENT_BINDING.md)，缺少能力时拒绝提交。0.3.0 的发现、续扫、深入独立动作及两个必需 ID 不变；0.2.0 的可选参数组合真实失败继续保留。可选 stdio MCP 适配器复用现有 HTTP 后端，不启动第二个数据库所有者，不改主产品依赖。协议由 [官方 Python SDK](https://github.com/modelcontextprotocol/python-sdk)处理，当前锁定 2.3.0。

## 能做什么

| 工具 | 行为与边界 |
| --- | --- |
| `scan_workspace()` | 小工作区的同步兼容入口；返回一轮快照与覆盖状态，每页最多 50 项 |
| `start_scan()` | 异步开始新一轮发现，不接收范围参数 |
| `continue_scan(scan_id)` | 从本会话已拥有的扫描继续发现；scan_id 必需 |
| `refine_candidate(source_scan_id, candidate_id)` | 只深入检查一个候选；源扫描与候选两个 ID 均必需 |
| `get_scan_status(job_id)` | 查询本会话任务；完成时返回最多 50 个候选及覆盖状态，不重复提交扫描 |
| `list_candidates(scan_id, offset, limit)` | 读取本适配会话创建的扫描；仅保留最近 8 个扫描 ID 的访问范围 |
| `inspect_candidate(scan_id, candidate_id)` | 重新核验证据，使用现有本地只读检查；保存核验记录，不嵌套调用模型 |
| `draft_cleanup_plan(scan_id, candidate_ids)` | 只为程序认定有资格的候选保存 DRAFT，每次最多 500 项 |

没有任意路径、HTTP、Shell、审批、执行或还原工具。模型不能通过参数改变工作区。草稿返回计划 ID，用户在**连接同一后端**的 SpaceDeletor 页面中查看最近计划，再核对目标并确认。API 原有执行前复核与回执规则仍有效。

启动参数固定工作区和严格的 `http://127.0.0.1:端口/api/v1/workspace` 地址，拒绝远端、凭证、查询和片段；不读取代理变量、不跟随重定向。会话凭证只在适配进程内使用，不返回给模型。HTTP 失败不自动重试写操作；响应丢失可能留下草稿，应先查看最近计划，不把草稿写入宣称为 exactly-once。

边界是此适配器暴露的八个工具。宿主如果另有 Shell、文件权限或原始 HTTP 工具，仍可能绕过适配器；本组件不是宿主级沙箱。工具结果中的文件名等数据仍应视为不可信，提示文字不能保证宿主免受提示注入。现有后端是受信任的本地进程；适配器不验证其代码身份。扫描沿用每轮十万检查与十万枚举预算，完整 HTTP 快照仍会被本地读取；50 项分页限制的是返回给宿主的候选数，不代表后端内存上限。

## 按需扫描与恢复

优先调用 `start_scan()`，保存返回的 `job_id`，再调用 `get_scan_status(job_id)` 查询。COMPLETED 表示本轮任务完成；检查 `result.coverage` 判断范围是否完整。用 `list_candidates` 读取后续页。`size_exact=false` 的候选仅有体积下界，不能直接核验或加入草稿。

若 `can_continue_discovery=true`，调用 `continue_scan(scan_id=当前快照ID)` 扩大范围；若只关心某个部分候选，调用 `refine_candidate(source_scan_id=当前快照ID, candidate_id=候选ID)`。深入后获取**新的**扫描 ID，旧快照不变。单个超宽目录可能无法续扫，需缩小启动工作区；其他边界见 [按需扫描](ADAPTIVE_SCAN.md)。

从 0.2.0 升级时，原来的 `start_scan(source_scan_id=..., candidate_id=...)` 必须迁移到 `refine_candidate`，只传源 ID 的续扫改为 `continue_scan`。旧参数会明确拒绝，不会静默换范围；这是工具接口的兼容性变化。

适配器在 POST 前登记任务 ID。网络超时或服务端错误导致提交结果未确认时，返回 `SUBMISSION_UNCONFIRMED` 与该 ID，只能先查询，不自动重发。此时 GET 404 可能发生在原 POST 尚未提交之前，不能当作“原任务一定不存在”。任务完成但结果暂时下载失败时保留 RESULT_PENDING，继续读取，不让任务 ID 被提前回收。

新异步指令要求后端会话接口明确声明 `adaptive_scan=true`，否则在 POST 前拒绝。不能仅看版本号或 `scan_jobs=true`：旧版请求模型会静默忽略新增的深入范围参数，见 历史参数模型反例。需要更新并重启后端；同步兼容入口仍保留。

每个适配进程最多保留 8 个任务 ID；只有终态且结果已交付的任务可以被淘汰，8 个任务都活动或未确认时拒绝再启动。扫描 ID 仍只保留最近 8 个。后台任务与快照持久化在后端，但适配器的会话所有权表仅在内存，**适配器重启后不能自动接管旧任务**。当前没有 MCP 取消指令，不能声称具备完整任务管理或无限续扫；后端原有取消能力不受影响。

## 本地接入

用完整 Python 3.11 或更新版本创建独立环境。主产品的便携解释器可能不包含 `venv`，不要假定它能创建环境：

```powershell
python -m venv .venv-agent
.venv-agent/Scripts/python.exe -m pip install -r requirements-agent.lock.txt
```

锁文件记录本机 Windows / Python 3.11 验证用的 33 项依赖；其他 Python/平台应根据 `requirements-agent.txt` 重新解析并核验。它们不进入桌面运行包。当前可选源码包为 `releases/SpaceDeletor-agent-tools-0.3.1.zip`，需要单独安装 Python 和这些依赖，不是包含解释器的独立便携应用。0.1.0 四工具、0.2.0 六工具、0.3.0 八工具的包及报告保留历史范围。

先使用已有后端。本机实际使用先运行根目录 `run_app.py`，默认地址为 `http://127.0.0.1:1420/api/v1/workspace`；已运行则复用。工具与网页连接同一后端和账本，草稿进入最近计划，用户再核对和确认。不要为了 MCP 再启动一个指向正在使用的账本的后端。原生应用的动态端口需另外提供，当前没有自动发现或一键接入。

启动适配器的命令示例（由 MCP 宿主启动并持有标准输入）：

```powershell
.venv-agent/Scripts/python.exe agent_entry.py --backend-url http://127.0.0.1:1420/api/v1/workspace --workspace D:/projects/my-project
```

Codex 的 STDIO 配置使用 `command` 和 `args`，见 [官方配置说明](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)和 [示例 TOML](../examples/codex-mcp.example.toml)。更换其中的解释器、入口及项目路径后再使用。本轮没有修改用户全局配置，也没有在 Codex 宿主里验收；实际验证用的是官方 SDK 客户端。MCP 宿主自己的模型与产品内的 DeepSeek 配置分别管理，适配器不替换 Codex 的模型。

工具处理本身不需要 DeepSeek Key，也不会新增模型费用；宿主调用模型的费用由宿主计费，不能记成整体费用为零。产品内 DeepSeek Flash 已在一个人工场景完成两次真实请求，见 真实链路；它与 MCP 宿主是否能自主选对工具是两项不同的验证。

## 验证与已踩的坑

0.3.1 的 独立解压验收新增内容绑定草稿检查，共 25 项真实 SDK/stdio/HTTP 检查。协议工具数量与范围动作不变；本次没有重新调用模型，先前的 DeepSeek 范围任务属于 0.3.0 对应源码，不能假装是新包的模型实测。

0.3.0 的 解压后协议验收检查八工具、深入工具两个必需参数、缺字段拒绝与真实异步深入等 24 项，2,513 个人工文件哈希保持。这部分没有模型请求。

模型部分另做了两次人工任务：先提供真实扫描的一页三个候选，两个缓存均未检查完整，任务指定第二个 `.ruff_cache`。0.2.0 的首次请求选对候选却漏源 ID，失败保留。拆分后，DeepSeek Flash 在 三次请求内调用专用深入、查询任务，并正确报告目标完整、整个范围仍为 PARTIAL。本轮含失败共四次请求、10,957 Token，没有自动重试；4,913 个人工文件保持，没有生成清理计划。保存的参数与返回值另做 12 项独立核对，不依赖原报告的通过标志。详见。

这是一个预先提供初始页的范围选择功能试验，不是自主发现所有目录、通用准确率、用户收益或相对 Codex 的优势实验。前后工具名、数量、描述及参数结构同时变化，不能据此单独归因于 schema。复查需要主产品与 MCP 两套已安装环境，显式运行 `.venv/Scripts/python.exe scripts/run_agent_scope_pilot.py --cloud --max-cloud-calls 4 --output reports/新的报告名.json`；最多四次请求，不覆盖历史。真实业务任务仍需另行验证。

0.2.0 的 真实 SDK/stdio/HTTP 验收在解压后的适配源码上运行：57 候选分页、部分状态、异步定向深入后获得完整缓存证据、原快照不变，以及外部任务/作用域/未知参数拒绝等 22 项检查。2,513 个人工文件哈希保持；模型请求与系统回收均为 0。响应丢失、暂时 404、结果下载失败与任务容量边界由 [适配器测试](../tests/test_agent_bridge.py)另行模拟验证。真实 stdio / HTTP 验收使用 SDK 2.3.0 与两个真实子进程，协商协议 `2026-07-28`；56 个候选分页、实际证据、越权拒绝、未审批草稿与退出共 14 项检查通过，112 个人工文件哈希不变。没有模型请求或系统回收操作。源码包解压后的验证见 交付报告。

复查命令为 `.venv-agent/Scripts/python.exe scripts/verify_agent_tools.py --output reports/新的报告名.json`。报告文件名必须新建，保留历史结果。普通后端回归还覆盖 [适配器反例](../tests/test_agent_bridge.py)。

首次协议试验中，函数只标注 `dict`，SDK 未产生 `structured_content`，读取它时失败；改为显式结构化输出和 `dict[str, Any]` 后通过。SDK 参数模型默认忽略未知属性，适配器在工具调用前显式拒绝多余参数，避免忽略工作区覆盖请求。这使用 2.3.0 的公开 middleware 接口，该接口仍标为 provisional；升级 SDK 必须重跑协议反例。

安装曾因镜像的 pywin32 下载超时及官方直连 TLS EOF 失败。最终在可选环境复制已有依赖闭包并关闭系统包继承，`pip check` 通过；没有改动主产品环境。该过程验证本机集成，不证明在干净机器安装成功。