# 镜序 · 小说工作台

这是一套本地 Vue 3 + Vite / Python 工程。示例项目使用《破壁三体》第 1 章已经生成的八个镜头。

## 快速打开

安装 Python 3.10 或更高版本和 FFmpeg，确保 `python`、`ffmpeg`、`ffprobe` 均在 PATH 中。建议系统装有微软雅黑或 Noto Sans CJK 等中文字体。

### 1. 零依赖演示模式（仅需 Python 标准库 + FFmpeg）

直接从本目录执行（无需安装 `numpy`/`cv2` 等重依赖即可启动并浏览示例工作台）：

```powershell
python backend/server.py
```

打开 http://127.0.0.1:8765/。从小说库进入《破壁三体》，再打开「第一章开场」即可进入片段工作台。随包提供编译好的 Vue 前端和示例镜头，可跳过 npm。

### 2. 完整生产依赖（多维 QA / 广播级母带 / PDF 解析 / Edge-TTS）

```powershell
python -m pip install -r backend/requirements.txt
```

如需运行云端完整 CPU 感知质检（InsightFace ArcFace / Faster-Whisper / RapidOCR），请参阅 `deploy/requirements-cloud.txt` 与 `deploy/cloud_setup.sh`。

### 3. 冒烟测试与单元测试

```powershell
# 零依赖冒烟测试（验证 import server、启动服务并访问 /api/novels）
python -m unittest backend/tests/test_smoke.py -v

# 全量后端单元测试（安装 backend/requirements.txt 后）
python -m unittest discover -s backend/tests -v
```

### 安全提示

- 后端默认仅绑定本机回环地址 `127.0.0.1:8765` 且不内置多用户鉴权，面向本地单人工作台使用；如需通过反向代理或公网隧道暴露，**请务必在外层网关增加身份认证与访问控制**。
- 所有 API Key、SSH 密码及可选 MinIO 凭据均通过本地 `.env`（已被 `.gitignore` 忽略）或环境变量传入，切勿提交到仓库；配置模板见 `.env.example`。

## 修改 Vue 源码

保留 Python 后端运行，另开一个终端：

```powershell
cd frontend
npm ci
npm run dev
```

打开 Vite 打印的本地地址。修改完运行 `npm run build`，后端首页会使用编译结果。

## 单镜头返工

- **重新生成视频**：选择镜头，编辑画面提示词并提交。默认演示模式用该镜头的原画面重新裁切生成候选，不会提交云卡。演示结果用于验证界面操作。
- **修声音与字幕**：设定每句字幕相对于镜头的起止时间，选择使用源音轨或整段静音。FFmpeg 会输出一份真正的视频候选，有字幕时压到画面底部中央。
- **对比和采用**：候选完成后可以播放并下载 MP4。点击「采用候选」后更新工作台的当前版本。原片和候选都可留存，从版本记录恢复。
- **继续原任务**：失败后可用同一条记录继续。已提交的云端任务用原任务 ID 查询，明确失败的云端任务可以重新提交。上游画面变更时，受影响的下一镜会标记为需复查。
- 源片自带的画面文字会保留，静音会处理整段音轨。

## 拆章与分镜草稿

- TXT 和 Markdown 支持 UTF-8、GB18030 和带 BOM 的 UTF-16。按独立标题行识别「第一章」「第1章」「第01章」、Markdown 标题等。找不到章节标题时把正文保留为「全文」。
- 正文优先按段落或句末切成可单独预览的片段。原稿可以在小说详情重新下载。
- PDF 抽取可选中文字。首次使用 PDF 时可运行 `python -m pip install -r backend/requirements.txt`。扫描版请先 OCR，再导入得到的文本。
- 配置分镜模型后，工作台会根据选中正文、前后片段和上一片段的审核分镜建立上下文。模型返回画面提示词、台词和接镜方式，后端校验每条引文确实来自当前片段。未配置模型时，页面显示「规则起稿」。
- 选中文本片段后可关联已经导出的 MP4（最大 256 MB）。校验通过后，片段显示「✓ 已完成」，章节目录同步更新成片数量。

## 接上现有 ComfyUI

已有 SSH 通道且云机能运行随包附带的 H3 工作流时，用真实生成模式启动：

```powershell
python backend/server.py --comfy-url http://127.0.0.1:18188
```

镜头返工使用独立起镜、上一镜尾帧或角色参考图。点击「生成候选视频」提交该镜头。重生成的配音可能移动对白时间，采用候选后可在「修声音与字幕」里重新定时。

### 启用分镜模型

在启动后端的 PowerShell 窗口设置 STORY_MODEL 和 STORY_API_KEY。接入兼容服务时，设置 STORY_API_URL 为该服务完整的 Chat Completions 接口地址，提供方需要支持 JSON 模式。密钥通过环境变量传入。默认接口地址是 https://api.openai.com/v1/chat/completions。

在小说片段点击「用模型写分镜」，旧规则草稿可以点击「用模型重写并重新审核」。点击后会把当前片段和相邻上下文发给你配置的模型服务。

### 生成片段视频

审核分镜后点击「生成片段视频」。选择「沿用上一镜尾帧」时，会把上一镜最后的画面上传为下一镜首帧。片段第一镜可沿用上一片段成片的尾帧。选择「独立起镜」可以换场景或机位。

ComfyUI 按镜头顺序生成，FFmpeg 合成并关联 MP4，章节完成数随成片更新。生成失败可点「继续生成」，复用已下载镜头和已保存的云端任务编号。

## 文件存储

首页可以导入 TXT、Markdown 或 PDF 原稿，单个文件最大 25 MB。保存后，小说详情会显示文件名、大小及下载入口。原稿保存后自动拆章。在小说详情的「章节与文本片段」中点选章节，检查正文，再根据选中的文本片段生成分镜草稿。提示词和台词可以编辑，确认后点击「保存并标记已审核」。

Python 标准库负责 HTTP 和 SQLite，FFmpeg 处理视频。默认文件根目录是 `backend/data`，也可用 `--data-dir` 指定其他目录：

- `catalog.sqlite3` 保存小说、原稿元数据、章节正文、分镜草稿、审核状态与视频片段索引。
- `novels/<小说 ID>/source/` 保存原始文件。
- `novels/<小说 ID>/clips/<片段 ID>/assets/` 保存原始镜头、首帧素材与分镜。
- `novels/<小说 ID>/clips/<片段 ID>/jobs/` 保存返工版本、采用状态、任务和云端任务 ID。

首次启动会把示例素材和旧返工记录复制到上述目录。示例小说原稿会从项目外层的本地《破壁三体.txt》导入，也可用 `--sample-source` 指定。上传原稿不会连接云卡。开发服务器默认为 8765，请只启动一个写入同一数据目录的后端。
