# Listener

音频／视频复读和英语精听工具。此目录是当前维护基线，不再使用 `AI-Local` 或视频测试版名称。

- 本地项目：`C:\VSProjects\English\Listener\20261207\Listener_Prod`
- GitHub：<https://github.com/codeffood/Listener>，`main` 与 `R720` 同步维护。
- 109：<http://192.168.100.109:19080>，容器 `listener`，本次发布镜像 `listener:20261207-4`。
- 44：<http://192.168.100.44:19080>，容器 `listener-r720`，本次发布镜像 `listener:20261207-2`。
- 两台应用代码一致，配置/数据独立；未引入 SaT 或普通分句第4版候选算法。

## 功能

- 本地上传和 WebDAV/NAS 浏览；音频、视频独立入库，不自动用视频替代 MP3。
- 文件夹树、拖拽分类、搜索、分页、排序与滚动记忆；文件夹全选跨分页，遵循筛选、不包含子文件夹。
- 「全部文件」计数包含已分组和未分组，列表只显示未分组文件；归档恢复保留分句。
- faster-whisper CPU识别、可配置本机并发、远端执行、任务报表批量操作；可选择同名SRT。
- 执行位置统一在设置页保存，默认本机。单文件、重新分句、文件夹批量及重试不再询问执行位置；服务器读取已保存配置。
- 普通播放默认 1.0 倍速，可设 0.5–2.0 倍速，独立记忆文件播放进度；逐句复制。
- 音频和视频单句复读；精听使用纯音频，支持盲听／挖空／全文播放计划。
- 挖空支持全部挖空、提示与校验；横向排版，Space／Tab／Enter 跳空，可边听边填。
- 分句文本手工编辑、恢复原文；复制、导出和挖空共用修正文本，不改变播放时间。
- 可选 DeepSeek 全文语义分句：预览、按原段号对照、疑点定位、手工合并、试听、撤销、应用和恢复。

## 本地运行

Python 安装程序依赖后，安装英文句法模型：

```powershell
Set-Location -LiteralPath 'C:\VSProjects\English\Listener\20261207\Listener_Prod'
python -m pip install -r requirements.txt
python -m spacy download en_core_web_sm
& 'C:\VSProjects\English\Listener\20261207\Listener_Prod\start-local.ps1'
```

打开 <http://127.0.0.1:19082>。Python 运行使用当前目录下的 `data/`，与服务器数据独立。
推荐安装 FFmpeg 并支持 Rubber Band 保音高变速；未配置时开发环境可使用 PyAV 的 atempo 回退。
依赖版本以现有已验证环境为准，不能把本地测试结果视为所有新装环境均已验收。

Docker 本机开发配置：

```powershell
Set-Location -LiteralPath 'C:\VSProjects\English\Listener\20261207\Listener_Prod'
docker compose up -d --build
```

仍访问本机19082；容器 `listener-local`，数据和模型默认位于项目外 `../listener-local-data/`、
`../listener-local-models/`，可用 `LISTENER_DATA_DIR`、`LISTENER_MODEL_CACHE_DIR` 指定。
若需要已有 Python 版数据，应先确认备份和挂载路径，不要把空目录当成原数据。
Docker 首次完整构建需要下载依赖/Whisper模型，更新109时应使用已验证运行镜像和代码更新工具。

## 使用注意

### 普通分句

当前仍为 **第3版普通分句算法**：Whisper 词级结果加 spaCy、自写句法／时长后处理。
时长设置单位为**秒**，是软目标，并非严格上限。普通分句仍可能出现过长片段或不合理碎片；
本次整理不声称这些问题已解决，也不混入未部署的 SaT 或第4版。

修改模型、时长、VAD或分句策略后，旧缓存不会自动更新。
**重新分句会运行识别并清除既有手工修正/AI结果**，少量错词建议先用「编辑」。
播放边界使用现有词时间、静音校准和受相邻句限制的补偿；它不是强制对齐，也不保证所有音频零误差。

### 精听、复读和视频

精听默认按盲听0.8倍重复3次、挖空1.0倍、全文1.0倍执行，可在播放计划调整。
挖空结束等待继续，不自动丢弃填写；最后一空 Enter 检查答案，Space 不提交。
单句使用服务端裁切片段自然结束，变速仅处理一次；首次生成视频或NAS片段可能需要等待。

推荐 H.264/AAC MP4。MKV/AVI/MOV 能解码并分句，不代表浏览器能整段播放；没有整文件自动转码。
BBC 独立 MP3 和官方视频可能时间轴不同，不能互用分句或将 `.video.srt` 改名给 MP3。

### 手工修正与 AI

普通列表「编辑」只改文字，不改时间。不正确的文字会影响挖空答案，应先修正。
AI为**手动可选功能**，新转录完成后不会自动调用。设置页单独保存Key、模型、思考模式、预算和超时。
默认新配置 `deepseek-flash`、开启思考／low／32768 token／300秒，已有值不自动覆盖。
输出预算包含思考，上限不等于固定费用；失败或超时仍可能计费，不自动重试。

在 AI 窗口查看原段号到方案段号的对照，可合并相邻方案段、试听和撤销；这些不会再调用AI。
**「待应用」只是预览；点击「应用 AI 分句」并确认才保存。** 成功后显示「已保存」，播放、复读和挖空使用新段。
已手工修正段锁定；无词级时间的字幕不能凭字符比例猜内部切点。AI也可能判断错，保存前需核对。
恢复仅限AI应用后没有再次编辑/重分句的情况，拒绝覆盖其他页面的新结果。

## 数据、安全和部署

- `data/`、`.env`、凭据、媒体及模型禁止提交Git或上传发布包，Git与Docker忽略规则已配置。
- Key独立明文保存于 `data/ai-secrets.json`，不回显、不写日志/普通设置；不等于加密存储。
- 站点目前**无登录认证**。109为HTTP，Key传输不加密；仅用于可信内网，不要公开暴露。
- NAS「加入库」只保存路径和元数据；分句/复读会缓存完整原媒体，普通整段播放仍走NAS转发。
- NAS媒体缓存可重建，但没有自动容量淘汰；分句JSON包含手工修改，不能与媒体缓存一起删除。
- 同stem的旧缓存存在歧义时拒绝修改，不擅自将不同NAS、MP3或视频缓存混用。

109目录、发布验证、回退和清理规则见 [deployment/OPERATIONS.md](deployment/OPERATIONS.md)。
远端协议、NAS直读、断线恢复、批量操作与限制见 [REMOTE.md](REMOTE.md)。
已知限制在上述各节说明，旧实验日志和复制基线不再作为当前文档保留。

## 回归测试

```powershell
Set-Location -LiteralPath 'C:\VSProjects\English\Listener\20261207\Listener_Prod'
python -m unittest discover -s tests -p 'test_*.py' -v
node --test tests/player.test.cjs
python tests/browser_ai.py
```

现有179项后端、80项前端逻辑测试；另有9套Chrome回归，覆盖文件库、NAS、队列、普通播放、
精听、视频、文字修正及AI预览应用。浏览器测试需开发环境已安装 Playwright 和 Chrome，
使用隔离临时数据，不调用付费API。测试通过不等于所有英语句界正确或API模型质量已验收。
`tests/live_long_segmentation.py` 是可选真实音频集成测试，只针对指定片段，不在常规测试自动执行。