# SpaceDeletor

面向 Windows 的本地存储空间透视、工程派生目录瘦身与安全回收桌面工具。

直接从 **GitHub Releases** 下载单文件版 **`SpaceDeletor.exe`** 双击即可运行（内置独立运行时，首次启动自动准备并缓存，关闭窗口自动停止本地后台服务）；也可解压便携包 `SpaceDeletor-0.2.0-windows-x64.zip` 或从源码运行。详见 [单文件启动说明](docs/SINGLE_EXE.md) 与 [使用指南](docs/USER_GUIDE.md)。

---

## 核心特性

| 模块 | 核心设计与安全边界 | 相关文档 |
| --- | --- | --- |
| **高速元数据扫描与物理分配量** | 零内容读取流式枚举 + 内存连续节点拓扑批量落库；属性位门控采集 Windows `GetCompressedFileSizeW` 实际磁盘分配字节，识别稀疏文件与云占位差异 | [通用空间架构](docs/GENERAL_SPACE_MANAGEMENT.md) · [按需扫描](docs/ADAPTIVE_SCAN.md) |
| **工程收敛与内部派生瘦身** | 语义边界（R2）将嵌套工程收敛展示，自动挂载项目内顶层 `target` / `dist` / `build` / `.venv` / `node_modules`，支持「仅选派生项」保留源码一键瘦身，以及常见全局开发与模型缓存识别 | [通用空间架构](docs/GENERAL_SPACE_MANAGEMENT.md) · [受管构建](docs/MANAGED_BUILDS.md) |
| **本地内容预览与大归档切片** | 按分级字节预算提取文本首尾样本、项目清单与二进制签名；对超大 `.zip` 仅定位末尾 EOCD/ZIP64 并按中央目录字节数与条目数双预算读取清单，零正文解压 | [证据读取上限](docs/EVIDENCE_READ_LIMITS.md) · [摘要复用](docs/CONTEXT_HASH_REUSE.md) |
| **防篡改绑定与回收站回执** | 预览与执行前流式 SHA-256 内容绑定（支持目录内符号链接/Junction 不穿透词法绑定）、30 分钟一次性批准令牌；调用 Windows `IFileOperation` 移入系统回收站，拿到具体回执后实时扣减本地快照，遇 `UNKNOWN` 严禁自动重试 | [计划内容绑定](docs/PLAN_CONTENT_BINDING.md) · [桌面运行时](docs/DESKTOP_RUNTIME.md) |
| **可选云端解释与 MCP 工具** | 本地扫描、预览和清理完全离线可用；开启授权并配置 `DEEPSEEK_API_KEY` 后可按需解释样本（无执行权限）；提供可选只读/草稿 MCP 适配器 | [助手合同](docs/DEEPSEEK_ASSISTANT.md) · [事实声明](docs/GROUNDED_CLAIMS.md) · [Agent 工具](docs/AGENT_TOOLS.md) |
| **本机回环安全与崩溃恢复** | 外层 `TrustedHostMiddleware`（仅限 `127.0.0.1` / `localhost`）+ Origin 与会话令牌门禁；SQLite WAL 短事务与持久化 `requestId` 对账恢复 | [本地 HTTP 准入](docs/LOCAL_HTTP_AUTHORITY.md) · [核验会话](docs/REVIEW_SESSIONS.md) |

```mermaid
flowchart LR
  UI["Vue 3 / Tauri 桌面端"] --> API["本地回环 HTTP 网关"]
  MCP["可选 MCP 适配器"] --> API
  API --> S["Space / Workspace 服务"]
  LLM["可选 DeepSeek Flash"] <--> A["受限只读解释器"]
  A --> S
  S --> DB[("SQLite 快照与回执")]
  S --> SCAN["元数据枚举与物理分配采集"]
  S --> BIND["SHA-256 内容绑定复核"]
  BIND --> TRASH["Windows IFileOperation 回收站"]
```

## 安全清理原则

- **绝不静默永久删除：** 执行层强制校验回收站 undo 标志，如目标卷未启用回收站或超出配额，系统直接拒绝而不会降级为永久删除；移入回收站后可在回执页一键打开系统回收站查看、还原或手动清空以释放物理空间。
- **驱动器根与保留路径硬拦截：** 盘符根目录、系统根级目录（如 `C:\Windows`、`D:\$Recycle.Bin`）、程序自身运行时目录及用户标记“持续保留”的路径（含祖先目录）均禁止进入回收计划。
- **隐私与云端默认关闭：** 云端内容理解默认关闭，未显式开启授权时不发送任何网络请求；敏感配置文件（`.env`、私钥、凭证等）自动跳过正文抽样。

## 从源码运行与验证

环境要求：Windows 10/11、Python 3.12、Node.js 24（如需重编原生壳还需 Rust / Cargo 与 Windows .NET Framework 4.x 编译器）。可选模型配置见 [.env.example](.env.example)。

```powershell
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-dev.lock.txt
npm.cmd ci --no-audit --no-fund --prefix frontend

# 运行完整前后端构建与测试验证
.venv/Scripts/python.exe -B scripts/verify_project.py

# 启动本地服务界面
.venv/Scripts/python.exe -B run_app.py
```

更多说明见 [文档总索引](docs/README.md) 与 [验证说明](docs/VERIFICATION.md)。
