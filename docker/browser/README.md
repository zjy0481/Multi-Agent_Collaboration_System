# 可选的离线浏览器验收

普通命令和常规验收继续使用原沙箱。只有管理员在启动进程中配置 `COLLABORATION_BROWSER_IMAGE`，并且验收调用显式声明 `browser=true` 时，才使用这个镜像。镜像内有 Python、系统 Chromium 和 Python Playwright。构建需要联网下载依赖，只将本目录作为构建上下文。不要向镜像或构建参数写入凭据。

```powershell
docker build -t collaboration-browser:harness-test docker/browser
$env:COLLABORATION_BROWSER_IMAGE = 'collaboration-browser:harness-test'
```

在同一终端按项目说明启动平台即可。已经运行的进程要在下次启动时才会读取配置。要恢复默认值，删除启动环境里的这个变量。普通沙箱仍由 `COLLABORATION_SANDBOX_IMAGE` 设置。

## 运行边界

- `run_validation` 和 `verify_package` 先用独立容器准备输入，再把已核对的目录只读挂到执行容器的 `/workspace`。容器无外部网络，使用非特权用户、只读根文件系统、1 核和 256 MiB 内存。命令最多 60 秒，创建容器、准备输入与执行合计最多等待 70 秒。清理工作另计。已到截止时间的创建请求最多再等 5 秒获取容器编号，仅用于回收。
- 浏览器档单独允许 96 个进程和线程。普通执行与常规验收仍为 64。浏览器运行时的临时文件放在 `/scratch`，需要生成文件的测试可以在该目录复制工作副本。`/tmp` 不可执行。测试服务仅监听容器内的 `127.0.0.1`，使用动态端口。
- Chromium 使用 `--no-sandbox --single-process --no-zygote`，安全边界依赖 Docker 隔离。镜像构建时未锁定 Debian 系统包的具体版本，换机器或重建后应先运行下方自测。

## 保存验收截图

在 `run_validation` 中声明 `"exports": ["qa/flow.png"]`，并在 Playwright 脚本里创建目录、保存图片。

```python
from pathlib import Path

target = Path("/scratch/qa/flow.png")
target.parent.mkdir(parents=True, exist_ok=True)
page.screenshot(path=str(target))
```

检查 `passed` 和 `exports_complete`。文件保存成功后，用 `publish_artifact` 发布私有工作区的 `qa/flow.png`。图片无需写入标准输出。路径限制、重试和读者授权见 [Harness 验收说明](../../docs/harness.md)。

## 本地自测

从仓库根目录在独立的 PowerShell 会话执行。

```powershell
$taskTmp = Join-Path $PWD.Path ('.tmp/browser-smoke-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $taskTmp | Out-Null
$env:TEMP = $taskTmp
$env:TMP = $taskTmp
$env:TMPDIR = $taskTmp
$env:RUN_BROWSER_IMAGE_TEST = '1'
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider -q tests/test_browser_image.py --basetemp (Join-Path $taskTmp 'pytest')
```

自测把 [smoke.py](smoke.py) 作为固定版本只读挂载，走正式验收入口。Playwright 填写自造房间表单，点击提交，检查成功结果，重复提交后检查冲突。未设置 `RUN_BROWSER_IMAGE_TEST=1` 时跳过容器测试。这里验证的是验收环境和示例表单，实际交付物还需要独立的业务用例与审核。传入文件名运行 `python3 -I qa.py room.html` 时，脚本读取指定页面，文件缺失会失败。四角色交接、浏览器验收和下载的完整复验方法见[任务恢复与验收指南](../../docs/harness.md#docker-与浏览器联测)。
