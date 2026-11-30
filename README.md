# omnivoice-tts — 让 DSH 把 AI 的结论读出来

给 DeepSeek Harness 的 Web 界面加一个**喇叭按钮**：AI 回复完成后，用本地
[OmniVoice](https://github.com/k2-fsa/OmniVoice) 把**结论**念出来（不念思考过程）。
按钮随时可开关。

- 面向使用者：就是本文
- 面向开发/维护（架构、不变量、安装机制、验证记录）：见 [AGENTS.md](AGENTS.md)

### 本文的占位符

| 占位符 | 含义 | 示例 |
|---|---|---|
| `%PLUGIN_DIR%` | 插件源码目录 | `D:\path\to\omnivoice-tts` |
| `%OMNIVOICE_DIR%` | OmniVoice 项目目录（含 `.venv`、`voices`） | `D:\path\to\OmniVoice` |
| `%DSH_HOME%` | Harness 配置根目录（环境变量，默认 `%USERPROFILE%\.dsh`） | `%USERPROFILE%\.dsh` |
| `<voice-zh>` / `<voice-ja>` | 自建音色名（`voices\<名字>.pt` 的主名） | `voice-zh` / `voice-ja` |

---

## 一、开始使用

1. **刷新页面**（F5）。插件是后装的，已打开的标签页不会自动加载它。
2. 输入框下方会出现一个**喇叭图标**：灰色=静音，点一下变亮=开启。
3. AI 回复时就会念出来。

首次点开如果没声音，是浏览器的自动播放限制——**再点一次喇叭**即可（那一下点击就是解锁动作）。

## 二、听起来是什么样

- **只念结论**：思考过程、代码块、Markdown 符号都不会念出来。
- **边做边说**：默认连过程消息也念，能听着跟进进展（想只听最终结论见第四节）。
- **先出声再续**：长回复拆成 2–3 段，首段约 2–3 秒就开口，后面在播放期间生成好。
- **新的顶掉旧的**：有新内容时立刻停掉正在播的，不会越积越旧。
  同一条答案的后续段例外，它们会按顺序接着播。
- **有上限**：单次最多念 600 字。被截断时结尾会补一句"……后续内容省略。"，让你知道没念完。

## 三、还能怎么用（绕过界面）

插件和这些入口共用同一个语音服务，互不冲突。

### 命令行

```bat
朗读.bat "你好，这是一段本地合成的语音"        :: 合成并播放
朗读.bat book.txt                             :: 直接给 txt 路径，整篇念完
朗读.bat books\                               :: 目录：每个 txt 生成同名 wav
朗读.bat books\ -o out\                       :: 目录：音频统一写到 out\
朗读.bat books\ --skip-existing               :: 只补还没生成的
朗读.bat book.txt -o book.wav                 :: 整篇合成为一个 wav
朗读.bat "只存文件" -o out.wav                :: 只生成 wav，不播放
朗读.bat "换个音色" --voice voice-zh          :: 指定音色
朗读.bat "说慢一点" --speed 0.9               :: 语速
朗读.bat --list                              :: 列出可用音色
```

规则：不带 `-o` 时默认播放；带 `-o` 时只写文件（想边存边播再加 `--play`）。

**给一个目录**时按文件名顺序处理目录里的每个 `.txt`（不递归），各生成**同名 wav**：
默认写在 txt 旁边（`a.txt` → `a.wav`），加 `-o out\` 就统一写到 `out\`。
目录模式**不自动播放**（想逐个听加 `--play`）；空 txt 自动跳过，单个文件失败不会中断整批，
结束时打印成功/跳过/失败统计，有失败则退出码为 1，`--skip-existing` 可断点续做。

文本较长时（默认 400 字一段，`--chunk N` 可调）会**按句子边界自动分段**：
播放模式边播边合成，写文件模式把所有段拼接成一个 wav。

### 给别的程序调用（HTTP）

```bash
# 通用接口
curl -X POST http://127.0.0.1:8712/synth \
     -H "content-type: application/json" \
     -d '{"text":"你好"}' -o out.wav

# OpenAI 兼容接口：把 base_url 指到这里即可
curl -X POST http://127.0.0.1:8712/v1/audio/speech \
     -H "content-type: application/json" \
     -d '{"model":"tts-1","input":"你好","voice":"alloy"}' -o out.wav
```

Python 里：

```python
import requests
wav = requests.post("http://127.0.0.1:8712/synth", json={"text": "你好"}).content
open("out.wav", "wb").write(wav)
```

服务没起时，`朗读.bat` 会自动拉起（第一次约等 7 秒加载模型）；直接发 HTTP 则要求它已在运行。

其他接口：`GET /health`（状态）、`GET /voices`（音色列表）、`POST /warmup`（预加载）。

## 四、想改的东西

全部在插件目录的 `config.json` 里，**改完大多立刻生效**。

| 想改什么 | 键 |
|---|---|
| 用哪个音色（按语种） | `voices` |
| 语速 / 采样步数（越小越快） | `speed` / `numStep` |
| 单次念多少字 | `maxChars` |
| 截断时那句提示 | `clipSuffix`、`clipSuffixMode` |
| 分段的三档长度 | `segmentFirstChars`、`segmentSecondChars`、`segmentChars` |
| 过程消息也念 / 只听结论 | `speakOnlyFinalAnswer`、`turnQuietMs` |
| 不念代码块 / 剥 Markdown | `skipCodeBlocks`、`stripMarkdown` |
| 输出音量（把各音色拉齐） | `loudnessTarget`（dBFS，负值开启）、`loudnessPeakCeiling` |

生效时机分三种：

- **大部分键**：下一次朗读就生效，不用重启任何东西
- **`model` / `device` / `pythonExe` / `bridgePort`**：要重启语音服务（杀掉 python 进程即可，插件会自动拉起）
- **`speakOnlyFinalAnswer` / `turnQuietMs` / `minChars` / `bridgePort`**：要重挂载插件行（禁用→启用），**之后按 F5 刷新页面**

完整参数表在不改代码的情况下也能看：`GET /health` 会回显大部分当前生效值。

## 五、用之前需要有什么

- 本机装好的 **OmniVoice**（`%OMNIVOICE_DIR%`，含 `.venv`）
- 至少一个**音色** `voices/<名字>.pt`（用 OmniVoice 项目的 `build_voices.py` 从参考音频生成）
- 约 **2 GB 显存**空闲（和 OmniVoice 自己的网页版同时开会占两份）
- 参考音频的**语种要对应**：中文用中文参考、日文用日文参考，否则短句可能被念成另一种语言

任何一条不满足，喇叭按钮会显示"未连接"、朗读不工作，但**对话本身不受影响**。

自检环境（能打印出版本号和 `True` 就说明 Python 侧没问题）：

```powershell
%OMNIVOICE_DIR%\.venv\Scripts\python.exe -c "import omnivoice, torch; print(omnivoice.__version__, torch.__version__, torch.cuda.is_available())"
```

补充两点：

- 模型权重约 3 GB，默认从 `HF_HOME` 缓存读（OmniVoice 的 venv 里已有 `sitecustomize.py`
  把缓存指到项目内，不用另设环境变量）；想完全离线就把 `model` 写成权重目录的绝对路径。
- 参考音频支持 wav / flac / ogg / mp3，**不需要 ffmpeg**；只有 m4a、opus 才需要。
- 输出固定 **24 kHz 单声道 WAV**，要 mp3 需要自己转。

## 六、常见问题

**听不到声音**
先按 F5；再看喇叭图标是否亮着；再点一次它（解锁自动播放）；仍无声就看 `%PLUGIN_DIR%\bridge.log`。

**短句被念成日语**
音色不对。中文请用中文参考音频建的音色（`voices.zh` 指向它）。

**只念了一部分**
超过 `maxChars`（默认 600 字）会被截断，结尾有"……后续内容省略。"提示。想要更多就调大 `maxChars`。

**念的东西是旧的 / 声音落后于屏幕**
正常行为：新内容会顶掉旧的。如果一直不更新，按 F5 刷新。

**换音色后声音忽大忽小**
不同参考音频的响度不同，输出会跟着变。把 `loudnessTarget` 设成 `-20` 就会统一拉到 −20 dBFS（设为 0 关闭）。

**只想听最终结论，不想听过程**
把 `speakOnlyFinalAnswer` 改成 `true`（或 `turnQuietMs` 改成 `2500`），然后重挂载插件行。

## 七、关掉 / 卸载

**临时关闭**：点一下喇叭图标。

**彻底卸载**：删掉 `%DSH_HOME%\profiles\<profile>\node_modules\omnivoice-tts`，
从该 profile 的 `package.json` 里去掉 `omnivoice-tts`（`dependencies` 与 `dsh.profile.bundles` 两处），
再到 Plugins 页面禁用它。OmniVoice 的模型和音色不受影响，仍可单独使用。
