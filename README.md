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
- **边做边说**：默认连过程消息也念，能听着跟进进展（想只听最终结论见第五节）。
- **先出声再续**：长回复拆成 2–3 段，首段约 2–3 秒就开口，后面在播放期间生成好。
- **新的顶掉旧的**：有新内容时立刻停掉正在播的，不会越积越旧。
  同一条答案的后续段例外，它们会按顺序接着播。
- **有上限**：单次最多念 600 字。被截断时结尾会补一句"……后续内容省略。"，让你知道没念完。
- **繁体中文也能念对**：合成前会先转成简体；多音字（打折/折本/折腾）可以用词表标注读音，见第三节。

## 三、繁体中文与多音字（文本规范化）

合成之前，文本会先过一遍**规范化**。两层都在**插件目录下的独立文件**里，改完保存就生效
（不用重启任何东西，也不用动 `config.json`）：

1. **繁体转简体**（`t2s.json`）——模型的中文前端是按简体训练的，繁体字经常被念错
   （發/髮、乾/幹、著/着 这类）。默认开启。
2. **多音字词表**（`pronunciation.json`）——以**词**为单位替换成带读音标注的文本
   （OmniVoice 的行内拼音：大写拼音 + 声调数字），模型按标注念。

```
銀行 → 银行 → 银HANG2      繁转简先做，词表按简体匹配；只注「行」，银 留着
打折 → 打ZHE2              折 zhé，不是 shé
折本 → SHE2本              折 shé（亏本）
```

### 为什么只注多音字（`银HANG2` 而不是 `YIN2HANG2`）

整词都换成拼音也能用，但**能留汉字就留汉字**：

- 留下的汉字是模型的上下文锚点。整词换成拼音后，模型只看得到一串字母；中英混排
  （`My银行`）时 `MyYIN2HANG2` 粘成一个词，更容易读歪。
- 语种是按"有没有汉字"判的。整词注音会把短段落里的汉字全部吃掉：
  `银行。` → `YIN2HANG2。` 就没有汉字了，会被当成英文，用英文音色去念拼音。
  `银HANG2。` 还留着「银」，仍是中文。
- 汉字占比越高，拼音越不容易被念成字母。

所以规则是：**只把需要修正读音的字换成拼音**，其余汉字原样保留
（`银行→银HANG2`、`重庆→CHONG2庆`、`长大→长ZHANG3大`）。
一个词里每个字都是多音字时才会整词注音（`参差→CEN1CI1`、`行长→HANG2ZHANG3`）；
这种纯拼音段落桥会用规范化前的原文兜底语种，不会掉到英文音色。

### 多音字为什么需要手工表

`著`、`乾`、`藉`、`隻`、`臺` 这类字在繁简之间是一对多，字表只能选一个默认（`著` → `着`，
`乾` → `干`），所以 `t2s.json` 里另有一张**词组表**兜住例外（乾隆、著名、慰藉、瞭望…），
文件开头有注释说明。

读音本身没法靠字表猜：同一个「折」在「打折」「折本」「折腾」里是三个音，只能按词标注。

### 自己加词

编辑 `pronunciation.json`：

```json
{
  "entries": {
    "长大": "长ZHANG3大",
    "银行": { "say": "银HANG2", "note": "行 háng，容易读成 xíng" }
  }
}
```

规则：

- 键是**词**，长词优先：`银行家` 会先命中 `银行`，剩下的 `家` 原样保留；
- 值按**字对位**替换：一个字要么原样留着，要么换成**一个**拼音音节（`银HANG2` = 银 留着、
  行 换成 HANG2）；字数不能少，否则等于吞字；
- 拼音**大写**，声调数字 1/2/3/4，轻声用 5，音节之间不用空格；
- 键可以写繁体（加载时会先繁转简），所以 `銀行` / `银行` 都能命中；
- 值里的汉字要写简体（值不会再过字表）；
- 值留空 = 临时停用这一条，不用删除；
- 保存即生效（按文件修改时间自动重载）。

`t2s.json` 同理：`chars` 里加字对（`"萬": "万"`），`phrases` 里加词组。

改完想确认"真的念对了"，可以跑一遍反向识别（Whisper，CPU，不占显存）：

```bash
python asr_check.py "他去年在银行存了一大笔钱，这批货物打了折。"
# 原文: 他去年在银行存了一大笔钱，这批货物打了折。
# 听到: 他去年在银行存了一大笔钱这批货物打了折
```

### 想关掉 / 换成自己的表

| 想做什么 | 怎么改 `config.json` |
|---|---|
| 关闭繁转简 | `"convertTraditional": false` |
| 关闭多音字表 | `"pronunciationFile": ""` |
| 换一张表（例如分角色配音用不同表） | 把 `t2sFile` / `pronunciationFile` 指到别的 json 路径 |

两个文件不存在、或者写坏了，都不会让朗读中断：文件缺失就跳过该层，写坏时**保留上一份**
可用内容，错误会出现在 `GET /health` 的 `t2sError` / `pronunciationError` 里。

### 怎么确认表生效

```powershell
# 只看文本层，不占显存、不加载模型
Invoke-RestMethod "http://127.0.0.1:8712/normalize?text=他去年在銀行存錢，這批貨物打折出售"
```

返回 `text`（最终送合成的文本）、`converted`（繁转简字数）、`pron`（命中的词）、`changed`。
`GET /health` 会回显两个文件各加载了多少条。

## 四、还能怎么用（绕过界面）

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

**只吃 `.txt`**（UTF-8 / UTF-8 BOM / UTF-16 都能读）。`.epub` / `.mobi` / `.pdf` 这些是打包或
二进制格式，直接传会**明确报错**（不会把文件字节念出来）：

```
[!] 这是 .epub 文件，不是纯文本，不能直接念；epub 是打包格式：先用
    calibre / pandoc 转成 txt，或解压出里面的 xhtml/txt 再念
```

本工具只负责"给我 txt，我给你 wav"；电子书 → txt 的转换是另一件事，用 calibre 的
`ebook-convert`、pandoc，或者任何能解包 epub 的工具都行。

**给一个目录**时按文件名顺序处理目录里的每个 `.txt`（不递归），各生成**同名 wav**：
默认写在 txt 旁边（`a.txt` → `a.wav`），加 `-o out\` 就统一写到 `out\`。
目录里没有 txt、但有电子书文件时，会顺手把那些文件名列出来提示你（同样是让你先转换）。
目录模式**不自动播放**（想逐个听加 `--play`）；空 txt 自动跳过，单个文件失败不会中断整批，
结束时打印成功/跳过/失败统计，有失败则退出码为 1，`--skip-existing` 可断点续做。

文本较长时（默认 120 字一段）会**在上层按标点分段**：
播放模式边播边合成，写文件模式把所有段拼接成一个 wav。

为什么是 120 字：OmniVoice 自己对超过约 30 秒（中文 ≈140 字）的输入还会再切一次，
而且切在**逗号**上。上层先切到 120 字，模型就不会再切，所有接缝都落在我们自己挑的
句末标点上。这个值已经调好，平时不用动（`--chunk` 只是调试用的口子，设成 >140 会打提示）。

分段细节：

- 断点优先级：句末（`。！？!?…；;` 和"后跟空格的英文句点"）> 子句（`，,、：:`）> 硬切。
  整窗连一个标点都没有时才硬切；这时英文退到最后一个空格（不切在词中间），中文只能硬切。
- 没有标点结尾的**短行**（章节标题、列表项）会自动补一个句号，并且**单独成段**：
  换行本身不会让模型停顿，不补的话「第一章 XXX」会和正文连成一句念下来。长裸行当作
  硬折行处理——并回上一段，不会被误加标点。
- 其余普通段落**合并**成 120 字一段：对白密集的书（一行一句）不会变成"一行一次请求"，
  每次请求那 1.5 秒的固定开销能省掉一大半。
- 以破折号结尾的行视为"话被打断"，不补标点，直接和下一行拼回去；右引号/右括号跟着
  前一段走（下一段不会以 `”` 开头）。
- 拼接时按结尾标点补停顿：句末接缝约 0.5 秒、子句约 0.3 秒（已经算上语音服务自带的
  0.1 秒首尾静音），避免听起来像逗号/句号被吞掉。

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

其他接口：`GET /health`（状态）、`GET /voices`（音色列表）、`POST /warmup`（预加载）、
`GET /normalize?text=…` / `POST /normalize`（只看文本规范化结果，不占显存）。

## 五、想改的东西

全部在插件目录的 `config.json` 里，**改完大多立刻生效**。

| 想改什么 | 键 |
|---|---|
| 用哪个音色（按语种） | `voices` |
| 语速 / 采样步数（越小越快） | `speed` / `numStep` |
| 单次念多少字 | `maxChars` |
| 截断时那句提示 | `clipSuffix`、`clipSuffixMode` |
| 分段的三档长度 | `segmentFirstChars`、`segmentSecondChars`、`segmentChars`（默认 60 / 120 / 120，超过 140 会被模型再切一次） |
| 过程消息也念 / 只听结论 | `speakOnlyFinalAnswer`、`turnQuietMs` |
| 不念代码块 / 剥 Markdown | `skipCodeBlocks`、`stripMarkdown` |
| 繁体转简体 / 多音字表的位置 | `convertTraditional`、`t2sFile`、`pronunciationFile`（见第三节） |
| 输出音量（把各音色拉齐） | `loudnessTarget`（dBFS，负值开启）、`loudnessPeakCeiling` |

生效时机分三种：

- **大部分键**：下一次朗读就生效，不用重启任何东西
- **`model` / `device` / `pythonExe` / `bridgePort`**：要重启语音服务（杀掉 python 进程即可，插件会自动拉起）
- **`speakOnlyFinalAnswer` / `turnQuietMs` / `minChars` / `bridgePort`**：要重挂载插件行（禁用→启用），**之后按 F5 刷新页面**

完整参数表在不改代码的情况下也能看：`GET /health` 会回显大部分当前生效值。

## 六、用之前需要有什么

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

## 七、常见问题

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

**繁体字念错了 / 某个多音字读错**
繁体字在合成前会自动转简体（见第三节），如果还有漏，把那对字加进 `t2s.json` 的 `chars`；
多音字（同一个字在不同词里读音不同）只能按词修：往 `pronunciation.json` 的 `entries` 里加
一条（只注那个多音字，例如 `"银行": "银HANG2"`），保存后下一次朗读就生效，不用重启。
先用 `/normalize` 看一眼实际送进合成的文本，确认是"没转换"还是"转换了但读音仍不对"。

**念出来的是一堆乱码 / 报"不能直接念"**
说明把**电子书文件当文本**喂进来了：`.epub`/`.mobi` 本质是压缩包，直接按文本读就是一堆
`PK` 开头、`mimetypeapplication/epub+zip` 的乱码（模型会老实念几十秒噪声）。现在遇到这些格式
会直接报错并告诉你先转成 txt，只接受 `.txt`。如果明明给了 txt 还报"二进制"，
多半是文件损坏，或者其实是个改了后缀的 zip/epub——解压出真正的 txt 再试。

**表改完没生效**
先看 `GET /health`：`t2sError` / `pronunciationError` 有内容说明 JSON 写坏了（坏文件会保留上一份
可用表，不会中断朗读）；`t2sChars` / `pronunciationEntries` 是当前加载条数，条数没变就是文件没被
识别（路径不对，或 `convertTraditional` / `pronunciationFile` 被改成了别的值）。

## 八、关掉 / 卸载

**临时关闭**：点一下喇叭图标。

**彻底卸载**：删掉 `%DSH_HOME%\profiles\<profile>\node_modules\omnivoice-tts`，
从该 profile 的 `package.json` 里去掉 `omnivoice-tts`（`dependencies` 与 `dsh.profile.bundles` 两处），
再到 Plugins 页面禁用它。OmniVoice 的模型和音色不受影响，仍可单独使用。
