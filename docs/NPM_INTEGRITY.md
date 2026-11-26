# npm 历史依赖的只读内容证据

更新：2026-10-27。独立 CLI 继续保留；[顶层包只读分析](PACKAGE_ANALYSIS.md)已将比对器接入应用 API、界面和便携包。尚未接入 MCP 包工具或清理资格规则。`MATCHED_CACHE_ARCHIVE` 只表示选定包的本次内容观察与本地归档一致，`cleanup_authorization` 始终为 false。

实际需求来自 已有工作区快照：可计划 3,805,966 字节，而已观察候选体积至少 1,189,407,571 字节。仍有 9,150 处目录未发现、8 个候选未完整检查；这不是全工作区覆盖率。依赖目录缺少可靠内容证据，是当前产品的实际短板。

## 证据链

1. 接受项目内一个顶层 `node_modules/name` 或 `node_modules/@scope/name`；只支持 package-lock v2/v3 中的 HTTPS 注册表包和单个 SHA512。链接、本地依赖、别名身份不一致、shrinkwrap 等情况拒绝。
2. 通过 Node 自带 npm 的公开 `cacache.get.stream.byDigest` API 读取既有归档；不扫描私有缓存布局、不下载、不安装、不运行包脚本。Python 再次核对归档 SHA512。
3. 在内存中读取归档并逐文件计算 SHA256，比较实际安装目录的文件集合、内容及额外目录；检查期间复核元数据和根清单。归档不解压到磁盘，链接、穿越、ADS、大小写冲突等拒绝。
4. 返回 MATCHED、DIFFERS 或 BLOCKED 及计数、摘要；没有模型请求或清理操作。原型不把内容一致直接升级为可执行计划。

锁文件的 `integrity` 针对被解包的归档，不证明当前安装目录未被修改；见 [npm 锁文件定义](https://docs.npmjs.com/cli/v11/configuring-npm/package-lock-json/)。缓存读取接口见 [cacache 文档](https://github.com/npm/cacache)。npm 明确不保证已缓存数据未来仍可用，因此缓存不能单独承担长期恢复承诺，见 [缓存设计](https://docs.npmjs.com/cli/v11/commands/npm-cache/)。这些文档在 2026-10-20 核对。

## 怎么使用

需要完整源码仓库、已安装的 Python 运行依赖，以及同一 Node 安装目录中自带的 npm/cacache；当前验证环境为 Node v24.21.0、cacache 20.0.4。不支持所有 Node 分发的安装布局。先获取已配置缓存位置，再指定已有包：

```powershell
$npmContentCache = Join-Path ((npm.cmd config get cache).Trim()) '_cacache'
.venv/Scripts/python.exe -B scripts/audit_npm_packages.py --project frontend --package node_modules/esbuild --cache $npmContentCache --output reports/npm-audit-new.json
```

输出文件名必须新建。一次最多选择五个不同包，`--package` 可重复。CLI 的 READ_ONLY_AUDIT_COMPLETED 只表示观察结束；必须分别看 MATCHED、DIFFERS 和 BLOCKED，不能把完成状态读成所有包通过。

资源边界：每包压缩数据 32 MiB、展开数据 64 MiB、归档条目 10,000、安装内容读取 64 MiB；初始快照、内容遍历和最终快照共用 20,000 检查/枚举额度。配置每文件 8 MiB，读取操作本身有界，不能先无限读取再检查。缓存读取子进程超时 20 秒；其余限制是字节/条目，不是整轮墙钟时间承诺。最大五包逐个处理，没有证明峰值内存或批量吞吐收益。

## 实测和反例

- 首批三个真实包：esbuild 0.25.12 的 7 个文件、135,343 字节一致；vue、@vue/shared 被合并错误码阻断，原始结果保留。
- 有限诊断及三个新增包：vue、@vue/shared、vite、@rollup/rollup-win32-x64-msvc 明确为 CACHE_MISS；@esbuild/win32-x64 的 3 个文件、10,617,862 字节一致。前后共八次选定包检查，其中两个包重复用于诊断；不是八个独立样本，更不能推断所有依赖的可核验比例。
- 真实包副本反例：原样副本匹配；等长修改 JS 并恢复 mtime 后，元数据快照保持相同，内容比对发现一处改动；增加人工文件后发现一处额外文件并保留。原安装目录和清单的前后内容哈希相同。修改仅在自建临时副本中，缓存归档读取三次，没有执行包代码。
- 完整回归286 通过、1 跳过。之后只强化测试对“stat 后文件增长”的模拟，21 项定向检查再次通过，产品源码未再修改。人工测试还覆盖坏归档、压缩展开上限、链接、路径边界与核验中清单变化。

本机元数据反例不能外推为所有操作系统都无法发现这类修改；ctime 等字段的含义不同。逐文件哈希和前后快照也不是文件系统事务，不能消除其他进程在最后一次检查后写入的竞态。当前只证明观察时的归档一致性，不证明发布者身份、运行安全、用户没有保存意图、整个 node_modules 可删除，或未来重装必定成功。

实现：[Python 比对器](../artifact_tools/npm_integrity.py)、[缓存读取器](../scripts/read_npm_cache.mjs)、[副本验证](../scripts/validate_npm_integrity.py)。