# Story-Rework v7 改造任务书：全云端 + CPU/GPU 并行吃满 + 稳定性升级

> **给执行者（Gemini）的说明**：本文档是可直接执行的改造规格。请**按阶段顺序**实施，每个阶段都是一个独立可合并的改动；每阶段结束必须运行 `python -m unittest discover -s backend/tests`，确保原有 17 个测试 + 本阶段新增测试全部通过。所有新行为都要有**环境变量开关**，默认值见各阶段说明，保证随时可回退到 v6.8 行为。

---

## 0. 背景与目标

### 0.1 现状（v6.8）
- 本地 Windows 跑：`server.py` 后端 + SQLite、Critic QA（Faster-Whisper/OpenCV）、FFmpeg 合片与母带。
- 云端单卡 RTX 4090 D 24GB 跑 ComfyUI：Z-Image-Turbo（生图）+ MiniMax H3（出视频），本地经 SSH 隧道访问 `:18188`。

### 0.2 已定位的资源浪费点（全部是**串行等待**）
| # | 位置 | 问题 |
|---|---|---|
| 1 | `passage_video.py` `PassageJobs._run_shot_chain()`（L562-654） | 每镜 **渲染(GPU) → 质检(CPU) → DeepSeek 归因(网络) → 重拍(GPU)** 串行。质检和归因期间 GPU 空闲；渲染期间 CPU 空闲。 |
| 2 | `passage_video.py` `PassageJobs.process()`（L793-805） | 单 GPU 时 `comfy_pool.max_workers()==1`，所有镜头链完全串行；ComfyUI 队列里永远只有 0~1 个任务，上传/下载/轮询间隙 GPU 空转。 |
| 3 | `passage_video.py` `ChapterAutomator._run()`（L1090-1142） | 段落严格串行：第 k 段的 DeepSeek 分镜、补资产必须等第 k-1 段全部完成；用 `time.sleep(2.5)` 轮询。 |
| 4 | `passage_video.py` `ensure_v5_assets()` | 同步阻塞生图，期间不能出视频。 |
| 5 | 合片/母带 | `libx264` 纯 CPU 编码；`mastering.py` 未接入主流程（仍需手动脚本调用）。 |

### 0.3 目标
1. **全部在云端运行**，本地只用浏览器（经 SSH 隧道）+ 定期回传成片/资产备份。
2. 引入**资源分道调度器**：GPU 道、CPU 道、API 道三条流水线并行，跑整章时 **GPU 平均利用率 ≥ 85%，CPU ≥ 50%**（以 `nvidia-smi`/`psutil` 采样为准）。
3. 顺带落地稳定性升级：OCR 字幕检测、SenseVoice 中文 CER、关键帧优先、母带自动接入、分镜规则加固。

### 0.4 硬约束（不得违反）
- **不改变** `idempotency.py` 的 `build_fingerprint()` 签名与已有字段语义（否则历史缓存失效）。新增输入（如关键帧）自然产生新指纹即可。
- **不删除/覆盖**任何已有资产：`data/novels/*/` 下立绘、声纹、场景图、已交付成片。
- 前端依赖的 HTTP API 路径与 job JSON 字段**只增不减**（`status/message/completed/total/cloud/...`）。
- 文件写入保持现有的 `.part → replace()` 原子写模式。
- 所有 QA 模型**只用 CPU**（`QA_DEVICE=cpu` 默认），显存 100% 留给 ComfyUI。

---

## 阶段 0：云端环境探测（只读，先做）

**新增** `backend/scripts/cloud_probe.py`：复用 `cloud_multi_gpu.py` 的 `ssh_connect/ssh_exec`，SSH 到云端执行并输出 JSON 报告：
- `nproc`、`free -g`、`df -h`（重点找持久化数据盘，如 `/root/autodl-tmp`）
- `nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv`
- `ffmpeg -hide_banner -encoders | grep -E "nvenc|libx264"`、`ffmpeg -version`
- `python3 --version`、ComfyUI 路径与其 Python 路径（沿用 `cloud_multi_gpu.py` L65-71 的探测逻辑）
- `curl -s http://127.0.0.1:8188/object_info` → 只输出节点名列表，并**标记**是否存在：`MiniMaxH3ImageToVideo`、`MiniMaxH3ReferenceToVideo`、`ImageCompositeMasked`、`VAEEncode`、任何名字包含 `Guide` 且包含 `H3`/`MiniMax` 的节点、任何 RMBG/BiRefNet 抠图节点
- `fc-list :lang=zh | head`（中文字体是否存在）
- `curl -sI https://speech.platform.bing.com`（Edge-TTS 外网可达性）

**验收**：生成 `docs/cloud_probe_report.json`。后续阶段的 worker 数量、编码器选择都读这份报告或运行时自动探测，不写死。

---

## 阶段 1：后端整体迁移到云端

### 1.1 跨平台清理
| 位置 | 改动 |
|---|---|
| `mastering.py` L484-486 写死 `C:\Windows\Fonts\msyh*.ttc` | 改为 `fonts.resolve_cjk_font()`：按顺序找 env `CJK_FONT_PATH` → Windows 字体 → Linux `/usr/share/fonts/**/NotoSansCJK*`、`SourceHanSans*`、`wqy-microhei.ttc`。找不到时抛出明确错误。 |
| `media.py` L796-798 ASS 样式写死 `Microsoft YaHei` | 字体名改为 `CJK_FONT_NAME`（Windows 默认 `Microsoft YaHei`，Linux 默认 `Noto Sans CJK SC`）；ffmpeg `ass=` 滤镜加 `fontsdir=` 参数指向字体目录。 |
| Edge-TTS（`media.py` L886/L919） | 保留；云端外网不通时自动降级为“仅字幕无旁白”，并在 job message 中提示，**不得让整章失败**。 |
| 所有路径 | 一律 `pathlib`；数据目录通过 `--data-dir` / env `STORY_DATA_DIR` 指定到持久化盘。 |

新增 `backend/fonts.py` 承载上述字体逻辑，供 `media.py`、`mastering.py` 共用。

### 1.2 部署脚本（新增 `deploy/`）
- `deploy/cloud_setup.sh`：
  - 创建**独立 venv**（`/root/autodl-tmp/story-venv`，**不要**装进 ComfyUI 的环境，避免依赖冲突）。
  - `pip install -r deploy/requirements-cloud.txt`：`opencv-python-headless numpy psutil paramiko funasr modelscope onnxruntime rapidocr-onnxruntime insightface open_clip_torch edge-tts`，torch 用 **CPU 版** wheel（`--index-url https://download.pytorch.org/whl/cpu`）。
  - 安装中文字体（`fonts-noto-cjk` 或拷贝思源黑体到 `~/.fonts` + `fc-cache -f`）。
  - 若系统 ffmpeg 不带 `h264_nvenc`，下载带 NVENC 的静态 ffmpeg 到 `/root/autodl-tmp/bin/`，并用 env `FFMPEG_BIN` 指向它（`media.ffmpeg()` 需支持读取 `FFMPEG_BIN`/`FFPROBE_BIN`）。
  - 预下载模型：SenseVoiceSmall、InsightFace `buffalo_l`、open_clip `ViT-B-32`、RapidOCR 中文模型。
- `deploy/start_all.sh`：用 `tmux` 或 `supervisord` 启动并守护：① ComfyUI（`:8188`）；② `server.py --port 8765 --comfy-url http://127.0.0.1:8188 --data-dir $STORY_DATA_DIR`。崩溃自动重启，日志写到 `$STORY_DATA_DIR/logs/`。
- `deploy/.env.cloud.example`：列出全部新增环境变量及默认值（见附录 A）。

### 1.3 本地访问与备份
- 改造 `cloud_multi_gpu.py`：增加 `--forward 8765` 选项，本地只做端口转发 `localhost:8765 → cloud:8765`，用浏览器打开前端即可。
- **新增** `backend/scripts/sync_back.py`（本地运行，paramiko SFTP）：
  - 增量拉取（按 mtime+size 比较）`final_videos/`、`data/novels/*/` 下的资产（立绘/声纹/场景图/clips 成片）到本地 `D:\exports\story-rework-mirror\`。
  - SQLite 不直接拷贝 WAL 文件：先在云端执行 `sqlite3 catalog.db ".backup /tmp/catalog_snapshot.db"`（或 Python `sqlite3.Connection.backup`），再拉快照。
  - 支持 `--watch 600`（每 10 分钟同步一次）。
- **新增** `backend/scripts/push_assets.py`：首次迁移时把本地现有 `data/`、`sample/workflow.json` 推到云端。

**阶段 1 验收**：云端跑通第 1 章第 1 段（v6.8 原逻辑，不开新特性），产物与本地版本一致；ASS 中文字幕正常显示，不出现方块字；`sync_back.py` 能拉回成片。

---

## 阶段 2：资源分道调度器（核心）

### 2.1 新增 `backend/pipeline_scheduler.py`

```python
class Lane(str, Enum):
    GPU = 'gpu'   # ComfyUI 任务：Z-Image 生图 / 关键帧 / H3 出片
    CPU = 'cpu'   # 质检、抽帧、母带、合片、抠图拼贴
    API = 'api'   # DeepSeek 分镜/归因、Edge-TTS

@dataclass
class Task:
    id: str                    # 稳定 ID，例如 f"{novel}:{ch}:{p}:{shot}:{kind}:{attempt}"
    kind: str                  # 'storyboard'|'assets'|'keyframe'|'render'|'qa'|'attribute'|'tail_frame'|'assemble'|'master'
    lane: Lane
    priority: tuple            # (chapter, passage, shot, -retry_boost)，值越小越先
    deps: list[str]
    payload: dict
    model_family: str = ''     # GPU 道用：'zimage' | 'h3'，用于批量合并以减少模型切换
    status: str = 'pending'    # pending|ready|running|done|failed|blocked_hitl
    attempts: int = 0

class PipelineScheduler:
    def __init__(self, connect, *, gpu_inflight, cpu_workers, api_workers): ...
    def submit(self, task: Task) -> None: ...
    def submit_many(self, tasks: list[Task]) -> None: ...
    def on_done(self, task_id, result) -> None: ...  # 解锁依赖、按需追加后续任务
    def wait(self, predicate, timeout=None): ...     # 基于 Condition，替代 sleep 轮询
    def snapshot(self) -> dict: ...                  # 各道队列深度、运行中任务（给前端/监控用）
```

实现要点：
- **持久化**：在 catalog 的 SQLite（WAL）里新建表 `pipeline_tasks(id PK, kind, lane, priority_json, deps_json, payload_json, model_family, status, attempts, updated_at)`。进程重启时把 `running` 改回 `ready` 后继续调度。真正的去重仍依赖现有 `GenerationLedger`（重复提交同一个 render 会命中缓存或从 ComfyUI history 恢复）。
- **GPU 道**：每个健康 ComfyUI 节点开 `GPU_INFLIGHT`（默认 **2**）个工作线程。这样 ComfyUI 服务端队列里始终“1 个在跑 + 1 个排队”，上传、下载、轮询的间隙 GPU 不再空闲。取任务时：在优先级最高的若干个就绪任务中，**优先选与上一个任务 `model_family` 相同的**（同为 zimage 或同为 h3），减少模型来回加载；但同一个任务被跳过超过 `GPU_BATCH_MAX_SKIP`（默认 3）次后必须执行，防止饿死。
- **CPU 道**：`ProcessPoolExecutor(max_workers=CPU_WORKERS)`，默认 `max(2, nproc - 2)`。用 `initializer` 在每个进程里预热 QA 模型，并设置 `OMP_NUM_THREADS = max(1, nproc // CPU_WORKERS)` 防止线程超订。ffmpeg 任务加 `-threads` 参数，取值同上。
- **API 道**：`ThreadPoolExecutor(API_WORKERS=4)`。DeepSeek 调用带指数退避重试。
- 任务失败：可重试错误（网络、ComfyUI 暂时不可达）自动重排，最多 `TASK_MAX_ATTEMPTS=3` 次；不可重试错误标记 `failed`，**只阻塞依赖它的任务**，不影响其他段落。

### 2.2 把 `_run_shot_chain` 拆成单镜状态机
用调度器任务替代 `PassageJobs._run_shot_chain()` 里的同步循环（**保留原函数**，当 `SCHEDULER_ENABLED=0` 时走旧路径）：

```mermaid
flowchart LR
  K["keyframe<br/>(GPU, 可选)"] --> R["render<br/>(GPU)"]
  R --> Q["qa<br/>(CPU)"]
  Q -- 通过 --> T["tail_frame<br/>(CPU)"]
  Q -- 不过, attempt 1 --> R2["render 换 seed<br/>(GPU, 提高优先级)"]
  Q -- 不过, attempt 2 --> A["attribute<br/>(API: DeepSeek 改写)"] --> R3["render<br/>(GPU)"]
  Q -- 超过上限 --> H["blocked_hitl"]
  T --> M["passage assemble/master<br/>(CPU, 等本段所有镜)"]
```

- **依赖规则**：沿用 `_dependency_chains()` 的判断逻辑（L656-668）。对 `transition == 'continue'` 的镜头，镜 n 的 `render` 依赖镜 n-1 的 `tail_frame`，而 `tail_frame` 只在 **QA 通过之后**才生成，以保证接续帧来自最终版本。其他镜头之间没有依赖，可以交错执行。**这就是 GPU 不再等 QA 的关键**：镜 n 在做 QA 时，镜 n+1 已经在渲染。
- **重拍策略调整**：第 1 次重拍只换 seed、不改提示词（台词错误大多是随机性导致的）；第 2 次才调用 `critic_qa.diagnose_and_rewrite()` 改写。用 `RETRY_RESEED_FIRST=1` 开关控制。
- **HITL**：单镜进入 `blocked_hitl` 只阻塞本段的 assemble，**不阻塞其他段落和章节**。`approve_hitl()` 调用后把该镜标记为 done，并触发本段 assemble。
- 角色锚点和声纹缓存（L576-581 的 `_maybe_cache_character_anchor` / `cache_voice_ref_from_video`）改为在 **QA 通过后**执行（目前是渲染后立即执行，可能把不合格的镜头缓存成锚点），并且仍需持有 `self.lock`。
- `PassageJobs.status()` 改为由任务表汇总计算，返回结构保持不变（`completed/total/message/status`）。

### 2.3 段落和章节级预取
改造 `ChapterAutomator._run()`：
- 启动整章时**一次性**把所有段落的 `storyboard` 任务提交到 API 道，依赖关系为“段 k 的 storyboard 依赖段 k-1 的 storyboard”（保留上下文连续性），但**不依赖段 k-1 的渲染**。这样第 1 段在渲染时，第 2、3 段的分镜已经在写。
- 每段分镜完成后，立即提交该段的 `assets` 任务（GPU 道、zimage 类）和各镜的 `keyframe/render` 任务。
- 删除 `time.sleep(2.5)` 轮询，改用 `scheduler.wait(...)`；前端进度仍通过 `self._update()` 更新。
- 新增 `ChapterAutomator.start_many(novel_id, chapters: list[int])`：一次排入多个章节（用于 E02 = 第 4–6 章），由全局优先级保证章节按顺序推进，同时填满 GPU 的空闲时间。
- `ensure_v5_assets()` 拆成“计算缺失资产清单”（纯函数）和“为每个资产提交一个 GPU 任务”两部分；渲染任务依赖它所需要的资产任务。

### 2.4 测试（新增 `backend/tests/test_scheduler.py`）
- 用假的 ComfyUI（直接 sleep 模拟 GPU 耗时）和假的 QA（模拟 CPU 耗时）运行 8 个镜头（其中 2 段 continue 链），断言：
  - continue 链内的渲染顺序正确，且使用的是 QA 通过后的尾帧；
  - 总耗时明显小于 Σ(GPU)+Σ(CPU)（并行生效）；
  - 模拟进程崩溃后重启，任务能恢复且不会重复渲染（ledger 命中）；
  - 某镜 HITL 时，其他段落能够继续完成。

---

## 阶段 3：资源监控（量化“吃满”，答辩展示用）

- **新增** `backend/resource_monitor.py`：后台线程每 2 秒采样一次。GPU 用 `nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv,noheader,nounits`，CPU 用 `psutil.cpu_percent(percpu=False)`；再加上调度器 `snapshot()` 里各道的队列深度和运行数。保留最近 2 小时的环形缓冲，同时追加写入 `logs/utilization.jsonl`。
- `server.py` 新增接口 `GET /api/system/utilization?since=<ts>`。
- 前端 Console 新增“算力利用率”面板：GPU%、CPU%、三条道的队列深度折线图，以及每章的平均利用率。
- **验收**：完整跑一章，输出 v6.8 串行模式（`SCHEDULER_ENABLED=0`）与 v7 的利用率、总耗时对比表，写入 `docs/v7_benchmark.md`。

---

## 阶段 4：Critic QA 升级（全部 CPU）

文件：`critic_qa.py`。

1. **设备开关**：读取 `QA_DEVICE`（默认 `cpu`）。InsightFace 用 `providers=['CPUExecutionProvider']`，open_clip 和 funasr 使用 `device='cpu'`。
2. **ASR 优先级**：`SenseVoiceSmall`（`funasr.AutoModel(model='iic/SenseVoiceSmall', device='cpu')`）→ 现有 `paraformer-zh`（L417-429）→ 现有 Faster-Whisper（L482-494）。在 `engine_capabilities()` 中如实报告当前生效的引擎。
3. **新增 CER 指标**：在 `check_asr_completeness()` 中，除了现有的 `_char_recall`（LCS）之外，再计算编辑距离 CER。比较前先做文本规范化：阿拉伯数字转汉字、全角半角统一、去标点（复用 `_clean_cn_chars`）。判定条件改为 `CER ≤ QA_CER_MAX`（默认 `0.10`）**且**无尾音截断；recall 保留用于展示。
4. **新增维度 6：`check_text_overlay(video_path)`**：
   - 每 0.5 秒抽 1 帧，用 RapidOCR **全帧**检测（不只检测底部）；
   - 命中条件：置信度 ≥ `QA_OCR_CONF`（默认 0.6）且包含 ≥ 2 个 CJK 字符，并且在**连续 2 个采样点**中都出现（过滤掉偶发误检）；
   - 返回 `{passed, hits:[{t, box, text, conf}], coverage}`；
   - 接入 `inspect_shot()`、`DEFAULT_THRESHOLDS`、`engine_capabilities()`、前端 QA 仪表盘（新增“字幕污染”列），并接入 `_rule_attribution()`（处理动作：先换 seed 重拍；若开启阶段 5，则改为 `subtitle_repair`）。
5. **动态幅度改为区间判定**：`QA_MOTION_MIN`（现有）+ 新增 `QA_MOTION_MAX`（默认 `None` 表示不启用）。超过上限视为画面崩坏或抖动。
6. 新增测试：构造一个带硬字幕的合成视频（ffmpeg `drawtext`）和一个干净视频，断言 `check_text_overlay` 能正确区分；CER 规范化单测（如“3体”对“三体”）。

---

## 阶段 5（可选）：局部去字幕修复

- **新增** `backend/subtitle_repair.py`：封装 `YaoFANGUK/video-subtitle-remover` 的 CLI（STTN 模式），输入为 OCR 命中的 box 并集（向外扩 8px），只处理命中的时间段，输出新视频后**再跑一遍 `check_text_overlay` 复检**。
- 作为 GPU 道的轻量任务执行（`model_family='repair'`），开关 `SUBTITLE_REPAIR=0`（默认关闭，先完成阶段 4 再开启）。
- 修复失败或复检不过时，回退为“换 seed 重拍”。

---

## 阶段 6：关键帧优先（只用现有 Z-Image + H3，全在云端）

开关 `KEYFRAME_FIRST=0`（默认关闭，在第 1 章 A/B 测试通过后再默认开启）。

1. **拼贴（CPU 道，云端）**：新增 `backend/keyframe.py`：
   - `cutout_portrait(png) -> RGBA`：立绘是纯灰底，用 numpy 做灰色色键 + 形态学去毛边；如果阶段 0 探测到 ComfyUI 有 RMBG/BiRefNet 节点，可改走 GPU 道抠图（开关 `KEYFRAME_MATTING=chroma|comfy`）。
   - `compose(scene_png, cutout, placement) -> PNG`：placement 来自分镜新字段 `placement: {x: 0~1, scale: "close"|"medium"|"wide", facing: "left"|"right"}`，缺省值为 `{x:0.5, scale:"medium", facing:"right"}`。输出尺寸 1344×768，与 H3 画布完全一致（H3 的 I2V 会拉伸首帧，因此必须预先对齐尺寸）。
2. **融合（GPU 道，zimage 类）**：`media.make_zimage_img2img_workflow(image, prompt, denoise)`。在现有 `make_zimage_workflow()`（L148）的基础上，把 EmptyLatent 换成 `LoadImage → VAEEncode`，KSampler 的 `denoise` 默认取 `KEYFRAME_DENOISE=0.35`。
3. **关键帧闸门（CPU 道）**：对关键帧跑人脸相似度（对比立绘）+ OCR + 场景相似度。不通过则调整 seed/denoise 重新生成，最多 2 次，仍不通过就回退到 v6.8 的双参考图模式。
4. **出片方式**（修改 `PassageJobs.first_frame()` L877-920 与 `render_shot()`）：
   - 对白镜（需要锁定声纹）：仍走 `ref2v`，`ref_image_1 = 关键帧`、`ref_image_2 = 原立绘`、`ref_audio_1 = 声纹`；提示词的 `subject_definitions` 改写为：“`<Picture 1>` is the exact opening composition: keep camera angle, background and character placement unchanged; `<Picture 2>` is the identity reference for `<Subject 1>`”。
   - 无台词镜：走 `i2v`，`first_frame = 关键帧`（像素级锁定场景）。
   - 如果阶段 0 探测到 H3 的 Guide 类节点，就在 ref2v 中额外把关键帧锚定在 `frame_idx=0`（开关 `H3_FIRST_FRAME_GUIDE=1`）。
5. **机位母版缓存**：以 `(sceneId, characterId, scale, facing)` 为键，把通过闸门的关键帧缓存到 `data/novels/<id>/keyframes/`，跨镜、跨章复用。
6. **A/B 验收**：在第 1 章选 10 个对白镜，分别用 v6.8 和 v7 渲染，对比场景相似度、人脸相似度、CER、OCR 命中率，结果写入 `docs/v7_benchmark.md`。

---

## 阶段 7：母带自动接入 + NVENC

1. **编码器统一**：新增 `media.video_encoder_args(quality='final'|'preview')`：
   - 检测到 `h264_nvenc` 时返回 `['-c:v','h264_nvenc','-preset','p5','-rc','vbr','-cq','20','-b:v','0']`；
   - 否则返回 `['-c:v','libx264','-preset','veryfast','-crf','18']`。
   - 替换以下位置的硬编码编码参数：`mastering.py` L370/L446/L453/L531/L571、`media.py` L617、`passage_video.py` L29。NVENC 使用独立的编码芯片，基本不占用 H3 的 CUDA 算力，可以把 CPU 让给 QA。
2. **母带接入主流程**：在 `PassageJobs.process()`（L812-818）和 `maybe_assemble_chapter()`（L227）中，当 `MASTERING_ENABLED=1`（默认 **1**）时改为调用 `mastering.master_shots_to_video(...)`；出现异常时回退到旧的 `assemble_shots()`，并在 job message 中注明。母带的 telemetry（节省时长、响度收敛情况）写入 QA 报告，供前端展示。
3. **剧场版合集接口**：`POST /api/novels/{id}/episodes`，请求体 `{"chapters":[4,5,6], "title":"E02"}`，作为 CPU 道任务调用 `mastering.merge_chapters_to_episode()`；`GET` 返回进度和下载地址。前端加一个“一键导出剧场版合集”按钮。
4. **L-cut / J-cut（可选，`LCUT_ENABLED=0`）**：在 `master_shots_to_video()` 中，对“对白镜 → 反应镜/插入镜”的相邻镜头对，让对白音轨向后延伸到下一镜（最多 1.5 秒），下一镜自带的环境音按比例压低。

---

## 阶段 8：分镜与提示词规则加固

文件：`storyboard.py`、`media.py`。

1. **台词密度**：单镜台词上限从 46 字改为 `DIALOGUE_MAX_CHARS=28`，超出时按标点拆成多镜（同一角色，中间可插入反应镜）。镜头时长 = `ceil_to_valid_length(字数 / 4.2 + 1.2 秒)`，合法帧数需满足 H3 的帧数约束（请先读取 `sample/workflow.json` 中 duration 和 length 的换算方式，再实现 snap 函数），并限制在 5–15 秒之间。
2. **台词忠实度校验**：DeepSeek 输出的每条 `dialogue` 必须是原文去标点后的子串（允许删减，不允许改写）。校验失败的镜头回填原文对应句子；找不到时标记 warning。
3. **动作多样性**：分镜 schema 新增 `action`（具体动作动词 + 道具）和 `camera`（push_in/pull_out/pan/track/static）两个字段；确定性校验要求相邻两镜的 `action`、`camera`、景别不能完全相同，且每段至少包含 1 个非对白的反应镜或插入镜。不满足时让 DeepSeek 带着具体违规项重写（最多 1 次），仍不满足就由规则强制修正 camera。
4. **Bug 修复**：`media.py` L548 的 `retention_analysis` 写死了 `glasses`，改为根据 `char_info` 动态生成（只有角色外观描述里包含眼镜时才写）。
5. **去掉文字类触发词**：删除 `storyboard.py` L147 规则和 `media.py` `_ensure_no_text_rule()` 中的 `zero typography`，只保留 `clean raw photographic cinema frame, unobstructed lower frame` 这类纯画面描述。
6. 新增单测：28 字拆镜、时长 snap、台词子串校验、相邻镜去重、glasses 动态生成。

---

## 附录 A：新增环境变量一览

| 变量 | 默认 | 说明 |
|---|---|---|
| `STORY_DATA_DIR` | `backend/data` | 云端指向持久化盘 |
| `FFMPEG_BIN` / `FFPROBE_BIN` | `ffmpeg` / `ffprobe` | 带 NVENC 的 ffmpeg |
| `CJK_FONT_PATH` / `CJK_FONT_NAME` | 自动探测 | 字幕和片头卡字体 |
| `SCHEDULER_ENABLED` | `1` | `0` 回退到 v6.8 串行流程 |
| `GPU_INFLIGHT` | `2` | 每个 ComfyUI 节点的在途任务数 |
| `GPU_BATCH_MAX_SKIP` | `3` | 同类模型批处理的防饿死阈值 |
| `CPU_WORKERS` | `nproc-2` | CPU 道进程数 |
| `API_WORKERS` | `4` | API 道线程数 |
| `TASK_MAX_ATTEMPTS` | `3` | 可重试错误的最大重试次数 |
| `QA_DEVICE` | `cpu` | QA 模型设备 |
| `QA_CER_MAX` | `0.10` | 台词字错率上限 |
| `QA_OCR_CONF` | `0.6` | 字幕检测置信度 |
| `QA_MOTION_MAX` | 空 | 动态幅度上限 |
| `RETRY_RESEED_FIRST` | `1` | 第一次重拍只换 seed |
| `SUBTITLE_REPAIR` | `0` | 局部去字幕 |
| `KEYFRAME_FIRST` | `0` | 关键帧优先 |
| `KEYFRAME_DENOISE` | `0.35` | 融合重绘强度 |
| `KEYFRAME_MATTING` | `chroma` | 抠图方式 |
| `H3_FIRST_FRAME_GUIDE` | `0` | 需要阶段 0 确认节点存在 |
| `MASTERING_ENABLED` | `1` | 主流程自动母带 |
| `LCUT_ENABLED` | `0` | 对白音轨跨镜延伸 |
| `DIALOGUE_MAX_CHARS` | `28` | 单镜台词上限 |

## 附录 B：执行顺序与里程碑

| 顺序 | 阶段 | 里程碑 / 验收 |
|---|---|---|
| 1 | 阶段 0 | 生成 `cloud_probe_report.json` |
| 2 | 阶段 1 | 云端跑通 v6.8 单段，字幕字体正常，回传可用 |
| 3 | 阶段 2 + 3 | 整章 GPU 利用率 ≥ 85%，出具 v6.8 与 v7 耗时对比 |
| 4 | 阶段 4 + 8 | OCR 和 CER 上线，仪表盘新增字幕污染、CER 两列 |
| 5 | 阶段 7 | 母带自动接入，E02（第 4–6 章）一键导出 |
| 6 | 阶段 6 | 关键帧优先 A/B 报告，达标后默认开启 |
| 7 | 阶段 5 | 局部去字幕（可选） |

> 每完成一个阶段：运行全部单测 → 在云端用第 1 章第 1 段做冒烟测试 → 更新 `docs/v7_benchmark.md` → 再进入下一阶段。
