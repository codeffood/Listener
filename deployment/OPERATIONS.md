# Listener 运维与同步

## 当前部署

|用途|109路径/名称|
|---|---|
|程序|`/data/dev/Listener`|
|持久数据|`/data/app-data/listener` → `/app/data`|
|Whisper模型缓存|`/data/app-cache/listener/huggingface` → `/root/.cache/huggingface`|
|Compose|`/data/dev/Listener/docker-compose.yml`|
|镜像选择|`/data/dev/Listener/.env` 的 `LISTENER_IMAGE`|
|运行镜像|`listener:20261207-2`|
|上一回退镜像|`listener:20261207-1`|
|容器/Compose项目|`listener`|
|访问|`http://192.168.100.109:19080`|

本地维护目录 `C:\VSProjects\English\Listener\20261207`。
GitHub `main`/`R720`保持代码一致，`mobile`历史分支不修改。44不是本次同步目标。
本次只整理运行基线：程序功能与当前镜像一致，不重建镜像、不重启应用，不引入SaT/第4版。

## 同步的准确含义

`api/`、`core/`、`frontend/`、`main.py`、测试等应用代码以当前运行镜像为基线。
文档、开发启动名称和部署维护工具可以更新，不假称镜像中的旧README已随之变化。
服务器根Compose采用 `deployment/docker-compose.server.yml`；本地根Compose用于本机开发，
这项环境差异是有意保留。服务器`.env`和生产`data/`不与GitHub同步。

## 更新部署

部署前需用户确认。镜像名称仅使用 `listener:YYYYMMDD-N`，不使用功能名称作为镜像/容器名称。
程序更新工具 `deployment/update-server.py`只用于109，有明确路径/容器检查。

1. 从Git确认的版本制作仅程序文件发布包，附 `release-manifest.json`（相对路径→SHA256）。
   禁止data、.env、.git、链接、缓存、模型和凭据进入包。
2. 上传到 `/tmp/listener-YYYYMMDD-N.tar.gz`，上传脚本命名 `/tmp/listener-update-YYYYMMDD-N.py`。
3. 调用 `python3 /tmp/listener-update-YYYYMMDD-N.py /tmp/listener-YYYYMMDD-N.tar.gz YYYYMMDD-N`。
4. 工具检查分句队列、AI处理状态、挂载和镜像，使用当前运行镜像作构建基础。
5. 隔离容器执行后端测试和HTTP检查；再次确认没有新任务才切换。
6. 备份程序、容器信息和重要数据；NAS原媒体缓存 `cache/nas/audio/`不重复备份。
7. 验证重要备份和所有生产数据SHA256、服务健康、其他容器ID，以及真实界面。
8. 成功后保留当前/上一版本，清理更早未使用的Listener镜像和临时发布文件。

工具不执行全局docker prune，不删被任何容器（含停止容器）引用的镜像，
不清理BBC、Portainer等应用，不碰共享构建缓存。回退镜像显示Unused是有意保留。

## 回退

每次部署备份目录 `/data/backups/listener-before-YYYYMMDD-N`，权限限制为管理员。
代码部署不会迁移/重写生产数据，通常只需切回对应镜像及Compose配置。
若新代码产生的数据不兼容，须先停止应用、备份当前数据并审查差异，
不能盲目将旧data.tar.gz覆盖生产目录。NAS原媒体缓存不在重要备份内，可从原NAS重建。
失败切换时工具恢复旧程序/配置并启动旧容器；新加文件的存在不等于旧代码会启用。

## 数据保护

生产分句、修正、AI预览、Key、文件分类、任务库和模型不随程序目录移动。
本地Python data也必须保护，整理前逐文件记录SHA256，迁移后核对。
文档中不要记录密码/Key，备份不能提交GitHub。生产媒体缓存淘汰当前仍需手动安全操作。

## 2026-12-07整理基线

整理源：`C:\VSProjects\English\20261128\Listener-AI-Local`。
已部署的功能整理后进入GitHub；旧复制基线、AI_TEST/LOCAL_TEST历史说明合并为README和本文件。
功能不变化，普通分句仍第3版；已知“完整意群保护”旧版本提示对AI结果误判尚未修复。