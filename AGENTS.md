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
  │  2. POST /normalize 整篇规范化（繁转简 + 多音字）→ 再切段
  │  3. 切段、按序合成、维护内存队列（id → wav buffer）
  │  4. 需要时拉起 Python 桥并管理其生命周期
  ▼
tts_bridge.py（独立进程，默认 127.0.0.1:8712）
  │  OmniVoice 模型常驻（fp16 ≈2 GB）
  │  strip Markdown → 规范化(text_norm.py) → 截断(带提示) → 按语种选音色 → 24 kHz WAV
  ▼
wav 字节 → Host 队列 → 浏览器 blob 播放
```

**为什么桥是独立进程**：模型加载 6–10 秒、占 2 GB 显存，必须常驻；插件在它挂掉时自动拉起
（`ensureBridge`，实测 3 秒内恢复）。Host 半不额外监听端口，复用 DSH 已有的 web 服务器，
因此客户端不需要 CORS。

**为什么规范化放在整篇、切段之前**：多音字表是**按词**匹配的，Host 先切段再让桥规范化时，
一个词可能被段边界切成两半而永远匹配不上（切点在句末，概率低但会静默出错）。所以 Host 先
`POST /normalize` 拿回整篇规范化结果，`speak.py` 同理（`normalize_text()`）；桥在 `prepare()`
里仍会再跑一次同一个 `TextNorm`（幂等：简体不是键、替换值也不再匹配），保证 `/synth`、
`/v1/audio/speech` 这类直接调用也走规范化。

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
12. **规范化表是"按词"的，所以必须在切段之前跑**（见第一节）。桥里 `prepare()` 也会跑一次，
    幂等依赖两点：简体字不是 `chars` 的键；替换值不会再命中 `entries` 的键。
13. **`t2s.json` 的 `phrases` 是保护机制，不是优化**。`乾隆→乾隆` 这种**同值**词组必须保留
    （加载时**不能**因为 `src == dst` 就丢掉，曾经这么写过，结果 乾隆→干隆、著名→着名）。
    表里每个词组都配了"简体写法→自身"两条（`乾清宮→乾清宫` 和 `乾清宫→乾清宫`），否则
    输入已经是简体时仍会被字表改坏；手工加词组时**两条都要加**。
14. **词组输出不会被字表再处理**。实现是先把命中段换成 `\ue000N\ue001` 占位符、跑完
    `str.translate` 再换回来；所以 `phrases` 的值必须**直接写成简体**（`乾清宮→乾清宫`，
    不是 `乾清宮→乾清宮`）。测试 `test_phrases_are_simplified` 守这一条。
15. **行内拼音格式 + 只注多音字**：大写拼音 + 声调数字（`银HANG2`），直接接在汉字位置上，
    **不加分隔符**；一个汉字位 = 一个保留的汉字或一个音节，**值不能比键短**（少写等于吞字）。
    模型不会把拼音念成字母（实测时长与汉字版同级：13 字基 2.19–2.74 s，加注音 2.46–2.93 s）。
    **能留汉字就留汉字，别整词注音**（`银行→YIN2HANG2` 是反例，`银HANG2` 才对），两个具体原因：
    - **语种判定翻转**：`guess_language` 只看汉字，`银行。` → `YIN2HANG2。` 之后一个汉字都没有，
      这段就被判成 `en`，用英文音色去念拼音（实测 `/normalize?text=银行` → `language:"en"`）。
      `银HANG2。` 留着「银」，仍是 `zh`。
    - **混合文本粘连**：`My银行` 整词注音后是 `MyYIN2HANG2`，拉丁字母和拼音连成一个词；
      `My银HANG2` 在脚本边界上断开，模型也有汉字当上下文锚点。
    一个词里每个字都是多音字时才整词注音（`参差→CEN1CI1`、`行长→HANG2ZHANG3`），这些纯拼音
    段落靠 `text_norm.language_for(raw, prepared)` 用原文兜底语种（`/normalize` 的 `language`
    和 `/synth` 的 `X-TTS-Language` 都走它），所以不会掉到英文音色。`test_text_norm` 守三条：
    `test_annotation_replaces_characters_one_for_one`（字数对位）、`test_values_are_simplified`、
    `test_polyphones_keep_their_context`（纯拼音条目 ≤15 条且不含 `银行`）。
16. **JSON 表用 `utf-8-sig` 读**。用户可能用记事本另存（带 BOM），BOM 留在第一个键上会让
    该条永远匹配不到。
17. **绝不能让二进制进合成**。`.epub` 是 zip：按文本读出来就是 `PK…mimetypeapplication/epub+zip`
    加一堆替换字符，模型会老老实实念 30 秒噪声（实测复现：`朗读.bat book.epub` → `语种=en`、
    652 段垃圾）。**本工具只吃纯文本**（epub → txt 是上游的事）。两道闸：
    `speak.py` 的 `read_input_text` 对 `.epub/.mobi/.pdf/…`（`EBOOK_EXTS`）直接报错并告诉
    用户先用 calibre 等工具转成 txt，对其余文件做二进制嗅探（`PK\x03\x04` / NUL / U+FFFD 比例）；桥对 `/synth`
    `/v1/audio/speech` `/normalize` 的原始 payload 做同样的检查，命中回 400。
    加新入口（脚本、别的工具）时不要绕过这两处。

## 三、文本管线（桥内，顺序执行）

1. `strip_markdown`：去 `**`/反引号/`#`/列表符/`>`/表格竖线/链接语法/HTML 标签与实体；
   ``` 围起来的块按 `skipCodeBlocks` 整块丢弃。
2. `TextNorm.normalize`（`text_norm.py`，**只对中文生效**：有汉字且无假名/谚文）：
   1. `t2s`：`phrases` 先命中并**占位保护**（`\ue000N\ue001`），剩余汉字走 `chars` 的
      `str.translate`，最后还原占位符。繁体专用部件多且同字多音，逐字替换前必须先保护词组。
   2. `pron`：按词最长优先的正则替换（一次 `re.sub`，替换结果不重扫），值就是行内拼音。
      键在加载时已经用 t2s 转成简体，所以表里写繁体也能命中转换后的文本。
      值里保留的汉字是上下文锚点（`银HANG2`），整词注音只留给每个字都是多音字的词（见第二节第 15 条）。
   > 两层都是**热重载**：`ReloadableJson` 比对 `(mtime_ns, size)`，坏 JSON 保留上一份并
   > 在 `/health.*Error` 里报错；文件缺失只是跳过该层。
3. `clip_text`：超过 `maxChars` 时在窗口内找最后一个句号/换行/英文句末；
   仅当它能保住 `clipAtSentenceRatio`（默认 0.6）预算才在那里截，否则硬截；
   被截断时追加 `clipSuffix`（默认 `clipSuffixMode=always`：任何截断都提示；设为 `hard` 则只在硬截时提示）。
  **注意沿用关系**：这个截断现在发生在 **Host 的 `splitForSpeech`**（Host 先把正文压到 `maxChars`，桥不会再触发 clip），所以 Host 侧也必须走同样的提示逻辑，否则提示会丢。
   > 历史 bug：旧实现无条件截到窗口内最后一个句号，"一句结论 + 一堆列表"会只念开头一句
   > （654 字 → 25 字，3%）。现为 596 字（91%）。
   > 注意顺序：规范化在截断**之前**，所以拼音替换会略微拉长字符数（`银行`→`银HANG2`，2 字变
   > 6 个字符；整词注音时更长），`X-TTS-Chars` 和 `maxChars` 都按替换后的长度算。
4. `guess_language`：假名→ja，谚文→ko，汉字→zh，否则 en；据此查 `voices` 映射选音色。
   调用方一律用 `text_norm.language_for(raw, prepared)`（`/normalize` 的 `language` 字段、
   `/synth` 与 `/v1/audio/speech` 的 `X-TTS-Language`）：拼音替换会吃掉汉字，只看规范化后的
   文本会把纯注音段落判成 `en`。
5. 响度归一化（可选）：`loudnessTarget < 0` 时把输出 RMS 拉到该 dBFS，并用 `loudnessPeakCeiling`（默认 −1 dBFS）限制峰值，避免削波；应用后的增益写进 `X-TTS-Gain` 响应头。**按段独立归一化**，所以一条答案内各段电平一致。
6. `model.generate`：内部还有一层自动分块（`audio_chunk_threshold=30 s`、
   `audio_chunk_duration=15 s`），探针实测 500 字 → 7 块。对调用方透明。
   **关键约束**：这一层切在 `。，；：！？.,;:!?` 上（逗号也算），块间 `cross_fade_chunks`
   补 ≈0.3 s 静音 + 淡入淡出，每块独立解码所以语调会重启。**上层必须把每段压到 ≈140 字
   （中文 ≈30 s）以下，否则模型会在逗号处补刀**，接缝就不由我们控制了。
   实测：400 字一段 → 模型切 7 块；120 字一段 → 不切。
   > 拼音标注会把这层"目标时长"估得偏长（按字符数估），但实测 120 字段内的少量替换不会
   > 触发内部再切；真出现接缝异常，先把 `--chunk` 调小。

## 四、分段与播放语义（Host + Client）

- **分段**：`splitForSpeech(text, cfg)` 把一次朗读切成若干段，目标 `60 / 120 / 120` 字
  （`segmentChars` 必须 ≤140，理由见第三节第 6 条；`maxChars=600` 时实测 50 / 117 / 113 / …）。
  切点优先级：句末（`。！？!?\n`，英文句点要求后跟空白）> 子句（`，、；：` 与 `,;:`）> 硬切。
  剩余量 ≤ 目标就直接成段（不再并尾），只有整窗没有标点才硬切。
- **归一化（切段前）**：`normalizeLines` 给"短裸行"补句末标点——换行本身**不产生停顿**
  （实测「第一章 开始\n今天天气…」中间的缝 < 0.1 s，标题直接和正文连读），所以标题/列表项/
  对白必须先有一个句号。长度门槛取 `min(30, 最长行*0.6)`：比折行宽度明显短的行才补标点，
  长裸行当作硬折行**并回上一段**，避免把硬折行的正文拆成一句一句。以破折号收尾的行是
  "话被打断"，不补标点、让它继续拼回下一行。
- **speak.py 的段粒度**：补过标点的短行（标题/列表项）**单独成段**，接缝才有明显停顿；
  其余普通段落**合并**后按 `--chunk` 切。合并很关键：一页对白上百行时"一行一次请求"会让
  每请求约 1.5 s 的固定开销把整本书拖慢一倍（实测 120 字 2.2 s，8 字也要 1.8 s）。
- **硬切兜底**：整窗没有标点时，英文退到最后一个空格（不切词；HP7 里 `almost d|irectly`
  已变成 `almost|directly`），中文只能硬切。句末/子句断点后的右引号要跟着前一段，
  否则下一段会以 `”` 开头；`_kind_of` 也必须先剥右引号再判类别，否则中文对白
  （都以 `…。”` 收尾）全被当成硬切，停顿从 0.5 s 退化成 0.3 s。
- **代码块**：`splitBlocks` 按 ``` 分组，`skipCodeBlocks` 为真时整块丢弃；为假时整块成段。
  绝不能切在围栏中间——围栏被切开，桥里 `strip_markdown` 认不出，代码会被念出来。
- **为什么这样切**：首段 50 字 ≈ 10 秒语音、≈1.5 秒生成，首音 2–3 秒；
  首段播放期间后面的段已就绪。**段是顺序合成的**（`await` 前一段完成才发下一段），
  保证 `/next` 的 id 顺序即播放顺序。
- **接缝停顿**：Host 侧不补静音（浏览器切 blob 的间隙 + 语音服务自带的 0.1 s 首尾 pad ≈0.2–0.5 s）；
  `speak.py` 写文件/播放时会按结尾标点补：句末 0.5 s、子句 0.3 s（均含 0.2 s pad）。
  实测句末接缝 0.64–0.67 s，和这个音色自己的句号停顿同量级。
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
`GET /normalize?text=…` 与 `POST /normalize {text}`（只跑 text_norm，不碰模型；返回
`{ok,text,converted,phrases,pron,changed,language}`，Host 与 `speak.py` 靠它先规范化再切段）、
`GET /voices`、`GET /health`、`POST /warmup`、`POST /shutdown`（立刻退出进程）。
响应头：`X-TTS-Language`、`X-TTS-Voice`（URL 编码）、`X-TTS-Duration`、`X-TTS-Elapsed`、`X-TTS-Chars`。
`/health` 额外回显 `convertTraditional`、`t2sFile`/`t2sChars`/`t2sPhrases`/`t2sReloads`/`t2sError`、
`pronunciationFile`/`pronunciationEntries`/`pronunciationReloads`/`pronunciationError`。

**`POST /shutdown` 的用途**：Windows 上两个 CUDA 上下文是**排队**执行的，OmniVoice 常驻时常量占着
2–3 GB 并在合成时独占 GPU。外部的长任务（例如先跑 whisper 再合成有声书）会在起 GPU 任务之前调它，
把整块卡让出来
（实测：同一个 120 s 窗口，空载 9 s，桥同时在合成 68 s）。插件侧 `ensureBridge` 每次合成前都探活，
所以桥被杀掉/自行退出都没关系，下一次朗读自动重启（十几秒到半分钟，比 `/health.loadSeconds` 报的
7 s 慢，因为还要算 Python + torch 的启动）。

## 六、配置的三类生效时机

| 类别 | 键 | 生效方式 |
|---|---|---|
| 桥热键 | `voices`、`voiceDir`、`numStep`、`speed`、`maxChars`、`minChars`、`stripMarkdown`、`skipCodeBlocks`、`clipAtSentenceRatio`、`clipSuffix`、`clipSuffixMode`、`loudnessTarget`、`loudnessPeakCeiling`、`convertTraditional`、`t2sFile`、`pronunciationFile` | 下次请求（比对 config.json mtime；`/normalize` 也会比对） |
| 桥冷键 | `model`、`device`、`pythonExe`、`bridgeHost`、`bridgePort`、`projectDir` | 重启桥；`/health.restartRequired` 会列出未生效项 |
| **表文件**（不在 config.json 里） | `t2s.json`、`pronunciation.json` 的内容 | 下次请求（各自比对 `(mtime_ns, size)`）；改键指向别的文件要改上面的热键 |
| Host 挂载时读 | `bridgePort`、`autoStartBridge`、`enabledByDefault`、`stateFile`、`speakOnlyFinalAnswer`、`turnQuietMs`、`minChars`、`segment*`、`normalizeText` | 禁用→启用插件行（`apply()` 重跑）；`index.js` 有改动时还要重启 DSH |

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
| 分段 | 600 字 → 6 段 50/117/113/120/117/83（都 ≤120，模型不再切）；≤100 字 1 段；125 字 2 段 |
| 上层切分（2026-12-04） | 120 字以内 → 模型不内部分块；超长句按逗号兜底（实测 141 字句 → 120 + 21，无跨词）；英文 `lazy \|`/`\| dog` 的跨词硬切消失 |
| 标题不连读 | 「第一章 开始\n今天天气…」原先 < 0.1 s 连读；现在标题补句号并单独成段，接缝 0.67 s |
| 接缝停顿 | txt（4 段）拼接：3 处句末接缝各 0.64–0.67 s；不再出现"逗号/句号被吞" |
| 裸行判定 | 折行宽 24 的中文段落 → 并回 1 段（不加标点）；`第一章 开始` → 补句号 |
| 代码块 | 围栏整块保留/丢弃，不再被切在两段之间（切开会把代码念出来） |
| 校验 | `node --check` 通过；`package.json` / `config.json` 解析通过 |
| 繁转简（2026-12-11） | `t2s.json` 1927 字 + 56 词组，`test_text_norm.py`（现 26 项）全过；10 段繁体小说体样本逐字复核，仅剩生僻异体（稜/跡/託 已补） |
| 多音字表（2026-12-11） | `pronunciation.json` 76 条；`银行→银HANG2`（只注多音字）、`打折/折本/折腾` 三音分开、`著名/著作` 不被 `著→着` 误伤 |
| 拼音是否真生效 | log-mel DTW：同文本重复渲染噪声底 ≈1.0（hanzi 0.88 / right 1.01 / wrong 1.06），`YIN2HANG2` vs `YIN2XING2` 均值 1.86 —— 差异明显高于噪声底，说明注音确实改变了读音；且拼音不会被念成字母（时长与汉字版同级） |
| 拼音反向识别（2026-12-12） | `asr_check.py`（whisper-large-v3-turbo，CPU）：`他去年在银行存了一大笔钱，这批货物打了折。` → 听到「他去年在银行存了一大笔钱这批货物打了折」（`银HANG2`→银行、`打ZHE2`→打折）；`My银行` → 「賣銀行」（My 听成"卖"，银HANG2 仍是银行）；`参差` → 「参差」（CEN1CI1）。只注多音字的写法确认能念出正确读音 |
| 表热重载 | 追加一条 → 下一次 `/normalize` 即命中；写坏 JSON → 保留上一份并报 `pronunciationError`；恢复文件后测试条目消失 |
| 配置热键 | `convertTraditional=false` → `/normalize` 原样返回（`/normalize` 里也做 config mtime 检查，之前漏了，已修） |
| Host 端到端 | stub `ctx` 载入 `index.js`：`session/event` → `/normalize`（8 字转简、4 词命中）→ 切段 → `/synth` → `/next` 取到 `chars=63` 条目 → `/audio/<id>` 返回 RIFF |
| speak.py 规范化 | 单文件：`繁转简 8 字、命中 4 处`，8.84 s wav；目录模式：2 个繁体 txt → 各自 wav，标题行补句号 |
| 二进制/乱码（2026-12-11） | 复现：`speak.py book.epub` → `语种=en`、`[2/652] sentence mimetypeappl`（epub 的 zip 头被当文本念）。修法两道闸见第二节第 17 条 |
| 非 txt 输入 | `speak.py book.epub` → `[!] 这是 .epub 文件，不是纯文本，不能直接念；…先用 calibre / pandoc 转成 txt…`，退出码 1；目录里全是 epub → 报"没有 .txt"并把 epub 文件名列出来；epub 改名 `.txt` / wav 改名 `.txt` → 二进制嗅探拦下 |
| 输入错误提示 | `.mobi/.azw3/.pdf` → 明确提示先转换；桥 `/synth` `/normalize` 收二进制 → 400（不再合成噪声） |
| 编码 | txt 的 UTF-8 / UTF-8-BOM / UTF-16-BOM 均正确解码（UTF-16 不再被误判成二进制） |
| 未验证（拼音音节） | ASR 能确认「银行/打折/参差」这类词被念成正确的词，但 whisper 用词表偏好会掩盖细微声调差异；**声调是否精确**仍只能靠 DTW + 人工听。`asr_check.py` 是这条验证的通路 |
| 整词注音的副作用（2026-12-12） | 复现：`/normalize?text=银行` → `YIN2HANG2`、`language:"en"`（汉字被吃光，会走英文音色）；`My银行` → `MyYIN2HANG2`（拉丁字母和拼音粘在一起）。改成只注多音字后 `银行→银HANG2`、`language:"zh"`，`My银HANG2` 在脚本边界断开；纯注音词（`参差→CEN1CI1`、`行长→HANG2ZHANG3`）由 `language_for` 用原文兜底，`/normalize` 与 `X-TTS-Language` 都报 `zh` |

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
7. **繁转简没有用 OpenCC**（本机无网络、也没装 opencc/zhconv）：`t2s.json` 是自建表
   （1927 字 + 56 词组），覆盖日常/小说用字，**生僻异体和专名可能漏**。漏了不会被发现，
   只会念回原音——补一条 `chars` 即可。要换权威表就把 `t2sFile` 指到转换出来的 JSON
   （结构：`{"phrases": {...}, "chars": {...}}`）。
8. **多音字表靠人工维护**：只能按词写，不会自动推断上下文；一条词在任何位置都生效
   （`银行` 出现就改成 `银HANG2`，包括它作为更长词的一部分时——长词要显式优先）。
   表里保留汉字的写法依赖"这个词里哪些字是多音字"的人工判断，判断错了就是某个字读错。
9. **行内拼音会改变字符数**：`maxChars` 截断、`/next` 的 `chars`、`speak.py` 的 `--chunk`
   都按替换后的长度算；一条答案里塞满注音时，实际"念的字数"会比字面少。
10. **单个汉字不能可靠修正**：`血`、`和`、`差` 这类没有稳定词边界的，别写真单字条目
    （会命中所有位置）；写成具体词组。

## 十、文件职责

| 文件 | 作用 |
|---|---|
| `package.json` | 包清单：`dsh.bundle.patch` + `dsh.client`（浏览器端） |
| `cordis.patch.yml` | bundle 的 patch 层，插入 `omnivoice-tts` 行 |
| `index.js` | Host 半：事件监听、切段、路由、桥生命周期（导出 `splitForSpeech` 便于单测） |
| `client.js` | 浏览器半：按钮 + 轮询 + blob 播放 + 顶掉/续播/渠道规则 |
| `tts_bridge.py` | 常驻 TTS 服务（HTTP + OmniVoice + 文本管线）；`prepare()` 依次 strip markdown → `TextNorm` → clip；`/normalize` 暴露纯文本层 |
| `text_norm.py` | 规范化层：`T2SMap`（词组占位保护 + `str.translate`）、`PronMap`（最长优先正则替换）、`TextNorm`（两个可热重载 JSON + 中文门槛） |
| `t2s.json` | 繁→简数据：`chars` 逐字、`phrases` 词组保护（值必须是简体）。手改即可生效 |
| `pronunciation.json` | 多音字表：`entries` 里 `词 → 只注多音字的行内拼音`（如 `银HANG2`），或 `{say, note}` 对象；值留空 = 停用 |
| `test_text_norm.py` | 纯 Python 单测（表结构/繁简样例/多音字/热重载/坏 JSON），不碰 GPU：`python -m unittest test_text_norm` |
| `test_speak_input.py` | 纯 Python 单测（只认 txt / 拒绝 epub 等容器 / 改名二进制嗅探 / 编码 BOM / 目录收集），不碰 GPU：`python -m unittest test_speak_input` |
| `e2e_bridge.py` | 端到端：`/normalize` 契约 + 表热重载 + config 热键 + 真合成。需要桥在跑（会加载模型） |
| `e2e_host.mjs` | 端到端：用 stub `ctx` 载入 `index.js`，跑 `session/event → /normalize → 切段 → /synth → /next`。绕过"Host 代码不能热重载"的限制 |
| `asr_check.py` | 反向识别验证：文本（先 `/synth` 再转写）或现成 wav → whisper-large-v3-turbo 转录，原文与听到的并排打印。CPU 推理，不占显存；改完多音字表用它确认"真的念对了" |
| `speak.py` | 命令行工具：文本 / `.txt` / **目录** → wav/播放；**只吃纯文本**：`read_input_text` 对 `.epub/.mobi/.pdf…` 直接报错并告诉用户先用 calibre 等工具转成 txt，其余文件做二进制嗅探（NUL/zip/U+FFFD），UTF-8/BOM/UTF-16 都能读；在上层按标点分段（`--chunk`，默认 **120 字**，压在模型 30 s 阈值以下），短裸行补句末标点、硬折行并回同段，播放模式预取 2 段边播边合成（段尾补停顿），写文件模式用标准库 `wave` 拼接并按结尾标点补静音。目录模式（`speak.py <dir>`）逐个 txt 生成同名 wav（默认同目录，`-o dir` 改输出目录），没有 txt 但有电子书时把文件名列出来提示；不递归、不自动播放、单个失败不中止 |
| `朗读.bat` | `speak.py` 的批处理外壳（纯 ASCII）；入参是目录时透传且**不追加 `--play`** |
| `config.json` | 全部路径与参数 |
| `state.json` | 开关状态（Host 写入） |
| `bridge.log` | 后台服务日志（`pythonw` 无窗口时唯一输出） |

## 十一、调试手册

```powershell
# 桥是否活着、模型是否加载、配置是否生效（含两个表的加载条数/错误）
Invoke-RestMethod http://127.0.0.1:8712/health | ConvertTo-Json -Depth 3

# 音色名是否解析到 .pt
Invoke-RestMethod http://127.0.0.1:8712/voices | ConvertTo-Json -Depth 3

# 只看文本规范化（不加载模型、不占显存）
Invoke-RestMethod "http://127.0.0.1:8712/normalize?text=他去年在銀行存錢，這批貨物打折出售"
# -> {text: '他去年在银HANG2存钱，这批货物打ZHE2出售', converted: 4, phrases: 0, pron: [银行, 打折], changed: true, language: 'zh'}

# 插件侧状态与队列
Invoke-RestMethod http://127.0.0.1:19387/omnivoice-tts/state
Invoke-RestMethod "http://127.0.0.1:19387/omnivoice-tts/next?since=0"
```

**三个测试脚本**（都不改 Host 代码就能跑）：

```powershell
# 纯单测：表结构 / 繁简样例 / 多音字 / 热重载 / 坏 JSON（秒级，无 GPU）
& "%OMNIVOICE_DIR%\.venv\Scripts\python.exe" -X utf8 -m unittest test_text_norm -v

# 纯单测：只认 txt / 拒绝电子书容器 / 二进制嗅探 / 编码 / 目录收集（秒级，无 GPU）
& "%OMNIVOICE_DIR%\.venv\Scripts\python.exe" -X utf8 -m unittest test_speak_input -v

# 端到端：/normalize 契约 + 热重载 + config 热键 + 二进制 400 + 一次真合成（需桥在跑）
& "%OMNIVOICE_DIR%\.venv\Scripts\python.exe" -X utf8 e2e_bridge.py

# 端到端：stub ctx 载入 index.js，跑 session/event → /normalize → 切段 → /synth → /next
node e2e_host.mjs

# 反向识别（CPU，whisper-large-v3-turbo）：改完多音字表确认读音真的对了
& "%OMNIVOICE_DIR%\.venv\Scripts\python.exe" -X utf8 asr_check.py "他去年在银行存了一大笔钱，这批货物打了折。"
```

- 桥由谁持有：`Get-CimInstance Win32_Process | ? { $_.CommandLine -like '*tts_bridge.py*' }`
- 残留清理：`... | % { Stop-Process -Id $_.ProcessId -Force }`（或 `POST /shutdown`）
- 前台看日志：用 `python.exe` 直接跑 `tts_bridge.py`；后台模式下看 `bridge.log`
- 合成但没声音：先确认客户端是否拿到条目（`/next`），再看浏览器控制台是否被自动播放策略拦下
