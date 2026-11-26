# 源码验证与持续集成

2026-10-23。标准验证入口为 `scripts/verify_project.py`。开发依赖使用 `requirements-dev.lock.txt`，引用原运行锁并补齐 pytest 的已安装依赖闭包；不把本机可选 ML、MCP 或历史训练环境整体冻结进主产品。

2026-10-24 当前源码副本 `84ad46b` 已复核：后端 424 通过、3 跳过，前端 68 通过，依赖检查和生产构建通过，215 项输入摘要前后保持。Python 依赖复制自此前同锁独立安装环境，前端按锁离线重新安装，Git 无法发现原仓库；不是新机器或全新 Python 安装。固定结果

摘要范围已补入 mjs/cjs/ts、样式/HTML、前端构建配置、根启动命令，以及显式的 Tauri Rust/Cargo/能力配置和图标输入；继续排除 `.env`、依赖、生成目录与运行账本。人工改字节探针十类全部检出，六类排除控制保持。摘要覆盖输入不等于相应代码已执行：此入口仍不编译 Rust、不做原生窗口交互。范围反例 · 复测

在完整 Python 3.12、Node.js 24 的 Windows 环境中，先安装依赖：

```powershell
python -m pip install -r requirements-dev.lock.txt
npm.cmd ci --no-audit --no-fund --prefix frontend
python -B scripts/verify_project.py
```

验证依次运行 pip check、生产构建、完整后端回归和前端逻辑测试。先构建是因为后台回归包含真正启动应用/演示服务的集成用例，需要静态页面资源；构建失败会明确跳过依赖它的后端，仍保留其他结果。输出放在新建的 `.runtime/verification/随机ID`；自定义路径用 `--output`，已有目录拒绝覆盖。每一步失败均记录，保留本地日志、脱敏 JUnit 和 summary.json。已列入汇总的源码摘要在前后核对，构建输出不计入源码。默认关闭真实回收测试和云端开关，并禁用 pytest 自动加载本机插件；测试中的 HTTP 模型替身不等同于真实供应商验收。

默认开发依赖不包含 LightGBM；相关可选实验测试可跳过，跳过数必须按本次报告记账。既有本机环境的回归计数不能当作新依赖闭包的结果。标准验证也不等于 MCP SDK、真实模型、系统回收站、原生窗口或干净 Windows 机器验收。

[Windows 工作流](../.github/workflows/verify.yml)在未来推送/PR 时使用同一入口，只给 contents:read，不保存 checkout 凭证，只上传汇总和 JUnit，不上传 `.env`、账本、夹具或原日志。所有 Action 固定到从官方发布页核对的提交：

- [checkout v7.0.1](https://github.com/actions/checkout/commit/3d3c42e5aac5ba805825da76410c181273ba90b1)
- [setup-python v7.1.0](https://github.com/actions/setup-python/commit/6d4fd22b20465ccc0f7354476588e8df7c9ca0e0)
- [setup-node v7.1.0](https://github.com/actions/setup-node/commit/949feb2413d6458794dcd2491c4babbbce0c15c1)
- [upload-artifact v7.0.2](https://github.com/actions/upload-artifact/commit/cf430e030ddbb5b0abf93d22962f4752f3646cd9)

仓库尚未配置远程，不显示绿色 CI 徽章、不宣称 GitHub 托管运行成功。以下保留 2026-10-23 的首次源码隔离历史：从 Git `920b8f0` 导出不带密钥、账本、依赖或 dist 的源码，在纯 Python 3.12.10 解释器确认初始第三方包为零后，从官方 PyPI 安装锁定闭包。首轮后端 372 通过、2 失败、3 跳过：验证顺序没有先构建静态页面；前端 48 通过，随后构建通过。原失败保留。

修正提交 `ca241b2` 重新导出另一份无 dist 的源码，沿用第一次独立安装且锁文件未变的 Python 依赖，重新 npm ci，再运行同一验证入口：后端 **374 通过、3 跳过**、前端 **48 通过**、pip check 与构建均通过。三个跳过分别属于两项可选 LightGBM 实验与默认关闭的真实回收测试；不是把原 376/1 结果覆写成新计数。Python、Node 和操作系统仍来自同一台机器，不能当成完整新机器或标准 Python venv 安装验收。独立复测 · 交付审计。
