# 受管理 Cargo 缓存：小范围适配

旧的 target 即使有 Cargo.lock，也无法证明没有手工文件。本适配只支持通过明确调用的构建助手新建独立输出；不接管、登记或移动既有 target。

## 使用

仅对自己信任的 Cargo 项目运行。扫描页面不会执行编译，也没有远程构建接口。开发环境示例：

```powershell
.venv/Scripts/python.exe scripts/managed_cargo.py D:/your-rust-project --cargo D:/dev/cargo/bin/cargo.exe
```

默认离线、使用已有 Cargo.lock、限制两个编译任务。输出在项目的 `.spacedeletor-builds/<唯一编号>/target`，记录保存在当前开发服务使用的 `.runtime/workspace.sqlite`。构建成功后在页面检查该项目，核验通过才可选入计划。构建产物包含二进制文件，确认前另存需要发布或保留的文件。

复用助手返回的 target 可避免每次创建新缓存：

```powershell
.venv/Scripts/python.exe scripts/managed_cargo.py D:/your-rust-project --reuse D:/your-rust-project/.spacedeletor-builds/<编号>/target --cargo D:/dev/cargo/bin/cargo.exe
```

项目输入先做检查：不支持的结构、缺失源码或缺失锁文件，在启动 Cargo、创建缓存和领取旧记录之前退出。这样的失败不会留下新缓存，也不会改写旧记录；这不代表旧记录仍有清理资格，扫描时仍核验当前输入。实际开始编译后失败或中断的输出保持不可清理。

复用会逐文件核验旧输出；有手工新增或修改时拒绝复用，不能通过重建把修改内容重新登记成缓存。源码正常变更后可复用旧输出并重新构建，成功记录更新后旧清理计划失效。失败或中断的构建请选择新的受管理输出，不强行接管。

原生桌面的账本与开发服务不同。需用 `--database` 指向桌面实际数据目录下的 `workspace.sqlite`（Windows 通常位于 `%LOCALAPPDATA%/com.yanghaoyv.frontend/`，以实际目录为准）。记录放在错误账本中不会授予当前服务清理资格。助手必须和当前应用使用同一账本，不能复制工作区内的 JSON 来授予资格。

便携包用户不需要源码仓库或系统 Python。在解压目录运行随包入口；仍需要安装 Cargo。独立入口必须明确指定账本，避免把记录写入临时工作目录：

```powershell
./desktop-runtime/python/python.exe -B ./desktop-runtime/managed_cargo_entry.py D:/your-rust-project --database "$env:LOCALAPPDATA/com.yanghaoyv.frontend/workspace.sqlite" --cargo D:/dev/cargo/bin/cargo.exe
```

先运行 SpaceDeletor，确认应用数据目录；账本路径以上述实际目录为准。助手完成后输出本次使用的 database 和 target 路径，检查的是 target 所属项目。指定 `--reuse` 可复用输出，使用规则与开发入口相同。

随包入口已用真实解压的解释器验证离线编译、写入正在运行的随包后端账本、扫描取得资格与重复构建复用；详细结果见 便携包验证报告。原生界面单独记录在 界面验收报告，以报告对应的程序及资源版本为准。

## 核验与取舍

- 当前仅支持单个 Cargo package：源码及自定义 Rust 入口位于 src，构建脚本使用根目录 build.rs。不支持 workspace、本地路径依赖或项目根目录的 examples/tests/benches 等额外 target；这些输入尚未完整适配。
- 记录 Cargo.toml、Cargo.lock、完整 src 文件清单与内容，以及存在的 build.rs。在构建前后对比输入；检查时源码缺失、增删或改写都会保留输出。执行前复核输出的目录快照与全量 SHA-256，发现改动即跳过。
- SQLite 将构建/复用与清理的目录领取互斥。领取清理与计划 MOVING 同一事务提交，最终回执与目录状态同一事务提交。清理中断记为 UNKNOWN；重复确认和丢失回执都不会自动重试。
- 内容核验单目录上限 2 GiB；一次工作区检查的输出及 src 内容核验共享 2 GiB 预算。超限保留待核验，不抽样放行；仍保留十万条目的目录快照上限。额外核验遍历不重复累计页面的发现条目数。
- 复用前核验、构建后登记、扫描与执行前核验均增加读盘成本。小型增量编译中，核验可能比编译本身更慢。大缓存、机械磁盘和大量小文件尚未完成性能验证。
- 助手输出 prepare_ms（输入检查、工具探测及缓存领取）、build_ms（Cargo 编译调用）、seal_ms（成功后的完整登记）。输入核验只是前移，未去掉构建后核验；新增阶段计时不代表总耗时变快，历史报告中的阶段耗时也不能直接作同比。

该记录证明受管理构建成功后的输出在核验时没有变化，不证明未来编译能生成逐字节相同结果或依赖永远可下载。build.rs 及依赖的构建脚本按显式调用者信任运行；读取的项目外文件、环境和外部服务未被完整捕获。它不是构建沙箱。程序层面的互斥仅约束使用同一助手/服务的操作，对其他进程并发替换文件没有原子保证。

Cargo 缓存可以包含最终产物；自定义 target-dir 与 build-dir 可能分离，因此助手同时指定两者，防止记录遗漏到另一目录的中间产物。参见 [Cargo 构建缓存](https://doc.rust-lang.org/cargo/reference/build-cache.html) 与 [cargo build 参数](https://doc.rust-lang.org/cargo/commands/cargo-build.html)。

## 实测

复现：`scripts/evaluate_managed_builds.py --cargo <已安装的 Cargo>`。脚本用临时的真实离线 Cargo 项目，由 build.rs 生成 64 MiB 数据，完成实际编译，交替测量四轮扫描；对编译后的二进制做等长改写并恢复 mtime，验证清理拒绝。临时夹具自动移除，不清理用户项目。

详细数字见 原始报告。这是受控构建样本，不能解释成整个项目已经释放了约 70 MiB；系统回收站动作没有执行。原有约 9.8 GB 无记录的目录仍未接管。
