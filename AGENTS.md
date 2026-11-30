# AGENTS.md — omnivoice-tts 维护者手册

面向 agent 与维护者。**用户文档在 [README.md](README.md)**，这里只写实现、契约与踩过的坑。

## 一、架构

```
浏览器 (DSH Web UI)
  │  client.js：喇叭按钮 + 轮询 + 播放
  │  GET /omnivoice-tts/state | /next?since=N | /audio/<id>
  │  POST /omnivoice-tts/toggle | /speak
  ▼
DSH Host 进程（index.js，运行在 DSH 主进程内，不额外监听端口）
  │  1. 监听 session/event → assistant/message，只取 type:"text" 块
  │  2. 切段、按序合成、维护内存队列（id → wav buffer）
  │  3. 需要时拉起 Python 桥并管理其生命周期
  ▼
tts_bridge.py（独立进程，默认 127.0.0.1:8712）
  │  OmniVoice 模型常驻（fp16 ≈2 GB）
  │  strip Markdown → 截断(带提示) → 按语种选音色 → 24 kHz WAV
  ▼
wav 字节 → Host 队列 → 浏览器 blob 播放
```

**为什么桥是独立进程**：模型加载 6–10 秒、占 2 GB 显存，必须常驻；插件在它挂掉时自动拉起
（`ensureBridge`，实测 3 秒内恢复）。Host 半不额外监听端口，复用 DSH 已有的 web 服务器，
因此客户端不需要 CORS。

## 二、必须知道的不变量与坑

1. **Host 代码不能热重载**。HMR 的模块监听根目录是**启动时**读的（base bundle 里 `root: []`），
   而本插件经 junction 链进 `node_modules`，也在 `**/node_modules` 忽略清单里。
   禁用→启用插件行只重挂载 `apply()`、**不会重新 import 模块**。
   - 改 `index.js` / `client.js` 的 JS 逻辑 → 要重启 DSH
   - `apply()` 每次重挂载都会重读 `config.json`，所以**改 Host 侧配置**只要重挂载
   - 改 `client.js` → 页面 F5（服务端按文件读取，刷新即拿到新文件）
2. **`webServer` 前缀路由的匹配规则**是 `pathname === prefix || pathname.startsWith(prefix + '/')`。
   注册 `/x/audio` 才能匹配 `/x/audio/1`；注册 `/x/audio/` 永远匹配不到。
3. **HTTP 响应头是 latin-1**。中文音色名必须 `urllib.parse.quote` 后再放进头
   （否则 `UnicodeEncodeError` 且连接被重置）。
4. **`.bat` 必须纯 ASCII**。cmd 按控制台代码页解码，`.bat` 里的中文会吃掉每行首个字符
   （实测出现 `OOT`、`_HOME` 这类残缺命令），甚至把 `->` 当重定向生成乱码空文件。
5. **`.ps1` 要 UTF-8 带 BOM**。Windows PowerShell 5.1 读无 BOM 文件按 ANSI，中文会破坏引号配对。
6. **不要用 `Get-Content`/`Set-Content` 改含中文的 UTF-8 源码**：读取按 ANSI、写回 UTF-8 会二次损坏。
   改文件用 Python（`open(encoding='utf-8')`）或文件编辑工具。
7. **PowerShell 里反引号是转义符**。给 node 内联 `-e` 传含模板字符串的脚本会被吃掉，
   把测试脚本写成 `.mjs` 文件再跑。
8. **音色 prompt 缓存按 mtime 失效**。`build_voices.py` 原地覆盖 `.pt`，只按路径缓存会一直用旧音色。
9. **前端音频用 blob 播放**。直接流式拉 keep-alive 的 WAV 响应会被媒体栈截断。
10. **`/next` 的 `chars` 是切段后的文本长度**，不是码点数；不要拿它推断时长。
11. **`.bat` 里 `%ERRORLEVEL%` 不能写在 `( )` 块内**：整个块在解析时就把 `%ERRORLEVEL%`
    展开成进入块之前的值，`exit /b %ERRORLEVEL%` 会返回上一次的旧值（实测本该 1 却返回 0）。
    需要带退出码时用 `goto :label` 把调用挪出块，或用不带参数的 `exit /b`。

## 三、文本管线（桥内，顺序执行）

1. `strip_markdown`：去 `**`/反引号/`#`/列表符/`>`/表格竖线/链接语法/HTML 标签与实体；
   ``` 围起来的块按 `skipCodeBlocks` 整块丢弃。
2. `clip_text`：超过 `maxChars` 时在窗口内找最后一个句号/换行/英文句末；
   仅当它能保住 `clipAtSentenceRatio`（默认 0.6）预算才在那里截，否则硬截；
   被截断时追加 `clipSuffix`（默认 `clipSuffixMode=always`：任何截断都提示；设为 `hard` 则只在硬截时提示）。
  **注意沿用关系**：这个截断现在发生在 **Host 的 `splitForSpeech`**（分段 ≤450 字，桥不会再触发 clip），所以 Host 侧也必须走同样的提示逻辑，否则提示会丢。
   > 历史 bug：旧实现无条件截到窗口内最后一个句号，"一句结论 + 一堆列表"会只念开头一句
   > （654 字 → 25 字，3%）。现为 596 字（91%）。
3. `guess_language`：假名→ja，谚文→ko，汉字→zh，否则 en；据此查 `voices` 映射选音色。
4. 响度归一化（可选）：`loudnessTarget < 0` 时把输出 RMS 拉到该 dBFS，并用 `loudnessPeakCeiling`（默认 −1 dBFS）限制峰值，避免削波；应用后的增益写进 `X-TTS-Gain` 响应头。**按段独立归一化**，所以一条答案内各段电平一致。
5. `model.generate`：内部还有一层自动分块（`audio_chunk_threshold=30s`、
   `audio_chunk_duration=15s`），探针实测 500 字 → 7 块。对调用方透明。

## 四、分段与播放语义（Host + Client）

- **分段**：`splitForSpeech(text, cfg)` 把一次朗读切成 2–3 段，目标 `60 / 120 / 400` 字
  （`maxChars=600` 时实测 50 / 100 / 450）。切在句子边界，剩余量不足
  `max(目标+minChars, 目标*1.25)` 时并入上一段，避免碎尾。
- **为什么这样切**：首段 50 字 ≈ 10 秒语音、≈1.5 秒生成，首音 2–3 秒；
  首段播放期间后两段已就绪。**段是顺序合成的**（`await` 前一段完成才发下一段），
  保证 `/next` 的 id 顺序即播放顺序。
- **`group`**：同一次朗读的各段共享一个递增 group；新消息到来时 `activeGroup` 自增，
  旧组未合成的段直接作废。
- **`source`**：`sessionKey(session)`，用于区分渠道。客户端规则：
  同 group → 续播；不同 group 且同 source（或未知）→ `preempt()` 顶掉；
  不同 source → 排队不打断。
- 旧版 Host 不带 `source`/`group` 时，客户端退化为"全局顶掉"。

## 五、HTTP 契约

| 路由 | 方法 | 说明 |
|---|---|---|
| `/omnivoice-tts/state` | GET | `{enabled, bridgeReachable, pending, lastId}` |
| `/omnivoice-tts/toggle` | POST | `{enabled}` → `{enabled}`，写入 `state.json` |
| `/omnivoice-tts/next?since=N` | GET | 最小 id > N 的条目；无则 `{id:0}`。含 `url/language/duration/chars/source/group/index/total` |
| `/omnivoice-tts/audio/<id>` | GET | `audio/wav`，内存队列（上限 12 条） |
| `/omnivoice-tts/speak` | POST | `{text}`，手动触发（测试用），返回 `{id,group}` |

桥自身（8712）：`POST /synth {text,voice?,speed?}`、`POST /v1/audio/speech`（OpenAI 兼容，
`voice` 可写 `.pt` 名，标准名如 `alloy` 回落到语种映射；非 wav 格式返回 400）、
`GET /voices`、`GET /health`、`POST /warmup`。
响应头：`X-TTS-Language`、`X-TTS-Voice`（URL 编码）、`X-TTS-Duration`、`X-TTS-Elapsed`、`X-TTS-Chars`。

## 六、配置的三类生效时机

| 类别 | 键 | 生效方式 |
|---|---|---|
| 桥热键 | `voices`、`voiceDir`、`numStep`、`speed`、`maxChars`、`minChars`、`stripMarkdown`、`skipCodeBlocks`、`clipAtSentenceRatio`、`clipSuffix`、`clipSuffixMode`、`loudnessTarget`、`loudnessPeakCeiling` | 下次请求（比对 config.json mtime） |
| 桥冷键 | `model`、`device`、`pythonExe`、`bridgeHost`、`bridgePort`、`projectDir` | 重启桥；`/health.restartRequired` 会列出未生效项 |
| Host 挂载时读 | `bridgePort`、`autoStartBridge`、`enabledByDefault`、`stateFile`、`speakOnlyFinalAnswer`、`turnQuietMs`、`minChars`、`segment*` | 禁用→启用插件行（`apply()` 重跑） |

## 七、安装机制（可复现）

1. `%DSH_HOME%\profiles\<profile>\node_modules\omnivoice-tts` → 指向插件目录的 junction；
2. profile `package.json`：`dependencies["omnivoice-tts"] = "link:<插件目录>"`，
   并把 `omnivoice-tts` 追加进 `dsh.profile.bundles`；
3. 插件自带 `cordis.patch.yml` 插入 `omnivoice-tts` 行（bundle 的 patch 层）。

改 `dsh.profile.bundles` 会触发 HMR 重组（新 bundle 可热加载），实测 2 秒内路由生效。
卸载反向操作即可；模型与音色留在 `%OMNIVOICE_DIR%`。

## 八、验证记录（2026-11-28，RTX 3080 Ti）

| 项目 | 结果 |
|---|---|
| 插件热加载 | 改 profile 后 2 秒内路由生效 |
| 同源路由 | `/state` `/toggle` `/next` `/audio/<id>` 全部 200 |
| 自动朗读 | 子代理回复被自动抓取（`chars=7`，语种 `zh`） |
| 合成正确性 | Whisper 反向识别，长句短句与原文一致 |
| 桥自动拉起 | 杀掉后 `toggle` → 3 秒内由 DSH 主进程拉起 |
| 桥热重载 | 改 `voices.zh` 同进程即时切换（`configReloads` 递增、PID 不变）；改 `device` → `restartRequired:["device"]` |
| 独立接口 | `/synth` 与 `/v1/audio/speech` 均返回 wav；`voice=alloy` 回落；mp3 → 400 |
| 命令行 | `speak.py` 合成到文件 5.48 s/2.96 s；桥杀掉后自动拉起 17.9 s（含加载） |
| 目录模式 | `朗读.bat <dir>` → 每个 txt 生成同名 wav（实测 a.txt/b.txt → a.wav/b.wav，24 kHz 单声道）；子目录与非 `.txt` 忽略，空 txt 跳过并计数；不自动播放 |
| 目录模式输出 | `-o out\` 写到 `out\`；重跑 `--skip-existing` 全部跳过；`-o nope.wav` 报错且退出码 1（原本误报 0，见第二节第 11 条） |
| 目录模式分段 | 456 字 txt → 2 段拼接成 `d-long.wav`（97.3 s，24 kHz 单声道） |
| 进程归属 | 插件拉起的桥父进程为 DSH 主进程；`speak.py` 拉起的是脱离子进程，共用同一实例 |
| Markdown 剥离 | 强调/反引号/链接/表格竖线全清；代码块按开关丢弃 |
| 截断修复 | 654 字列表文本：修复前送合成 25 字(3%) → 修复后 596 字(91%) |
| 截断提示 | 1024 字无句号文本 → 送合成 608 字，结尾被念出"后续内容省略" |
| 语种匹配 | 同语种参考下短句 100%（「好的。」曾从 100% 掉到念成「ほで」，换中文参考后恢复） |
| 分段 | 600 字 → 3 段 50/100/450；≤100 字 1 段；125 字 2 段 |
| 校验 | `node --check` 通过；`package.json` / `config.json` 解析通过 |

**未验证**：按钮在界面上的实际外观。本环境无浏览器控制，页面需登录态（401），
只能确认 Host 路由 + 浏览器端模块语法 + 清单，看不到渲染结果。

## 九、已知限制

1. **改 Host 侧 JS 必须重启 DSH**（见第二节第 1 条）。
2. **非流式**：每段一次生成完才返回；首音延迟 ≈ 首段合成耗时（默认 2–3 秒）。
3. **浏览器自动播放策略**：首次需一次用户手势（点按钮）解锁。
4. **显存**：桥常驻约 2 GB；与 OmniVoice 网页版同时开是两份。
5. **队列只存内存**：上限 12 条，重挂载即清空且 id 从 1 重新开始——客户端因此内置
   "id 回退自愈"（每 10 次空轮询比对一次 `/state.lastId`）。
6. **`.bat` 里的路径**：`朗读.bat` 用 `%OMNIVOICE_PYTHON%` 或内置默认路径找 Python，
   与 `config.json` 的 `pythonExe` 是两处，改一处要记得另一处。

## 十、文件职责

| 文件 | 作用 |
|---|---|
| `package.json` | 包清单：`dsh.bundle.patch` + `dsh.client`（浏览器端） |
| `cordis.patch.yml` | bundle 的 patch 层，插入 `omnivoice-tts` 行 |
| `index.js` | Host 半：事件监听、切段、路由、桥生命周期（导出 `splitForSpeech` 便于单测） |
| `client.js` | 浏览器半：按钮 + 轮询 + blob 播放 + 顶掉/续播/渠道规则 |
| `tts_bridge.py` | 常驻 TTS 服务（HTTP + OmniVoice + 文本管线） |
| `speak.py` | 命令行工具：文本 / `.txt` 文件 / **目录** → wav/播放；长文按句分段（`--chunk`，默认 400 字），播放模式预取 2 段边播边合成，写文件模式用标准库 `wave` 拼接。目录模式（`speak.py <dir>`）逐个 txt 生成同名 wav（默认同目录，`-o dir` 改输出目录），不递归、不自动播放、单个失败不中止 |
| `朗读.bat` | `speak.py` 的批处理外壳（纯 ASCII）；入参是目录时透传且**不追加 `--play`** |
| `config.json` | 全部路径与参数 |
| `state.json` | 开关状态（Host 写入） |
| `bridge.log` | 后台服务日志（`pythonw` 无窗口时唯一输出） |

## 十一、调试手册

```powershell
# 桥是否活着、模型是否加载、配置是否生效
Invoke-RestMethod http://127.0.0.1:8712/health | ConvertTo-Json -Depth 3

# 音色名是否解析到 .pt
Invoke-RestMethod http://127.0.0.1:8712/voices | ConvertTo-Json -Depth 3

# 插件侧状态与队列
Invoke-RestMethod http://127.0.0.1:19387/omnivoice-tts/state
Invoke-RestMethod "http://127.0.0.1:19387/omnivoice-tts/next?since=0"
```

- 桥由谁持有：`Get-CimInstance Win32_Process | ? { $_.CommandLine -like '*tts_bridge.py*' }`
- 残留清理：`... | % { Stop-Process -Id $_.ProcessId -Force }`
- 前台看日志：用 `python.exe` 直接跑 `tts_bridge.py`；后台模式下看 `bridge.log`
- 合成但没声音：先确认客户端是否拿到条目（`/next`），再看浏览器控制台是否被自动播放策略拦下
