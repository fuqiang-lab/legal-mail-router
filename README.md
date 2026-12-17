<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="Legal Mail Router 邮件智能分析转发系统：自动收件、按文书类型审核、规则路由，把每份法律文书送到对应处理人。">
</p>

**Legal Mail Router** 面向律所的收件与审核场景：定时收取指定邮箱的新邮件，把附件整理成一份份文书，按文书类型调用专属审核流程，再将原邮件、审核结论和可选修订稿转给对应处理人。

<p align="center">
  <img src="./assets/readme/ui-dashboard.png" width="100%" alt="Legal Mail Router 仪表盘：今日处理邮件、成功转发、失败、跳过、监控邮箱数量，以及最近处理记录列表。">
</p>

<p align="center"><sub>实际界面截图。为保护隐私，截图使用隔离环境中的合成演示数据。</sub></p>

从仪表盘可以看到今日处理量、成功／失败／跳过数量和最近流转记录；点开任一记录，可查看文书类型、紧急程度、案件摘要、审核解读、关键日期、案号与转发去向。

## 它和普通邮件转发有什么不同

- **先分文书，再分邮件。** 合同正文、附件表格、签章页可能是同一份文书。开启附件分组后，先按文书归类附件，再逐组识别、审核；一封邮件里若有多份不同文书，各类型规则会按全部成功识别出的类型匹配。
- **每个类型有自己的审核方法。** 文书类型由 `分析提示词/<类型>.md` 定义，而不是写死在代码里。合同、起诉状、判决书、政府信息公开申请等各有自己的审核要点与输出能力，修改提示词即改变审核行为。
- **法条引用有来源。** 可选接入北大法宝等 MCP 检索服务，以及服务器上的本地法律库。需要引用具体法条时先取原文；报告和修订稿中的《法规》第 X 条还会做本地比对，未收录的引用就地标注「待人工核验」。
- **产出不止一封转发邮件。** 除结构化审核摘要外，还可生成《AI分析报告.docx》、保留原文格式的 `修改版文书.docx`，以及按模板填充的 `审查意见.docx`。

## 一封邮件的处理路径

系统先收取并整理邮件（提取正文、图片与 OCR，可选按文书分组），识别每份文书的类型，再嵌入该类型的专属提示词审核，最后按规则分办。五个阶段与关键分支如下：

<p align="center">
  <img src="./assets/readme/workflow.svg" width="100%" alt="处理流程示意：收件、整理、识别、审核、分办五个阶段，以及低置信度跳过、规则并集去重、默认邮箱兜底和识别失败时的处理方式。">
</p>

路由规则按以下顺序生效：

- **低置信度过滤**：路由所用结果的置信度低于 30%，且类型为「非法律文书」或「其他法律文书」时，标记为已跳过，不转发。
- **规则取并集**：每条规则只使用一种匹配方式——按监控邮箱，或按文书类型。两种方式的生效规则一起匹配；`account_ids` 可把任一规则限定在指定监控邮箱。所有命中规则的目标合并后去重，同一目标邮箱只转发一次。
- **默认邮箱兜底**：只有所有规则都未命中时，才转发到默认邮箱；未配置默认邮箱则记为失败。类型规则未命中、但账号规则命中时，仍会正常转发。
- **识别失败不当成兜底类型**：识别失败的分组不会以「其他法律文书」的名义参与路由。多份文书中仅部分分组失败时，按成功分组继续路由，失败组内容随邮件转发并标注人工复核；全部分组失败才整封记为失败，不会兜底转发。
- **发件服务器容错**：优先使用收件邮箱推断出的 SMTP，失败时回退系统默认 SMTP；发送失败会自动重试，Web 后台可对失败记录手动重发，并跳过已成功送达的目标。

## 输出：从结论到可编辑文书

<p align="center">
  <img src="./assets/readme/ui-analysis-report.png" width="856" alt="实际界面中的 AI 分析结果卡片：文书类型为合同协议，包含案情摘要、法律要点、关键信息、风险提示、处理建议、关键日期与置信度；内容为合成演示数据。">
</p>

- **邮件正文（始终生成）**：包含文书类型、紧急程度、案件摘要、涉及方、关键日期、案号、置信度、AI 审核解读及原邮件信息。
- **`AI分析报告.docx`**：把输出方式切为附件时生成；邮件正文改为精简摘要，完整解读见附件。
- **`修改版文书.docx`**：开启修改版文书生成，且该类型声明 `caps: 修订` 时生成。默认以可编辑的 `.docx`／`.doc` 原文为底版，写入 Word 原生修订标记，保留页面设置、字体、页眉页脚、表格与图片，可在 Word 中逐条接受或拒绝。
- **`审查意见.docx`**：开启审查意见模板、该类型声明 `caps: 审查`，且存在同名 `.docx` 模板时生成。只替换模板占位符与落款日期，不改写固定措辞与版式；取值来自送审文书正文，不使用邮件主题或附件名。仓库已提供 `合同协议`、`信访件`、`政府信息公开` 三套模板。

原生修订不可用时（关闭原生模式、原文为 PDF／扫描件、注入失败或兜底自检判定对齐失败），会回退为颜色标记版：蓝＝新增，红＝修改，红＋删除线＝建议删除，此模式不保留原文格式。`.doc` 原文转 `.docx` 依赖 LibreOffice；缺少时同样回退，不阻断邮件流转。修改版文书与审查意见均需在系统设置中主动开启，默认关闭。

## 快速开始

环境要求：Python 3.10–3.14，以及可用的 OpenAI 兼容 LLM 接口、IMAP 邮箱和 SMTP。

```bash
git clone https://github.com/fuqiang-lab/legal-mail-router.git
cd legal-mail-router

python -m venv .venv
source .venv/bin/activate        # Windows PowerShell：.venv\Scripts\Activate.ps1
pip install -e .

python run.py check
python run.py                    # 无图形界面的服务器可加 --no-browser
```

访问 `http://localhost:8020`。首次启动会在终端打印一次随机生成的管理员用户名与初始密码，登录后请立即修改。健康检查：`GET /health`。

### Docker Compose

```bash
# Linux 首次运行前，确保挂载的 data/ 对容器内 uid 10001 可写
mkdir -p data && sudo chown -R 10001:10001 data
docker compose up -d --build

# 首次启动后查看初始管理员密码
docker logs legal-mail-router | grep 初始管理员密码
```

容器默认监听 `8020`，以非 root 用户（uid 10001）运行。本地法律库可选：把含 `_index.json` 与法规 `.md` 的目录放到 compose 的默认宿主路径 `../LawData/lawdb`，或用 `LDR_LAW_MD_HOST_DIR` 指定其他路径；它会被只读挂载到容器内 `/app/lawdb`，缺失时仅关闭法条核验，不影响收件与分析主流程。镜像默认使用清华 APT／PyPI 镜像，可用 `--build-arg APT_MIRROR=...` 与 `--build-arg PIP_INDEX_URL=...` 覆盖。

## 首次配置

1. **LLM 配置**：添加 OpenAI 兼容接口的地址、密钥与模型名，支持文本模型与多模态模型。可分别指定分组模型、类型识别模型、文书解读审核模型；未指定时自动回退到可用的默认模型。
2. **邮箱配置**：添加要监控的邮箱与 IMAP 授权码，设置检查间隔、发件人白／黑名单。支持 163、Gmail、QQ 与标准 IMAP；163 走专用 SSL 兼容实现。
3. **路由规则**：为每个目标添加规则，选择「按邮箱」或「按文书类型」，填写一个或多个目标邮箱，并可用监控邮箱范围限定生效账户。需要兜底时，在路由页配置默认转发邮箱。
4. **可选能力**：按需配置 OCR（PaddleOCR／OpenAI Vision／自定义服务）、附件分组、修改版文书、审查意见模板、MCP 法律检索与本地法律库。MCP 配置已预填北大法宝 9 个服务地址，把 `__PKULAW_TOKEN__` 替换为真实 Token、启用并测试工具列表即可。
5. **开始运行**：在仪表盘点击「手动执行」，或等待定时任务。处理进度、失败原因、AI 结论和附件均可在处理日志中查看。

## 扩展文书类型

在 `分析提示词/` 新增一个 `<类型>.md` 就是新增一个文书类型：文件名即类型名，类型识别候选清单、路由规则的文书类型选项、专属审核流程都由它驱动，新增或修改无需重启。删除某个类型后，已有路由规则里的旧类型字符串不会自动清理，需要手动移除。当前随附 14 份类型提示词，运行时候选清单还固定包含「非法律文书」控制值。

提示词文件头部用 `caps:` 声明该类型允许的输出：

```markdown
---
caps: 修订, 审查
---
### 某类文书专属分析流程
...
```

- `修订`：允许生成修改版文书；提示词须在 `revised_document` 中输出修订后的正文与增删改标记。
- `审查`：允许按同名模板生成审查意见，仍要求总开关已开启且模板存在。
- `合同`：该类型使用合同类模板字段（甲乙方、合同名称、内容概要、价款）；否则使用机关名称、文书标题及文号字段。

审查意见模板路径固定为 `templates/<文书类型>审核意见模板.docx`，类型名须逐字一致。无 `caps:` 头部即保守处理：不生成修改版与审查意见；未识别的能力词会被忽略并在日志中警告。主模板位于 `LLM提示词模板.md`，三个阶段的提示词也可在 LLM 配置页分别覆盖。

## 运维与边界

### 常用命令

- `python run.py` 或 `python run.py start --daemon`：前台启动／后台启动；默认端口 8020，前台可用 `--port` 覆盖。
- `python run.py stop`、`restart`、`status`：停止／重启／查看后台服务状态。
- `python run.py check`：检查 Python 依赖、数据库、antiword、LibreOffice 与数据目录。
- `python run.py test`：运行测试套件。
- `python run.py db-init`：仅初始化或迁移数据库。

`./start.sh` 提供 `start|stop|restart|status|logs|install|test` 的 Shell 快捷入口。

### 环境变量

- `PORT`（默认 `8020`）：服务端口；Docker 镜像与 Compose 端口映射跟随该值。
- `TZ`（镜像内默认 `Asia/Shanghai`）：时区，建议 `Asia/Shanghai`。
- `FORCE_HTTPS`（默认 `false`）：置于 HTTPS 反向代理之后时设为 `true`，仅对会话 Cookie 启用 `Secure`；应用本身不终止 TLS。
- `TRUSTED_PROXY`（默认未启用）：设为 `1` 后才信任 `X-Forwarded-For`／`X-Real-IP`，用于反向代理后的登录限流识别真实客户端。
- `LDR_LAW_MD_DIR`（默认 `<项目>/lawdb`，Compose 为 `/app/lawdb`）：本地法律库根目录；也可在系统设置页单独覆盖。目录无效时自动关闭法条核验。
- `LDR_LAW_MD_HOST_DIR`（Compose 默认 `../LawData/lawdb`）：仅 Compose 使用的宿主侧法律库路径，只读挂载进容器。

### 数据、安全与已知边界

- **数据都在 `data/`**：`legal_mail.db`、`attachments/`、加密密钥 `.encryption_key` 与持久化会话密钥 `.session_secret`。迁移或备份请复制整个 `data/`；丢失 `.encryption_key` 将无法解密已保存的邮箱密码与 API Key。该目录、`docs/` 与日志已由 `.gitignore` 排除，请勿提交。
- **安全基线**：凭据使用 Fernet 加密，管理员密码用 PBKDF2-SHA256 哈希，状态变更操作做 CSRF 校验，同一 IP 15 分钟内最多 5 次失败登录，会话密钥可跨重启保持有效。反向代理与 TLS 需自行配置正确。
- **人工复核不可省**：AI 给出的摘要、风险分级、期限计算、修订稿与法条引用都是初步审核辅助，不构成法律意见；发送或签署前必须由执业律师核对原文与现行法。法条核验只覆盖已配置的数据源和可识别的「《法规》第 X 条」引用，未标注不等于一定正确。
- **外部依赖降级**：MCP、本地法律库、OCR 或 LibreOffice 不可用时，仅相应能力降级或关闭，邮件主流程继续；`.rar`／`.7z` 附件解压需系统安装 `7z`／`unar`（Docker 镜像已内置），内置支持 `.zip`、`.tar`、`.gz`、`.bz2`、`.xz`。压缩包只把解压结果送入分析链路，落盘与转发的仍是原始附件。
- **运行细节**：数据库升级自动迁移；每日运行报告、日志保留天数、目标汇总邮件、配置导出／导入、网页重启与可选的 git 自动更新可在后台设置。Token 预算会按模型上下文窗口自动推导正文与附件的文本上限，提示词模板不参与裁剪。

### 排障速查

- **LLM 输出被截断或 JSON 无法解析**：确认对应模型配置的 `max_tokens` 足够（合同等长文书建议至少 4096）。系统会尝试修复换行、尾逗号并提取 JSON，但已截断的响应无法恢复。
- **`.rar`／`.7z` 解压失败**：在容器内执行 `docker exec legal-mail-router sh -c "which 7z unar"`；RAR5 由 `unar` 处理，缺少工具时重建镜像即可补齐。
- **本地法律库不可用**：依次核对 `LDR_LAW_MD_HOST_DIR` 路径、Compose 挂载、容器内 `/app/lawdb/_index.json`，以及宿主目录对 uid 10001 可读；SELinux 主机把挂载从 `:ro` 改为 `:ro,z`。

### 技术栈与目录

FastAPI · Uvicorn · SQLAlchemy（SQLite WAL）· Jinja2 · APScheduler · httpx · python-docx · PyMuPDF · openpyxl · cryptography。

```text
legal-mail-router/
├── app/
│   ├── main.py / auth.py / csrf.py / settings.py / models.py / database.py
│   ├── routes/                 # 仪表盘、配置、日志、备份、自动更新
│   └── services/               # 邮件收取、LLM 分析、路由调度、转发、OCR、MCP、法律库、修订生成
├── 分析提示词/<类型>.md        # 文书类型即文件名；头部 caps 声明能力
├── LLM提示词模板.md             # 审核主模板
├── templates/                  # Jinja2 页面 + 审查意见模板 .docx
├── static/                     # 样式与图标
├── tests/                      # pytest 测试
├── assets/readme/              # 本 README 的 SVG 与界面截图
├── run.py / start.sh / Dockerfile / docker-compose.yml / pyproject.toml
```

## License

MIT
