# 飞书多角色 Agent 机器人

[![tests](https://github.com/Kalkula/feishu_robots/actions/workflows/tests.yml/badge.svg)](https://github.com/Kalkula/feishu_robots/actions/workflows/tests.yml)

> 版本：**v3.2.0**（版本号见 `VERSION`，更新记录见 [CHANGELOG.md](CHANGELOG.md)）

一个飞书**企业自建应用机器人**，在群聊/单聊里通过多个 **agent 角色分工**协同工作。当前角色体系锚定 **模拟后端 EDA 产品的产品工程师** 身份——懂模拟后端领域（版图/寄生/签核/PDK），但工作落点是 **EDA 工具产品本身**（竞品、需求、能力规划、精度与 runtime 指标、PDK 适配、客户反馈与硅后数据反哺），而非替用户做芯片设计。覆盖「市场竞品 → 产品规划 → 需求PRD → 版图工具 → 寄生后仿工具 → 签核工具 → PDK 适配 → 客户与 FA 联动 → 良率硅后数据 → UI/交互设计 → Demo 与原型研发 → 前后仿 Debug 根因定位」全链路，外加一个默认通用助理。每个角色有独立的 system prompt、独立的会话记忆，底层统一走 **OpenAI 兼容接口**。角色定义全部在 `config/roles.yaml`，可直接增删改。

## 一、它能做什么

| 能力 | 说明 |
|------|------|
| 多角色分工 | 12 个模拟后端 EDA 工具产品场景角色（v3 起每角色一个独立机器人），在 `config/roles.yaml` 里可任意增删改 |
| 角色切换 | 群里输入 `/layout 竞品的匹配辅助功能做到什么程度了` 或 `@机器人 签核 客户反馈的误报率怎么转成需求` |
| 帮助 / 重置 | `/help` 列出所有角色，`/reset` 清空你与该角色的会话记忆 |
| 多轮对话 | 同一人+同一群+同一角色，保留上下文（轮数与 TTL 可配） |
| 防打扰 | 群聊默认必须 @机器人 才响应（可关闭） |
| 云文档解读 | 消息里贴飞书文档 / 电子表格 / 多维表格 / 知识库链接，机器人先抓正文再基于文档回答 |
| 稳定性 | 长连接（无需公网 IP/Webhook）、事件去重、机器人消息忽略防死循环、线程池防阻塞 |

## 二、需要做的事（清单）

1. **飞书开放平台创建企业自建应用**，拿到 App ID / App Secret。
2. **给应用添加「机器人」能力**，开通必要权限。
3. **配置事件订阅**，选择「使用长连接接收事件」，订阅「接收消息 v2.0」事件。
4. **发布应用版本**（企业自建应用需发布后才会生效）。
5. 把机器人拉进群，本机填 `.env`、装依赖、启动。

## 三、飞书后台详细配置

### 1. 创建应用，拿到 App ID / App Secret（.env 必填前两项）

打开 [飞书开放平台](https://open.feishu.cn/app) → 用你的飞书账号登录 → 「企业自建应用」→「创建应用」，填应用名称（如「模拟后端 EDA 助手」）、描述，创建完成。

创建后进入应用详情，左侧「**凭证与基础信息**」页：
- **App ID**：`cli_` 开头，直接复制 → 填到 `.env` 的 `FEISHU_APP_ID`
- **App Secret**：点「查看」/「复制」→ 填到 `.env` 的 `FEISHU_APP_SECRET`（只显示一次，妥善保存）

`.env` 里各项凭证的来源对照：

| .env 项 | 去哪拿 | 是否必填 |
|---------|--------|----------|
| `FEISHU_APP_ID` | 开放平台 → 应用详情 → 凭证与基础信息 | 必填 |
| `FEISHU_APP_SECRET` | 同上，点「查看」复制 | 必填 |
| `FEISHU_BOT_OPEN_ID` | 无需手动填，程序启动时自动从飞书接口获取 | 可选 |
| `LLM_BASE_URL` | 模型服务商的接口地址，见 `.env.example` 注释 | 必填 |
| `LLM_API_KEY` | 模型服务商控制台创建的 API Key | 必填 |
| `LLM_MODEL` | 模型名，各机器人已按能力与成本预设（如 `qwen/qwen4-max`、`deepseek/deepseek-v4.1-flash-1017`、`gemini-4-neon`） | 必填 |

### 2. 添加机器人能力
左侧「添加应用能力」→ 添加「**机器人**」。

### 3. 开通权限
「权限管理」→ 开通以下权限（搜索关键词即可）：

- `im:message` —— 获取与发送单聊、群聊消息
- `im:message:send_as_bot` —— 以应用身份发消息
- `im:message.p2p_msg:readonly` —— 读取用户发给机器人的单聊消息
- `im:message.group_msg:readonly` —— 获取群聊消息（**群里 @机器人 必需**）
- `im:resource` —— 上传/下载图片与文件资源（**发文件、图片必需**）
- 云文档读取（可选）：`docx:document:readonly`、`docs:doc:readonly`、`sheets:spreadsheet:readonly`、`bitable:app:readonly`、`wiki:wiki:readonly`、`drive:drive:readonly`、`drive:export:readonly`
- 多个应用想一次性开通：用根目录的 `feishu_permissions.json` 在「权限管理 → 批量导入」上传，步骤见 [飞书批量导入权限指南.md](飞书批量导入权限指南.md)，导入后跑 `python3 tools/check_feishu_scopes.py` 校验
- 新增机器人实例：`bots/feishu_permissions.json` 是权限清单唯一来源，`python3 bots/init_bots.py` 会自动复制到每个 `bots/<角色>/`，建应用时直接导入该目录下的文件，说明见 [bots/权限配置说明.md](bots/权限配置说明.md)

### 4. 配置事件订阅
「事件订阅」→ 订阅方式选择「**使用长连接接收事件**」（这样无需公网地址与 Webhook 校验）。
然后「添加事件」→ 搜索「**接收消息 v2.0**」（`im.message.receive_v1`）并添加。

### 5. 发布版本
「应用发布」→ 创建版本并发布。企业自建应用通常需要管理员审核通过。

> 小提示：调试阶段可先在「测试企业 / 开发者小助手」里验证。

### 3.1 收发文件 / 图片

机器人可以把自己机器上的文件/图片发到会话里，也能读取用户发来的文件内容：

- 在飞书里发：`/send <绝对路径>`（别名 `/file`、`/image`、`/文件`、`/图片`），例如 `/send ~/Documents/报告.pdf`。
- 也可以直接对机器人说「把 xx 发我」，模型会在回复末尾输出 `[[附件: /绝对/路径]]`，程序自动上传并发送。
- 用户把文件/图片发给机器人时，机器人会下载到 `data/incoming/<消息ID>/`；文本类、docx、xlsx 会抽取内容交给模型（PDF 需要额外 `pip install pypdf`）。图片目前只能保存，模型看不到像素。

限制与配置（提示词协议在 `config/media.yaml`）：

| 项 | 说明 |
|---|---|
| 大小 | 图片 ≤10MB、其它文件 ≤30MB（飞书接口硬限制） |
| 可发目录 | 默认：项目目录、`~/Downloads`、`~/Desktop`、`~/Documents`、`/tmp`；用 `MEDIA_ALLOWED_DIRS` 覆盖（逗号分隔） |
| 关闭功能 | `MEDIA_ENABLED=off` |
| 上传权限 | 需要 `im:resource`（L2 获取与上传图片或文件资源），已包含在上面第 3 步 |

### 3.2 读云文档（文档 / 电子表格 / 多维表格 / 知识库）

消息里直接贴飞书文档链接，机器人会先抓正文再回答：

- 支持：`/docx/`（新版文档）、`/doc/`（旧版文档）、`/sheets/`（电子表格）、`/base/`（多维表格，可带 `?table=tblxxx` 只读指定表）、`/wiki/`（知识库，自动解引用到实际文档）、云空间文本类文件。
- 限制：单条消息最多读 3 个链接；电子表格最多 3 个 sheet、每个 200 行；拼接后超长会截断（默认 15000 字，`DOC_MAX_CHARS` 可调）。
- 权限：应用需要被授权访问对应文档（文档「分享」给应用，或租户内应用可见）；缺权限时回复里会提示飞书错误码（如 `99991672`）。
- 关闭：`.env` 里设 `DOC_READ_ENABLED=off` 即完全不抓取，仍按普通文本消息处理。

| 配置项 | 说明 |
|---|---|
| `DOC_READ_ENABLED` | 默认开启；`off` 关闭云文档读取 |
| `DOC_MAX_CHARS` | 拼接后的最大字符数，默认 15000（最小 1000） |

## 四、本地运行与部署

> **先决条件**：飞书后台配置已完成（见第三节）——应用已发布、机器人已进群、事件订阅选了「长连接」、权限已开通。
> 由于用的是**长连接（WebSocket）**，机器人会主动连向飞书，**无需公网 IP / 域名 / Webhook**，任何能上网的机器都能跑。

### 4.1 最快路径：本地直接跑（macOS / Linux）

```bash
cd feishu-multi-agent

# 1. 生成配置并填写凭证
cp .env.example .env
# 编辑 .env，填入 FEISHU_APP_ID / FEISHU_APP_SECRET / LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

# 2. 一键启动（脚本会自动建虚拟环境、装依赖、运行）
./run.sh
```

看到 `长连接已建立，等待飞书消息……` 即表示连接成功。此时在群里 @机器人 发消息测试。
调试时可把 `.env` 里的 `LOG_LEVEL` 改为 `DEBUG` 看详细日志；`Ctrl+C` 退出。

> Windows 用户：手动 `python3 -m venv .venv && .venv\Scripts\activate && pip install -r requirements.txt && python main.py`。

### 4.2 服务器常驻：systemd（Linux，崩溃自动拉起）

适合 7×24 运行的正式环境。以 Ubuntu 为例：

```bash
# 1. 把项目放到 /opt
sudo mkdir -p /opt/feishu-multi-agent
sudo cp -r feishu-multi-agent/. /opt/feishu-multi-agent/
cd /opt/feishu-multi-agent

# 2. 建虚拟环境并装依赖
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# 3. 配置 .env，并收紧权限（含密钥）
cp .env.example .env   # 编辑填入真实凭证
chmod 600 .env

# 4. 建日志目录
mkdir -p logs

# 5. 安装服务：先按实际情况改 service 文件里的 User / WorkingDirectory / Python 路径
sudo cp deploy/feishu-agent.service /etc/systemd/system/
sudo nano /etc/systemd/system/feishu-agent.service
sudo systemctl daemon-reload
sudo systemctl enable --now feishu-agent

# 6. 常用运维命令
sudo systemctl status feishu-agent          # 查看状态
sudo journalctl -u feishu-agent -f          # 实时日志
sudo tail -f /opt/feishu-multi-agent/logs/agent.log
sudo systemctl restart feishu-agent         # 改了 roles.yaml / .env 后重启生效
```

`Restart=always` 保证进程崩溃后 5 秒自动重启。

### 4.3 容器部署：Docker（跨平台，最省事）

本项目自带 `Dockerfile` 和 `docker-compose.yml`，`.env` 以 `env_file` 注入、不进镜像。

```bash
cd feishu-multi-agent
cp .env.example .env   # 填好凭证

# 构建并后台启动
docker compose up -d --build

# 查看状态 / 日志
docker compose ps
docker compose logs -f
docker compose restart   # 改配置后重启
docker compose down      # 停止并移除容器
```

`restart: unless-stopped` 保证容器异常退出自动重启；日志做了滚动限制（单文件 10MB，保留 3 份）。

### 4.4 部署方式怎么选

| 场景 | 推荐方式 | 说明 |
|------|----------|------|
| 本机验证、开发调试 | 4.1 run.sh | 最快，几分钟跑通 |
| 公司内网/云主机长期运行 | 4.2 systemd | 稳定、开机自启、崩溃拉起 |
| 已有容器平台/追求可移植 | 4.3 Docker | 一条命令，跨平台一致 |

### 4.5 手动验证是否跑通

1. 日志出现 `长连接已建立，等待飞书消息……`；
2. 群里 `@机器人 /help` 能返回 12 个角色列表（单实例模式）；多机器人模式下 @对应机器人即它的专精角色；
3. `@机器人 /layout 竞品的匹配辅助做到什么程度了` 能收到模型回复；
4. 若用了真实模型 key，确认 LLM 调用日志无报错。

### 4.6 真实连通性验证（填好凭证后，推荐先跑这个）

填完 `.env` 后，先运行一键验证脚本，它会依次检查配置、飞书凭证、模型接口、长连接四关，任何一项失败都会给出具体原因：

```bash
python3 verify_live.py
# 只验证凭证和模型、不拉起长连接：
python3 verify_live.py --skip-ws
```

示例输出（全部通过）：

```
[1/4] 配置完整性 ......... OK
[2/4] 飞书凭证 ........... OK（并自动打印机器人 open_id）
[3/4] 大模型接口 ......... OK（返回模型回复）
[4/4] 长连接 ............. OK
验证结果：4/4 项通过
```

> 若某项 FAIL，脚本会直接告诉你去哪里改——比启动后看日志排错快得多。这一步才真正证明「能连上飞书 + 能调通模型」。

### 4.7 离线集成测试（无需飞书/模型凭证）

项目自带端到端测试，用真实 SDK 事件对象 + Mock 掉飞书发送与 LLM，验证整条消息处理链路：

```bash
python3 test_integration.py
```

覆盖 12 个场景：角色帮助、指定角色路由、@别名路由（含新角色 ui/demo/debug）、多轮历史累积、群聊未@不响应、
机器人消息防循环、事件去重、`/reset` 清空会话等。全部 PASS 即表示核心逻辑正常。
（这不能替代真实连通性测试——真实收发仍需填凭证后按 4.5 验证。）

### 4.8 上线前检查清单

- [ ] `.env` 中 App ID / Secret、LLM 三项已填真实值，且 `chmod 600 .env`
- [ ] 已运行 `python3 verify_live.py`，4/4 全部通过（机器人 open_id 会自动获取）
- [ ] 飞书应用**已发布版本**，机器人**已加入目标群**
- [ ] 事件订阅选择了「长连接」，并已添加 `im.message.receive_v1` 事件
- [ ] 已开通 `im:message.group_msg:readonly` 等权限（群里 @必需）
- [ ] 进程/Docker 设了自动重启
- [ ] 确认 LLM 服务商有可用额度

## 五、模拟后端 EDA 产品工程师的 12 个场景角色

> 所有角色统一锚定「模拟后端 EDA 产品的产品工程师」身份，讨论技术时都会落到工具能力/需求/指标/竞品，不做芯片设计执行。
> v3 起原「需求(prd)」与「产品规划(roadmap)」合并为「产品工程师(product)」，覆盖规划+需求+PRD 全链路。
> 后新增「工具 UI 与交互设计师(ui)」与「Demo 研发工程师(demo)」，补齐产品呈现与交付验证两个场景。
> 最新新增「模拟设计 Debug 工程师(debug)」，负责前后仿差异的根因定位——判别问题出在电路设计、版图、PEX 寄生提取还是物理验证。

| 指令 | 角色 | 典型用途（工具产品视角） |
|------|------|----------|
| `/assistant` | 模拟后端 EDA 产品助理 | 默认角色，判断场景并分发到专业角色 |
| `/market` | 竞品与市场分析师 | 模拟后端工具竞品对标（Cadence/Siemens/Synopsys 等）、市场与客户分层 |
| `/product` | 产品工程师 | 机会评估、Roadmap/版本节奏、需求挖掘、PRD、可度量验收（兼容旧指令 `/prd`、`/roadmap`） |
| `/layout` | 版图工具产品专家 | 版图编辑/自动化工具的匹配辅助、约束驱动、竞品差距 |
| `/pex` | 寄生与后仿工具专家 | 提取精度基准、runtime、flow 集成、前后仿差异的工具侧归因 |
| `/signoff` | 签核工具产品专家 | 规则覆盖、误报率、debug 体验、waiver、签核可信度 |
| `/pdk` | PDK 与工艺适配专家 | 新节点适配计划、支持矩阵、兼容性认证与 PDK 迁移 |
| `/support` | 客户与 FA 联动专家 | 客户工具问题分流、FA 案例转产品需求、tapeout 支持 |
| `/yield` | 良率与硅后数据洞察专家 | 硅后数据反哺工具精度校准、DFM 规则与签核判据 |
| `/ui` | 工具 UI 与交互设计师 | 工具界面/交互/可视化方案，信息架构、操作反馈、可用性与竞品体验对比 |
| `/demo` | Demo 研发工程师 | 客户 Demo、竞品对比脚本、flow 打通、PoC 验证与性能基准（别名「演示/研发」） |
| `/debug` | 模拟设计 Debug 工程师 | 前后仿差异根因定位：分阶段隔离排查，判别是电路设计 / 版图 / PEX 寄生提取 / 物理验证问题（别名「根因/排障/前后仿」） |

## 六、群里的用法

- `@机器人 /help` —— 查看所有角色
- `@机器人 /layout 竞品的匹配辅助功能做到什么程度了` —— 版图工具产品专家
- `@机器人 寄生 我们提取工具的精度基准应该怎么定` —— 用别名「寄生」切到寄生与后仿工具专家
- `@机器人 签核 客户反馈的误报率问题怎么转成需求` —— 用别名「签核」切到签核工具产品专家
- `@机器人 /pdk 新节点 PDK 适配的支持矩阵怎么做` —— PDK 与工艺适配
- `@机器人 /reset` —— 清空与该角色的历史
- 单聊里无需 @，直接 `/角色名 内容` 即可；带别名时（如 `寄生 xxx`）需 @机器人

### 模型方案切换（全局，默认全国产）

整套机器人有两套模型方案，默认「全国产」；**和助理机器人对话即可切换，所有机器人立即生效、无需重启**：

| 方案 | key | 说明 | 需要的 API key |
|------|-----|------|----------------|
| `cn` 全国产（默认） | 全国产 | DeepSeek / Qwen4-Max / GLM 全部经 tokenplus 中转 | 只需 `TOKENPLUS_API_KEY` |
| `gemini` 混合 | Gemini 混合 | 核心决策/创意（product/ui）与竞品/客服（market/support）用 Google Gemini，其余国产 | 另需 `GOOGLE_API_KEY` |

切换方式（三选一）：

- 群里 `@助理机器人 切换到 Gemini 方案` / `切回国产模型` / `当前是什么模型方案`
- 单聊 `/plan gemini` / `/plan cn` / `/plan`（查看）
- 命令行 `./botctl.sh plan gemini` / `./botctl.sh plan cn` / `./botctl.sh plan`

> 模型分布与 key 来源定义在 `config/model_plans.yaml`；当前方案记录在 `config/active_plan.json`。
> API key 集中在项目根 `.env` 填一次即可，不必在每个机器人的 `.env` 重复填。
> 切到 Gemini 方案前请先在根 `.env` 填好 `GOOGLE_API_KEY`，否则 Gemini 角色调用会报缺 key。

## 七、自定义角色

编辑 `config/roles.yaml`，按现有格式增减角色即可，无需改代码：

```yaml
roles:
  - key: lawyer            # /lawyer 触发
    name: 法务顾问
    aliases: [法务, 合规, legal]
    description: 合同审阅、风险提示
    system_prompt: |
      你是法务顾问……
    # 可选：单独指定模型 / 温度（不填则用 .env 全局配置）
    # model: gpt-4o
    # temperature: 0.3
```

> 注意：角色的 key 和别名不要在不同角色间重复，否则路由会指向先匹配的角色。提示词里的 `|` 表示多行文本，内容需保持缩进。

改完重启程序生效。

## 八、代码结构

```
feishu-multi-agent/
├── main.py                 # 入口：长连接 + 事件编排
├── verify_live.py          # 真实连通性一键验证（配置/飞书/模型/长连接）
├── test_integration.py     # 端到端集成测试（离线，Mock飞书发送+LLM）
├── run.sh                  # 一键启动脚本（建venv+装依赖+运行）
├── requirements.txt
├── .env.example            # 环境变量模板
├── Dockerfile              # Docker 镜像定义
├── docker-compose.yml      # 容器编排（自动重启）
├── config/
│   └── roles.yaml          # 角色定义（改这里即可增删角色）
├── deploy/
│   └── feishu-agent.service # systemd 服务模板（Linux 常驻）
└── src/
    ├── config.py           # 配置与角色加载、校验
    ├── router.py           # 角色路由与帮助文本
    ├── session.py          # 多轮会话存储（TTL + 轮数上限）
    ├── llm.py              # OpenAI 兼容接口调用
    └── feishu_client.py    # 飞书 SDK 封装：解析/去重/发消息
```

## 九、常见问题

- **群里 @机器人没反应？** 确认已开通 `im:message.group_msg:readonly` 权限、应用已发布、机器人已在群里；如关闭了 @ 限制则会响应所有消息（默认必须 @）。
- **提示缺环境变量？** 确认 `.env` 已创建且填了 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `LLM_*`。
- **模型报错？** 检查 `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` 是否与你的服务商匹配（DeepSeek、通义、本地 vLLM 均可，走 OpenAI 兼容协议）。
- **想用 Webhook 推送模式？** 本方案用长连接收消息；如需主动群发通知，可调用 `FeishuClient.send_to_chat()`，或另配群自定义机器人 Webhook。

## 十、安全建议

- `.env` 含密钥，切勿提交到 Git（建议加入 `.gitignore`）。
- 生产环境建议把 `src/session.py` 的内存存储换成 Redis，以支持多实例与持久化。
- 对外部输入做好内容审核（可在 `LLMClient.chat` 前后加过滤）。

---

## 十一、Token 消耗与费用统计

- 每次模型调用后实时落库（`data/usage.db`），费用按 `config/pricing.yaml` 的模型单价估算；
- 查看：`./botctl.sh usage`（累计）/ `--session`（本次服务期）/ `--today` / `--week` / `--month` / `--role <角色>` / `--json` / `price`；
- 停止服务时自动汇报：`./bots-service.sh stop` 会打印本次服务期按角色/按模型的用量与费用，并归档到 `logs/usage-<时间戳>.txt`；
- **价格表** `config/pricing.yaml`：
  - 已按实际配置的 6 个模型配好官方价（`deepseek/deepseek-v4.1-flash-1017`、`qwen/qwen4-max`、`z-ai/glm-5.3`、`gemini-4-hydrogen`、`gemini-4-neon`），支持缓存输入价、美元标价（`input_usd`/`output_usd` + `usd_cny`）、全局 `discount`；
  - `./botctl.sh usage price` 核对覆盖情况与「价格表多少天没更新」；`usage price --all` 看全表；
  - **定期更新**：价格表顶部有 `updated` 与 `recheck_days: 90`，过期会在报表和看护日志里提醒；改价直接编辑文件，实时生效、无需重启；
- **每轮费用估算**：`./botctl.sh usage --rounds` 按角色给出「平均输入/输出/平均每轮费用」；`usage estimate --model <模型> --in <N> --out <M> [--cached K]` 可试算单次调用；报表末尾也会带一行整体平均每轮费用。

## 十二、头脑风暴模式与多机器人圆桌

### 单机器人深聊

```
@产品工程师 头脑风暴：下一代 PEX 架构该怎么取舍
@产品工程师 我觉得封装更重要          # 接着聊，机器人会先复述共识/分歧
@产品工程师 /bs note                  # 出纪要
@产品工程师 /bs end                   # 出最终纪要并结束
```

普通一问一答只保留最近 10 轮；头脑风暴会把整场讨论存进 `data/brainstorm.db`，每轮都带全量记录，重启不丢。

### 多机器人圆桌

一条消息 @ 多个机器人并带「头脑风暴 / 圆桌」字样（或 `/rt` 开头）即可：

```
@产品工程师 @寄生后仿专家 @签核工具专家 头脑风暴：怎么把后仿周期压到 3 天
```

- 由 `supervisor.py`（`127.0.0.1:8901`）统一编排：依次让各角色发言 2 轮，最后出「结论 / 关键分歧 / 待办」纪要。
- supervisor 只发 REST 请求、不建长连接，不会和机器人抢事件。
- 随 `./botctl.sh start-all` / `./bots-service.sh start` 自动拉起，看护脚本会自愈；手动命令 `./botctl.sh supervisor-{status|start|stop}`。

#### 报名制：为什么不是「解析 @ 了谁」

飞书的 `open_id` 是 **「应用 × 机器人」维度**的：产品工程师应用看到的「研发技术负责人 open_id」，
和研发负责人应用自己的 open_id **不是同一个值**。所以 supervisor 拿 `bots/*/.env` 里的 open_id
去比对 mention 列表，永远只能认出「自己」一个角色 —— 这正是早期「圆桌服务暂不可用（需要至少 @ 两个机器人）」
的根因。

现在的做法（`POST /roundtable/join`）：

1. 每个机器人用**自己视角**判断「这条消息 @ 了我吗」（这个判断是准的，13 个应用 100% 对得上）；
2. 被 @ 的机器人各自向 supervisor 报一个名：`{message_id, role_key, precise}`；
3. supervisor 开一个 `ROUNDTABLE_JOIN_WINDOW`（默认 4 秒）的窗口收集报名，
   够 2 个角色就按报名顺序开桌；只来了 1 个就回一句提示，不再静默失败。

排查用日志（`logs/supervisor.log`）：

```
圆桌报名开窗：message=om_xxx 期望=4 窗口=4.0s
圆桌报名：role=product precise=True 累计=1（确认 1 / 期望 4）
圆桌结算：报名=['product','rdlead','pex','layout'] -> 参与者=[...]
```

- 「期望」= 消息里 @ 的数量；`precise` 为 False 说明该机器人没配正确的 `FEISHU_BOT_OPEN_ID`（会降级为「有 @ 就当被 @」）。
- 窗口默认 4 秒，可用环境变量 `ROUNDTABLE_JOIN_WINDOW=6` 调整。

### 离线测试

```bash
/Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3 tests/test_brainstorm.py
/Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3 tests/test_main_flow.py
```

## 十三、响应超时与群聊回执

- `LLM_TIMEOUT=120`：单次模型请求最多等待 120 秒；`LLM_MAX_RETRIES=0`：失败后不再隐式重试，避免群里静默数分钟。
- `GROUP_ACK=true`：群聊收到普通问题后立即回复「正在思考」，随后再发最终答案。
- 超时会明确回复「模型响应超时」；如果回复原消息失败，会自动改为直接发送到当前会话。
- 修改后重启对应实例生效，例如 `./botctl.sh restart product`。

### 模型请求强制直连（不走代理）

- `src/llm.py` 里所有 OpenAI 客户端都用 `httpx.Client(trust_env=False)`，**从传输层忽略 `HTTP_PROXY / HTTPS_PROXY / ALL_PROXY`**；
- `main.py` / `supervisor.py` 启动时还会清空进程内的代理变量；`botctl.sh`、`bots-service.sh`（launchd plist）同样不注入代理；
- 因此即使从开着 Clash 的终端启动机器人，访问 `api.tokenplus.cn` 等模型服务商也是直连，不会再因为「绕代理」而超时。

## 十四、回复风格硬约束（config/reply_style.yaml）

飞书群里做 EDA 需求脑暴时，模型容易长篇说教、输出宽表格（手机端会折叠变形）。这里把「短、有取舍、飞书友好」做成全局硬约束：

- 每个角色的 system prompt 末尾都会自动追加 `config/reply_style.yaml` 里的规则（无需逐个改角色提示词）；
- 规则内容：**目标 200 字 / 硬上限 300 字**、先给 2–3 个核心切入点、最后必须抛 1 个**尖锐反问**逼产品取舍、只用加粗要点与对比清单、**禁止 Markdown 表格**；
- 头脑风暴（`/bs`）与多机器人圆桌的模板提示词也同步要求「结尾反问 + 不要表格」，圆桌单次发言限制 200 字。

调整方式：

```bash
vim config/reply_style.yaml     # 改 rules 文字 / max_chars
./bots-service.sh restart       # 重启后生效
```

- 临时关闭：在 `.env` 里加 `REPLY_STYLE=off`；
- 只改字数：`.env` 里 `REPLY_STYLE_MAX_CHARS=250`（优先级高于 yaml）；
- 回归测试：`python3 tests/test_reply_style.py`（13 项断言）。
