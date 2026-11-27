# 单文件启动与构建说明

从 GitHub Releases 下载 **`SpaceDeletor.exe`** 后直接双击运行，无需安装 Python、Node.js 或手动解压运行库。

## 运行机制

1. **首次启动准备与缓存复用：** 首次运行时启动器会将内嵌的受校验运行载荷释放至 `%LOCALAPPDATA%/SpaceDeletor/runtime` 并校验逐文件 SHA-256，后续启动直接秒级复用；若检测到缓存文件被改动或损坏，会自动隔离旧目录并重新准备干净副本。
2. **生命周期托管**。桌面宿主随机协商本机 `127.0.0.1` 回环端口拉起后端并注入会话令牌。启动时可直接获取系统磁盘卷列表，关闭主窗口时自动停止所属后台进程。
3. **可选环境变量配置：** 本地分析与回收不依赖任何 API Key。如需启用可选的 DeepSeek 内容解释，可在 EXE 同目录放置 `SpaceDeletor.env` 或在 `%LOCALAPPDATA%/SpaceDeletor/settings.env` 中配置 `DEEPSEEK_API_KEY` 与 `SPACEDELETOR_ENABLE_CLOUD=1`（凭证仅在运行时传给本地子进程，绝不打包进可执行文件）。

## 从源码构建单文件 EXE

```powershell
# 1. 构建前端、Tauri Release 宿主与隔离 Python 运行包 ZIP
.venv/Scripts/python.exe -B scripts/build_desktop.py --portable

# 2. 校验载荷清单并编译生成单文件 SpaceDeletor.exe
.venv/Scripts/python.exe -B scripts/build_single_exe.py --output releases/SpaceDeletor-0.2.0-windows-x64.exe

# 3. 执行无窗口启动器完整性、防篡改、并发准备与长路径自检
.venv/Scripts/python.exe -B scripts/verify_single_exe.py --output .runtime/verify_exe_report.json
```
