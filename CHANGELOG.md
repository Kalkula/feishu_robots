# 更新日志

## v3.2.0 — 2026-11-30

### 新增
- **输入能力三条链路统一**：普通问答 / 多机器人圆桌 / 单机器人头脑风暴（含每一轮讨论）现在都走同一个输入组装函数 `main.py::_build_user_input`（云文档正文 + 图片/文件抽取文本 + 用户原话），以后新增输入能力只需要改这一个函数，不会再出现「单机器人能读、圆桌读不到」的接线缺口。
- **富文本图片/文件入附件**：`post` 消息里混排的 `img` / `media` / `file` 元素现在解析成附件（`src/feishu_client.py::_post_media`），落盘后路径同样交给模型/圆桌角色。

### 变更
- **单对单问答放宽篇幅**：私聊 / 群里只问一个机器人时，回复上限从群聊的 300 字放宽到 `REPLY_STYLE_CHAT_MAX_CHARS`（默认 600，`config/reply_style.yaml` 的 `chat_max_chars`），允许给完整推导链和多要点；约束按次追加（`src/llm.py::_with_extra_rules`），不写进会话历史，也不改 system_prompt。圆桌（200 字/轮）、纪要（400 字）、头脑风暴（300 字）保持原样。

### 修复
- **圆桌读不到云文档**：圆桌消息原本只把截断到 120 字的标题转给 supervisor，各角色看不到文档正文，只能回「飞书链接我打不开」。现在机器人报名前先抓云文档正文随 `user_text` 一并上报（`main.py::_start_roundtable`、`src/roundtable.py::join_payload_from_message`），supervisor 侧 `user_text` 上限从 500 字放宽到 `ROUNDTABLE_MAX_USER_TEXT`（默认 20000，`supervisor.py`）。
- **圆桌/头脑风暴被单机器人分支抢走**：入站附件判断原本排在圆桌触发之前，带图片/文件的消息会被单机器人路径吃掉。现在圆桌判定提前（`main.py::_handle_message`），附件文本随报名一起进圆桌。
- **头脑风暴开场只剩标题**：`/bs`、`头脑风暴：xxx` 开场现在带云文档正文/附件内容（`src/brainstorm.py::handle/start`）；落库的讨论记录保留精简版（`_condense`，前 2000 字），避免上万字正文灌进每轮 transcript。

## v3.1.0 — 2026-11-30

### 新增
- **云文档解读**：消息里贴飞书文档 / 电子表格 / 多维表格 / 知识库 / 云空间文件链接，机器人先抓正文再回答（`src/feishu_docs.py`）。
- **收发文件与图片**：`/send <绝对路径>` 发送本地文件或图片到当前会话；模型可输出 `[[附件: /绝对路径]]` 附带发送；用户发来的图片/文件自动落盘并提取文本（`src/media.py`、`src/text_extract.py`）。
- **权限批量导入**：`bots/feishu_permissions.json`（13 项应用权限），新建机器人应用时在「权限管理 → 批量导入」直接上传；`tools/check_feishu_scopes.py` 逐应用校验，`bots/init_bots.py` 自动把清单复制到每个机器人目录。

### 变更
- 版本号统一由项目根 `VERSION` 管理，本次从 `v3.0.0` 升至 `v3.1.0`。
- 文档更新：README 增加「收发文件/图片」「读云文档」章节与权限清单；新增 `飞书批量导入权限指南.md`、`bots/权限配置说明.md`。
