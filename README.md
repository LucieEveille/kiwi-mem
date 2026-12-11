<h1 align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-zh-dark.webp">
  <img src="docs/assets/hero-zh-light.webp" alt="kiwi-mem：大多数 AI 记忆系统是数据库。kiwi-mem 是一颗大脑。" width="100%">
</picture>
</h1>

<p align="center">
  <a href="https://github.com/LucieEveille/kiwi-mem/releases"><img src="https://img.shields.io/github/v/release/LucieEveille/kiwi-mem?color=4ade80&label=release" alt="release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-4ade80" alt="license"></a>
  <img src="https://img.shields.io/badge/python-3.12-3776ab" alt="python 3.12">
  <img src="https://img.shields.io/badge/PostgreSQL-16-336791" alt="PostgreSQL 16">
  <img src="https://img.shields.io/badge/维护-暂停中%20·%202027%20春恢复-f59e0b" alt="maintenance paused">
  <a href="https://github.com/LucieEveille/kiwi-mem/stargazers"><img src="https://img.shields.io/github/stars/LucieEveille/kiwi-mem?style=flat&color=fbbf24" alt="stars"></a>
</p>

<p align="center">
  <b>简体中文</b> · <a href="README_EN.md">English</a>
</p>

<p align="center">
  <a href="#它做了什么">它做了什么</a> ·
  <a href="#记忆怎样像人脑一样运转">工作原理</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#完整功能列表">功能列表</a> ·
  <a href="#环境变量">配置</a> ·
  <a href="#api-端点">API</a> ·
  <a href="docs/UPGRADING.md">升级指南</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

> ⏸️ **维护暂停中**：2026 年 12 月起暂停维护，预计 2027 年春天恢复。当前版本 **v1.7.0** 可以照常部署和使用，详见下方[维护状态](#维护状态)。

---

## 它做了什么

kiwi-mem 给你的 AI 加上长期记忆。

它记东西的方式和人差不多。很久没提的事会慢慢淡掉，常聊的事越记越牢。每隔一阵它会"睡一觉"，把零散的片段整理成更完整的印象。昨天的事记得细，去年的事只留个大概。

这样筛下来，留在 AI 脑子里的，大致就是你自己也还记得的那些事；被忘掉的，多半你也不在意了。上下文窗口不会被撑满，API 账单也不会失控。

从技术上说，它是一个转发网关，架在你的聊天软件和大模型之间。OpenAI 格式和 Anthropic 原生格式的服务商都能接。用 Docker 部署，配置在网页管理面板里完成。

**技术栈**：Python 3.12 / FastAPI · PostgreSQL 16 · Docker · AGPL-3.0-or-later 开源

<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/features-zh-dark.webp">
  <img src="docs/assets/features-zh-light.webp" alt="kiwi-mem 功能全景" width="100%">
</picture>
</p>

---

## 为什么做 kiwi-mem

kiwi-mem 有三个目标。

**把记忆的控制权交给用户。** 记忆保存在用户自己的服务器和数据库里。AI 记住了什么，用户可以查看、修改、删除，也可以完整导出并迁移。

**降低对闭源平台的依赖。** 闭源平台的规则、模型和服务都可能调整或终止，用户对此没有决定权。把记忆层独立出来自行托管之后，更换模型或服务商时，已经积累的记忆可以保留下来。

**适配 AI 伴侣和日常协作的交互方式。** 这里的日常协作，指的是和 AI 一起读书、写作、管理健康、记录和打理生活这一类事情。它们时间跨度长、话题零散，靠的是 AI 对一个人的持续了解。kiwi-mem 的记忆机制围绕这种使用方式设计。写代码、处理大量数据、做系统性调研这类任务不在它的设计范围内，企业知识库和文档检索也不在。

---

## 记忆怎样像人脑一样运转

下面这几套机制是一起工作的。

### 🔥 会淡忘，也会加深

每条记忆有一个"热度"。时间久了热度会降，聊到它一次就升回来。带着强烈情绪的记忆降得慢一些。

淡忘是一点一点发生的。老记忆每晚会被"软化"一次：细节变模糊，要点留着。已经模糊的记忆如果又在对话里被用到，会再保留 30 天。只有真正写进对话的才算"被用到"。到最后又冷又老的那些，才按热度清掉。

热度还决定一条记忆怎么进入对话：热的给全文，温的给摘要，冷的不出现。

### 🌙 会"睡觉"，醒来更懂你

Dream 做的事相当于人睡觉时的记忆整理，分三步：

1. 清掉过时和重复的碎片
2. 把相关的碎片合成一段完整的"记忆场景"
3. 从这些场景里推断出你没明说、但 AI 应该知道的事

你可以手动让它去睡，也可以交给它自己判断。梦里整理出的场景带有向量索引，之后聊到相关的话题会被搜出来，重新回到对话里。

### 📅 近的清晰，远的模糊

日历系统把聊天记录逐级压缩成摘要：日、周、月、季、年。放进对话的时候，最近几天给完整内容，上周给缩略版，再往前只给概括。

### 🧩 矛盾了会更新，重要的不会丢

新记忆和旧记忆冲突时（比如你换了工作、搬了家），旧的那条会自动失效。

你亲手锁定的记忆永远保留：不衰减，不退役，不会被自动清理。

系统自己锁定的记忆有退路。90 天没被用到，它会从"永久"降回高重要度的普通记忆。这个操作可以撤回，也不会删除内容，只是把注入的位置让给还在用的东西。

### ⚡ 省钱，也省上下文

人设、画像、锁定记忆、日历摘要这些不常变的内容排在 prompt 前面，可以命中缓存；搜索结果、犯困提示这些每轮都变的排在后面。按这个顺序，前面那一大段能按服务商的缓存价计费，输入费用会降下来。具体能省多少，取决于你用的服务商、模型和聊天习惯，每个人差别很大。

再加上日历压缩和热度分层，记忆攒了一个月也不会把上下文窗口占满。

### 🔌 OpenAI 格式和 Anthropic 原生格式都能接

很多记忆方案只支持 OpenAI 格式的 API。如果你买的是 Anthropic 官方的 API Key，在 kiwi-mem 里可以直接连，不用再找中转站转一道。在管理面板添加供应商时选「Anthropic 格式」就行，流式输出和工具调用的格式差异由 kiwi-mem 处理。

> ⚠️ Anthropic 原生格式只能在管理面板的供应商设置里配置。用环境变量配置的方式只支持 OpenAI 兼容格式。

### 🧰 工具抽屉：用到哪个拿哪个

kiwi-mem 内置了 20 多个工具，包括记忆搜索、日历查询、提醒、联网搜索等。如果每轮对话都把全部工具的说明发给模型，光这些说明就要占掉几百个 token。

开了工具抽屉之后，系统会先看你这句话大概用得上哪几类工具，只把这几类交给模型，其余的先收着。

这个功能默认关闭，在管理面板的「🛠️ 工具抽屉」页打开。

### 🔒 项目之间互不串门

如果你用项目把不同的场景分开（比如工作、日常、写小说各一个），记忆是这样分层的：

- 全局记忆、日历和 Dream 是所有聊天共用的底层
- 每个项目在上面叠一层自己的东西：项目指令、文件、项目记忆、项目对话
- 项目里的内容不会流到全局，也不会流到别的项目

隔离是自动的，不用设置。

项目由支持这个功能的客户端创建和使用。管理面板只在已经有项目时才显示「项目分隔」页，直接访问 `#/projects` 也可以增删改。

---

## 适合谁用

kiwi-mem 擅长的是**记住一个人**：你的习惯、偏好、情绪、经历，还有这些东西怎么一点点变化。

它不是企业知识库，不做文档检索，也不建知识图谱。写代码、处理大量数据、做系统性调研这类任务，它也帮不上什么。

用得上它的场景：

- 🏠 **生活助理**：记得你的饮食习惯、身体状况、日程偏好，用得越久越贴合你的节奏
- 🩶 **长期陪伴**：日常闲聊、情感支持、长久的关系，不用每次从头介绍自己
- 📖 **创作伙伴**：连载小说、世界观、角色扮演，设定和剧情线都记得住
- 🎓 **学习辅导**：记得你学到哪了、哪里薄弱、问过什么

---

## 维护状态

kiwi-mem 从 **2026 年 12 月**起暂停维护，预计 **2027 年春天**恢复。维护者需要休息一段时间，项目没有被放弃。

暂停期间你可以期待什么：

- **现有版本照常可用。** 最新版本是 [v1.7.0](https://github.com/LucieEveille/kiwi-mem/releases/tag/v1.7.0)（2026-09-10 发布）。kiwi-mem 是自托管的，记忆和配置都在你自己的服务器上，暂停维护不会让已经部署好的服务停摆。
- **没有新功能，也没有常规更新。** `scripts/update.sh` 和自动更新会一直显示"已经是最新版"，这是正常的。
- **严重问题仍可能修复，但不保证时效。** 范围只限安全漏洞和会丢数据的 bug，其余问题留到恢复之后。
- **Issue 和 PR 可以照常提，不保证回复。** 欢迎在 Issue 里互相帮忙。
- **2.0 顺延到恢复之后，目前没有时间表。** 包括原先预告的 MCP 访问地址登记。
- **想自己继续改的话，欢迎 fork。** 本项目是 AGPL-3.0-or-later，许可证条款见[文末](#许可证)。

暂停期间这两件事不会有变化，公网部署前请先了解：

- kiwi-mem **没有内建鉴权**，暴露在公网的服务需要你自己加一层保护（Cloudflare Access、反向代理 Basic Auth、IP 白名单等），见[第二步](#第二步安装-kiwi-mem)的说明。
- 1.7.0 登记了一项 MCP 依赖的[限时风险例外](docs/UPGRADING.md#170-限时风险例外)，原计划随 2.0 解除。2.0 顺延后，这项例外在暂停期间持续存在。1.7.0 发布之后，该依赖又有五条新的安全公告公布，它们不在这项例外的登记范围内，暂停期间同样没有处理，[留到恢复维护后解决](docs/UPGRADING.md#170-之后新公布的-mcp-依赖公告2026-12-03-记录待处理)。把 MCP 端点（`/memory/mcp`、`/calendar/mcp`）暴露到公网、或接入不受自己控制的外部 MCP 服务器之前，请自行评估。

恢复维护时会更新本节，并发布新的 Release。

---

## 快速开始

### 先搞清楚这张图

```
你的手机/电脑上的聊天软件        kiwi-mem（网关）         你买的 AI 服务
   （前端客户端）          （装在服务器上，中间人）       （中转站/API）
        │                        │                        │
        │   ①你说的话             │   ②转发给 AI           │
        ├───────────────────────→├───────────────────────→│
        │                        │   （顺便把记忆塞进去）    │
        │                        │                        │
        │   ④带记忆的回复          │   ③ AI 的回复           │
        ├←───────────────────────├←───────────────────────│
        │                        │   （顺便提取新记忆）      │
```

kiwi-mem 是一个**中间人**，站在你的聊天软件和 AI 之间。你的聊天软件把话发给 kiwi-mem，kiwi-mem 把相关的记忆加进去再转给 AI；AI 的回复经过 kiwi-mem 时，新的记忆会被提取出来存好。

所以你需要准备**三样东西**：

| 你需要 | 是什么 | 去哪弄 |
|--------|--------|--------|
| 🖥️ 一台服务器 | 一台 24 小时开机的电脑，kiwi-mem 跑在上面 | 买一台云服务器（VPS），推荐 RackNerd、腾讯云、阿里云 |
| 🌐 一个域名 + HTTPS | 一个网址，让你的聊天前端能安全地连上服务器 | 买一个域名（NameSilo 几块钱一年）+ 免费 Cloudflare 账号 |
| 🔑 一个 AI 服务的 API Key | AI 不是免费的，需要一个"钥匙"来调用 | 去中转站注册（如 OpenRouter、AiHubMix），充值后获取 API Key |

> 💡 **不想自己管服务器？** 也可以用支持 Docker 的托管平台，这类平台通常会一并提供 HTTPS 域名，导入本仓库就能部署。选之前确认它能挂一个持久化的 PostgreSQL 数据库。
>
> ⚠️ **本文档以前推荐过 Zeabur。** Zeabur 已[宣布停止运营](https://zeabur.com/blogs/zeabur-is-shutting-down)，按其公告，全部服务器和集群将在 2026 年 12 月 31 日前关闭。还在 Zeabur 上跑 kiwi-mem 的话，请尽快导出备份（管理面板「💾 备份与数据」）并迁走。Zeabur 的[安全事件后续说明](https://zeabur.com/blogs/october-2026-security-incident-follow-up)还建议更换曾经存放在平台上的密钥，包括填在环境变量里的 API Key。

> ⚠️ **为什么需要域名和 HTTPS？** 因为苹果手机（iOS）和大部分手机应用只允许连接 `https://` 开头的安全地址。如果你的服务器只有 IP 没有域名，手机客户端会拒绝连接。电脑上的一些客户端可以用 `http://` + IP 直连，但长期使用还是建议配域名。

---

### 第一步：准备服务器

你需要一台有**公网 IP** 的云服务器（VPS）。最低配置 1 核 1G 内存就能跑。

买好后你会拿到：
- 服务器 IP 地址（比如 `xx.xxx.xxx.xx`这种）
- SSH 登录密码（或密钥）

用终端工具（电脑用 Terminal/PuTTY，手机用 Termius）连上你的服务器：
```bash
ssh root@你的服务器IP
```

---

### 第二步：安装 kiwi-mem

连上服务器后，依次执行以下命令：

```bash
# 安装 Docker（如果服务器没有的话）
curl -fsSL https://get.docker.com | sh

# 下载 kiwi-mem
git clone https://github.com/LucieEveille/kiwi-mem.git
cd kiwi-mem

# 创建配置文件
cp .env.example .env
```

> 💡 **不用 fork。** 部署直接 `git clone` 上面这个地址就行——这样以后一条 `bash scripts/update.sh`
> 就能从原库拉到最新版。fork 是给想改代码、想提 PR 的人用的；只是想跑这个服务的话，
> fork 反而多一道手工步骤（见[第六步](#第六步以后怎么跟上新版本)）。

然后编辑配置文件：
```bash
nano .env
```

配置文件里都有合理默认值，**通常一行都不用改就能启动**。里面的 `API_KEY=sk-your-api-key-here` 是占位符，放着不管也没关系：推荐的做法是启动后在管理面板里配供应商（见[第四步](#第四步在管理面板里配-ai-供应商)），面板里配了供应商之后就不会用到这一行。

只有当你完全不想用管理面板时，才需要在这里填真实的 `API_KEY` 和 `API_BASE_URL`，而且这种方式只支持 OpenAI 兼容格式。

> 🔓 **kiwi-mem 不带访问密码。** 网关和管理面板默认不需要任何登录口令——这样最省心，不会再有人卡在 401。代价是：**任何知道你网关地址的人都能访问全部 API。** 如果服务暴露在公网，请用 Cloudflare Access、反向代理的 Basic Auth、IP 白名单等手段保护整个服务，尤其是 `/admin`、会导出完整配置（可能含 API Key）的 `/sync/export`，以及会恢复完整配置的 `/sync/import-backup`。这些端点目前没有内建鉴权。

保存后启动：
```bash
docker compose up -d
```

看到绿色的 `Started` 就成功了。验证一下：
```bash
curl http://localhost:8080
```

返回的内容里有 `"status":"running"` 就说明 kiwi-mem 在跑了 🎉

> 🔁 **以后怎么更新到新版本？** 见 [第六步](#第六步以后怎么跟上新版本)——一条命令搞定，会先告诉你有哪些更新再动手。
> 如果你不用那个脚本、自己手动更新，**一定要记得加 `--build`**：
> ```bash
> git pull
> docker compose up -d --build
> ```
> Dockerfile 是把整个项目 `COPY` 进镜像的。不加 `--build` 时 compose 会直接复用旧镜像，
> 容器里跑的还是旧代码、旧管理面板——表现就是「明明拉了新代码，页面一点没变」。

---

### 第三步：配域名和 HTTPS

> 💡 如果你只在电脑上用、不需要手机连，可以跳过这步，直接用 `http://服务器IP:8080`。

**试用方式（临时、不花钱，不支持流式与 MCP）**：

Quick Tunnel 官方不支持 SSE，聊天流式与 MCP 不保证可用；正式使用请选择下方域名方案或平台域名。

```bash
# 安装 Cloudflare Tunnel
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /usr/local/bin/cloudflared
chmod +x /usr/local/bin/cloudflared

# 启动临时隧道
nohup cloudflared tunnel --url http://localhost:8080 &

# 查看你的临时域名
cat nohup.out | grep trycloudflare
```

会显示一个 `https://xxx-xxx-xxx.trycloudflare.com` 的地址，这就是你的网关域名。缺点是每次重启会变。

**长期方式（买域名）**：

1. 去 [NameSilo](https://namesilo.com)等网站 买一个便宜域名
2. 注册免费的 [Cloudflare](https://cloudflare.com) 账号，把域名接入 Cloudflare
3. 在服务器上配永久隧道（搜索"Cloudflare Tunnel 配置教程"，很多中文教程，或者直接问你的AI，手把手教学）
4. 配好后你会有一个永远不变的 `https://你的域名` 地址

---

### 第四步：在管理面板里配 AI 供应商

打开浏览器，访问你的网关地址 + `/admin`：
```
https://你的域名/admin
```
（如果还没配域名，电脑上可以用 `http://服务器IP:8080/admin`）

管理面板不需要密码，直接就能进。

**第一次打开时会弹出一个三步向导**：添加供应商 → 勾选要用的模型 → 告诉你聊天软件里该填什么地址。跟着走完就配好了，每一步都可以跳过。

如果跳过了向导，或者以后想再加一个供应商：

1. 点左侧 **🔌 供应商与模型** → **添加供应商**
2. 填入你的 AI 服务信息：
   - **名称**：随便起（比如"我的 OpenRouter"）
   - **格式**：大部分中转站选「OpenAI 格式」；直连 Anthropic 官方 API 选「Anthropic 格式」
   - **API 地址**：服务商给你的地址（比如 `https://openrouter.ai/api/v1`）
   - **API Key**：服务商给你的 Key
3. 保存后点 **测试**，能拉到模型列表就对了
4. 勾选你要用的模型并保存

> ⚠️ **获取到 0 个模型？** 不一定是配错了——有些中转站不提供模型列表接口。这时用「手动输入模型」把模型名称填进去就行，名称以你的服务商文档为准。

配完之后，左侧的 **📊 仪表盘** 会列出还没做完的配置项，可以照着它继续。

---

### 第五步：连接你的聊天软件

打开你的聊天客户端（ChatBox / Kelivo / NextChat / SillyTavern 等），在**供应商设置**里：

| 设置项 | 填什么 | 说明 |
|--------|--------|------|
| API Base URL | `https://你的域名/v1` | 这是 kiwi-mem **网关**的地址，不是 AI 中转站的地址！ |
| API Key | 随便填（比如 `kiwi`），不能留空 | kiwi-mem 网关不校验这个 Key，但很多前端要求非空。真正的中转站 Key 是填在管理面板里的 |

> ⚠️ **最容易填错的地方**：API Base URL 要填你的 **kiwi-mem 网关地址**（`https://你的域名/v1`），**不要填 AI 中转站的地址**！中转站的地址是填在管理面板里的，不是填在前端客户端里的。请回头看本文最上面那张图。

选一个模型，发一条消息试试。能收到回复就大功告成了 🎉

---

### 第六步：以后怎么跟上新版本

> ⏸️ 项目目前[暂停维护](#维护状态)，预计 2027 年春天恢复。暂停期间一般不会有新版本，本节的更新方法在恢复后照常适用。

#### 2.0 预告：MCP 访问地址登记

2.0 已顺延到恢复维护之后，目前没有时间表；下面的登记可以提前做，也可以等恢复后再做。

1.7.0 仅预告，不启用访问保护。用域名连接 MCP 的用户请预配 `MCP_ALLOWED_HOSTS`，浏览器客户端另配 `MCP_ALLOWED_ORIGINS`。
Compose 用户修改 .env 后须 `docker compose up -d --build`；托管平台请按平台提供的域名变量登记。
更新预检的适用范围、临时域名与登记示例见 [升级指南](docs/UPGRADING.md)。

部署好之后，跟上最新版**不需要懂技术，也不会丢记忆**。

前提是第二步那样直接 `git clone` 原库部署的——脚本会从原库拉最新代码，你不用管 GitHub 那边。
（**如果你之前 fork 过**，先看本节最后一小节，两分钟改完就一劳永逸。）

#### 推荐方式：想更新的时候手动跑一下

SSH 连上服务器，跑这一条命令：

```bash
cd kiwi-mem && bash scripts/update.sh
```

它会先把这次有哪些更新列出来给你看，你确认后再动手。整个过程 1–3 分钟。

其他几个用法：

```bash
bash scripts/update.sh --check   # 只看看有没有新版本，不动服务
bash scripts/update.sh --yes     # 不问了，直接更新
bash scripts/update.sh --help    # 看全部用法
```

#### 进阶：让它自己更新

```bash
cd kiwi-mem && bash scripts/update.sh --install-cron
```

装好之后，服务器每天凌晨 4 点自己检查有没有新版本：有就自动更新，没有就什么都不做。

想看它有没有更新过：`cat kiwi-mem/update.log`。不想自动更新了：`crontab -e`，删掉带 `update.sh` 的那一行。

> ⚠️ **开自动更新之前先想一下。** 它适合「已经跑顺了、只想被动跟进小版本」的场景。
> 下面这些情况建议先用手动：
> - 这台服务器是给别人用的（更新失败或行为变化时，用户不知道找谁）
> - 你正跟着仓库的开发节奏走，主分支上有大改动在陆续合并
>
> 原因见下一节最后两条——自动回滚保得住「服务起不来」，保不住「起来了但行为变了」。

#### 更新会不会把我的记忆弄丢？

**不会。** 更新只换代码，不碰数据：

- 🧠 **所有记忆、对话、日历、Dream 结果**都存在 Docker 数据卷里，更新不会动它
- ⚙️ **`.env` 配置文件**不在 Git 管理范围内，永远不会被覆盖
- 🔑 **管理面板里配的供应商、API Key、80+ 参数**都在数据库里，原样保留
- 🗄️ **数据库表结构会自动升级**——新版本加了字段，服务启动时自己就补上了，不用你做任何事
- 🔨 脚本重建容器时**自动带 `--build`**，不会踩到「拉了新代码但页面没变」那个坑（见第二步的提示）
- 💾 脚本**每次更新前会自动备份数据库**到 `backups/` 目录（只留最近 7 份，不会撑爆硬盘）
- ↩️ 万一新版本起不来，脚本会**自动回滚到更新前的版本**，服务照常跑——不会出现"更新一半挂在那儿"的情况

自动回滚是有边界的，知道这两条你才好判断要不要开自动更新：

- ⚖️ **它保得住「起不来」，保不住「起来了但行为变了」。** 判据是服务能不能正常响应；一个能正常响应、但某个功能改坏了的版本，回滚不会触发。
- 🗄️ **回滚回滚的是代码，不是数据库结构。** 新版本启动时已经把新表/新字段建好了，代码退回去之后它们还留着。因为结构升级只增不改、旧代码会忽略新字段，所以通常没有影响——但严格说，这一步是不可逆的。

> ⚠️ 还有一条：**不要手动改仓库里的文件**（比如 `main.py`、`docker-compose.yml`）。改了的话脚本会停下来提醒你，不会默默覆盖。配置请改 `.env` 或用管理面板。

<a id="w2-04-handoff-cleanup"></a>
> 🧹 **升级到 W2-04（会话删除与隐私语义）时的一次性清理。** 这一版起，"无缝换窗"留在新
> 对话里的衔接卡会记下它是从哪段对话搬过来的；源对话被删时，这些衔接卡跟着一起清掉
> （删了旧对话，新对话就不该再从那里衔接）。**旧版本写下的衔接卡没有记来源**，因此永远
> 无法判断它浓缩的是不是一段已被删除的对话——服务首次启动新版本时会把这类**无来源**的
> 衔接卡一次性清掉并打一条日志：
>
> ```
> event=handoff_legacy_cleanup purged=N increment=1
> ```
>
> `N` 就是清掉的数量（没有则为 0，日志也不会打）。受影响的只有旧版换窗卡本身，聊天正文、
> 记忆、日历一律不动。这一步不可逆，介意的话升级前先跑一次 `scripts/update.sh` 的自动备份
> （默认就会备份）。**托管平台的用户不经过 `scripts/update.sh`，升级前请先用平台
> 自带的功能手动备份数据库。**

#### 如果你用的是托管平台

不用跑脚本。在平台的项目设置里打开 **自动部署 / Auto Deploy**，之后仓库一有更新就会自动重新部署。

> 这等于开了自动更新，上面那条提醒同样适用：给别人用的服务器，或者主分支正在合大改动的时候，建议关掉 Auto Deploy、需要时手动重新部署。

#### 部署到 Floo

[Floo](https://getfloo.com) 是一个托管平台：你的 agent 在上面构建和运行生产用的 Web 应用，平台提供托管的 PostgreSQL、HTTPS 域名、密钥与环境变量，以及登录保护。它正好符合上面说的托管平台形态：kiwi-mem 的 `Dockerfile` 在 8080 端口运行网关，而且普通的 PostgreSQL 就够用（不需要 pgvector 扩展），所以 Floo 的托管 PostgreSQL 可以替代 Compose 里的 `db` 服务。

1. 把你的 agent 接到 Floo 的 MCP 服务器（见 [Floo MCP 指南](https://getfloo.com/docs/guides/mcp)），然后让它把本仓库部署到 Floo，并为它开通一个 PostgreSQL 数据库。
2. 在 Floo 应用上设置以下环境变量，连接串用开通的数据库给出的那个：

   | 变量 | 值 |
   |---|---|
   | `DATABASE_URL` | Floo PostgreSQL 数据库的连接串 |
   | `PORT` | `8080` |
   | `MEMORY_ENABLED` | `true` |
   | `MCP_ALLOWED_HOSTS` | 你的 Floo 域名的主机名，例如 `kiwi-mem.example.com`（只填主机名，不带协议头） |
   | `MCP_ALLOWED_ORIGINS` | 浏览器类 MCP 客户端的完整 Origin（如有使用） |
   | `API_KEY` / `API_BASE_URL` | 仅当你不用管理面板、改用环境变量配供应商时才填 |

3. 打开 `https://<你的-floo-域名>/`，确认返回内容里有 `"status":"running"`，然后在 `/admin` 里完成配置。聊天客户端指向 `https://<你的-floo-域名>/v1`，MCP 端点是 `https://<你的-floo-域名>/memory/mcp` 和 `https://<你的-floo-域名>/calendar/mcp`。

上面关于没有访问密码的提醒同样适用：kiwi-mem 本身不校验调用者身份，所以要在整个服务前面保留一层访问保护（客户端支持时用 Floo 的登录保护，或者 Cloudflare Access、反向代理 Basic Auth、IP 白名单），尤其是 `/admin`、`/sync/export` 和 `/sync/import-backup`。如果你是从 Zeabur 迁过来，先在旧部署里导出备份，再导入到 Floo，并更换曾经存放在 Zeabur 上的 API Key。升级前先备份数据库；出于上面说的原因，建议手动重新部署，不要开自动部署。

#### 如果你之前 fork 过

fork 出来的是**你自己的**一份副本，它不会跟着原库自动更新。所以你的服务器连的是这份副本时，
更新链路会变成两段：先去 GitHub 网页点 **Sync fork** 把原库的更新同步进你的 fork，服务器才拉得到。

这里有个容易踩的坑：**忘了点 Sync fork 时，跑更新脚本会告诉你「已经是最新版了」。**
因为脚本是拿服务器和你的 fork 比对的——你的 fork 确实没更新，脚本没说错，
但你会以为自己已经跟上了，其实落后好几个版本。

想省掉这一段，把服务器上的仓库指回原库就行。先看看现在连的是哪里：

```bash
cd kiwi-mem && git remote -v
```

如果显示的地址里是**你自己的 GitHub 用户名**（而不是 `LucieEveille`），跑这三行改回来：

```bash
git remote set-url origin https://github.com/LucieEveille/kiwi-mem.git
git fetch origin main
git branch --set-upstream-to=origin/main main
```

之后每次更新就只剩一行 `bash scripts/update.sh`，再也不用碰 fork。
GitHub 上那个 fork 留着不管就行，删不删都不影响服务器。

> 如果最后一行提示分支已经分叉、或者之后更新时脚本说「本地和远程分叉了」，
> 说明服务器上的代码被改过。确认那些改动不要了，用 `bash scripts/update.sh --force` 覆盖过去即可。

#### 怎么知道有新版本？

在 GitHub 仓库页面右上角点 **Watch → Custom → Releases**，有新版本时 GitHub 会发邮件通知你。

---

### 常见问题

**Q: 报错 401 Missing Authentication header**
→ kiwi-mem 网关本身不需要密码。这个 401 来自上游 AI 中转站，说明管理面板里供应商的 API Key 没配对（或没配供应商）。去管理面板 → 供应商 → 检查地址和 Key。另外有些前端要求 API Key 字段非空，随便填个非空值（比如 `kiwi`）即可。

**Q: 报错 500 API_KEY 未设置**
→ 你的管理面板里没有配置供应商，或者供应商的模型没有关联上。去管理面板 → 供应商 → 检查是否配好了地址和 Key、是否有模型。

**Q: 连接成功但获取到 0 个模型**
→ 有些中转站不提供模型列表接口。在管理面板的供应商里手动添加你要用的模型名称就行，不影响使用。

**Q: iOS / 手机客户端连不上**
→ 手机要求 HTTPS 连接。如果你的服务器只有 IP 没有域名，手机连不上。请完成第三步配域名。

**Q: API Base URL 填什么？和管理面板里的供应商地址有什么区别？**
→ 两个完全不同的地址：
- **前端客户端的 API Base URL** = kiwi-mem 网关的地址（`https://你的域名/v1`）
- **管理面板里的供应商地址** = AI 中转站的地址（比如 `https://openrouter.ai/api/v1`）

网关是中间人，前端连网关，网关连中转站。请回头看本文最上面那张图。


### 导入旧记忆

想把以前和 AI 聊过的事情搬过来？两种方式：

**方式一：管理面板手动添加（推荐）**

打开管理面板 `/admin` → 点击左侧 **🧩 记忆碎片** → **添加记忆** → 填写标题、内容和重要度 → 保存。

适合少量记忆，所见即所得。

**方式二：批量导入**

从其他来源批量导入记忆的功能还没有提供。

如果你要搬的是另一台 kiwi-mem 的数据，用管理面板的 **💾 备份与数据**：在旧服务上导出备份，在新服务上导入即可，对话、记忆、配置都会带过来。

---

## 和其他方案有什么不同

<details>
<summary>点击展开对比表</summary>

| 能力 | kiwi-mem | 典型 RAG 记忆方案 |
|---|---|---|
| 记忆衰减与升温 | ✅ 热度系统（时间衰减 + 召回频率 + 情绪强度） | ❌ 存了就永远在 |
| 睡眠整合 | ✅ Dream 三层（整理 → 固化 → 前瞻推断） | ❌ 无 |
| 时间层级压缩 | ✅ 日 → 周 → 月 → 季 → 年 | ❌ 全部平铺 |
| 矛盾检测 | ✅ 新旧记忆冲突时自动失效旧的 | ❌ 无 |
| 记忆锁定 | ✅ 重要记忆永不衰减 | ❌ 无 |
| 用户画像 | ✅ 每日自动更新的结构化画像 | ❌ 无 |
| Prompt Caching | ✅ 静态区在前命中缓存，降低输入费用 | ❌ 无 |
| 上下文控制 | ✅ 热度分层 + 日历压缩，不撑爆窗口 | ❌ 容易超限 |

</details>

---

## 完整功能列表

<details>
<summary>点击展开</summary>

### 🧠 记忆提取与检索
- **RRF 混合检索**：向量搜索 + 关键词搜索并行，Reciprocal Rank Fusion 合并排序
- **自动提取**：每 N 轮对话自动提取记忆碎片
- **jieba 中文分词**：自定义领域词汇
- **同义词扩展**：搜"吃药"能找到"用药""服药"
- **语义去重**：相似记忆自动检测

### 🔥 记忆热度系统
- 时间衰减（半衰期）· 召回加热 · 查询多样性 · 情绪权重
- 被真正写进 prompt 才算一次召回，低精度记忆被想起会自动续命 30 天
- 热度分层注入（高→全文 / 中→摘要 / 低→不注入）
- 每晚可自动软化老记忆，默认 21 天冷却；软化失败会保留旧向量
- 用户手动锁定永不退役；自动锁定 / Dream 晋升的记忆 90 天未被想起可退役但不删除
- Dream merge 产物默认保底 20 条，MemScene 场景可按向量相似度回流到日常对话

### 🌙 Dream 睡眠整合
- 整理层（清除过时 / 重复 / 矛盾碎片）
- 固化层（碎片 → MemScene 记忆场景）
- 生长层（Foresight 前瞻推断）
- 触发：手动 / 犯困提醒 / 24h 无活动自动触发

### 📅 日历层级摘要
- 日页面自动生成 · 日→周→月→季→年逐级压缩
- 俄罗斯套娃注入（近期详细，远期概括）
- 用户画像四板块结构，每日更新

### ⚡ System Prompt 智能注入
- 静态区（人设→画像→锁定记忆→日历）命中缓存
- 动态区（搜索碎片→犯困提示）每轮更新
- 新对话自动衔接上次聊天上下文
- 模板变量支持

### 🔌 多供应商 LLM 路由
- 多供应商并行配置，按模型名自动选择
- 同时支持 OpenAI 兼容格式和 Anthropic 原生格式
- 管理面板一键测试供应商连接
- 余额查询、模型分组

### 🧰 工具抽屉
- 向量相似度判断每轮需要哪些工具，按需加载
- 内部工具分成 7 类（记忆、日历、Dream、画像、搜索、对话、提醒），不再全量注入，省 token
- 外部 MCP 推荐写入配置键 `mcp_servers`，开启抽屉后会自动纳入动态类别
- `mcp_mode` 只管配置来源的外部抽屉：`off` 全部排除，`auto` 走向量/关键词加手动 pinned，`manual` 只保留手动 pinned
- 请求 body 传入 `mcp_servers` 的旧路径仍保留，用于向后兼容第三方前端；它被视为显式传入，不受 `mcp_mode` 管控
- 默认关闭，管理面板一键开启

### 🔒 项目记忆隔离
- 全局记忆、日历与 Dream 是所有聊天共享的底座
- 项目在底座上叠加项目指令、文件、项目记忆与项目对话等私有层
- 项目私有内容不会流向全局或其他项目；已删或未验证项目只读共享底座
- 无需手动配置，创建项目后自动生效
- 项目由支持它的客户端传入和使用；管理面板仅在已有项目时显示该页，直达 `#/projects` 仍可增删改

### 🧾 事件账本只读体检
- `python scripts/ledger_reconcile.py --json` 在同一个只读一致快照里核对全量账本
- 历史账本行不回填；未知归属行保留为历史档，不进入后续新读路径
- 命令只返回计数与有限的数字行 ID 样本，详见 [`docs/event-ledger-scope-and-reconciliation.md`](docs/event-ledger-scope-and-reconciliation.md)

### 🔧 工具与扩展
- MCP Server：记忆工具 6 个、日历与 Dream 工具 11 个
- MCP Client：接入外部 MCP 服务器（Streamable HTTP / SSE）
- 联网搜索 7 个引擎：Tavily、智谱、博查、Querit（API），Bing、Google、百度（页面解析）
- 提醒：一次性与周期提醒，到点由 AI 主动提起
- 文件解析（PDF、Word、Excel）、思维链展示

### 🪟 长对话
- 上下文压缩：对话太长时把前文总结成摘要，手动或自动触发
- 无缝换窗：开新对话时自动带上前一个对话的概要与结尾原文
- 对话搜索：按关键词搜索历史消息

### 🛡️ 部署与管理
- Docker Compose 一键部署，表结构启动时自动创建和升级
- 一键更新脚本：更新前自动备份，起不来自动回滚
- 云端同步：对话、项目、设置存在服务端，供支持的客户端多设备同步
- 备份导出与恢复
- 无内建鉴权，公网部署需自行加保护

### 🖥️ 管理面板（`/admin`）
首次打开有三步配置向导，共 18 个页面：

| 分组 | 页面 |
|---|---|
| 概览 | 仪表盘 |
| 接入配置 | 供应商与模型、联网搜索、工具抽屉 |
| 人设与记忆 | 人设、用户画像、记忆碎片、碎片分类 |
| 记忆机制 | 记忆机制、Dream、日历与整理、上下文压缩、无缝换窗、项目分隔 |
| 运维与安全 | 网关与延迟、备份与数据、认证与安全 |
| 系统 | 全部配置 |

</details>

---

## 环境变量

<details>
<summary>点击展开</summary>

### 纯 `.env` 部署时必填

在管理面板里配供应商（推荐）的话，这两项不用管。

| 变量 | 说明 | 示例 |
|---|---|---|
| `API_KEY` | LLM API Key | `sk-or-v1-xxxx` |
| `API_BASE_URL` | LLM API 地址（仅 OpenAI 兼容格式） | `https://openrouter.ai/api/v1/chat/completions` |

### 可选

「默认值」一列写的是用 Docker Compose 部署时的实际取值。

| 变量 | 说明 | 默认值 |
|---|---|---|
| `DATABASE_URL` | PostgreSQL 连接串（Docker Compose 自动配置） | — |
| `PORT` | 端口 | `8080` |
| `MEMORY_ENABLED` | 记忆系统开关 | `true` |
| `DEFAULT_MODEL` | 默认聊天模型 | `anthropic/claude-sonnet-4` |
| `MEMORY_MODEL` | 提取、整理、Dream 用的模型的兜底值 | `anthropic/claude-haiku-4` |
| `EMBEDDING_MODEL` | 嵌入模型 | `openai/text-embedding-3-small` |
| `MEMORY_API_KEY` / `MEMORY_API_BASE_URL` | 后台任务单独用的 Key 和地址，不填则跟随 `API_KEY` / `API_BASE_URL` | 空 |
| `MAX_MEMORIES_INJECT` | 每次注入最大记忆条数 | `15` |
| `MEMORY_EXTRACT_INTERVAL` | 提取间隔（轮） | `3` |
| `CORS_ORIGINS` | 允许的前端来源，逗号分隔 | `*`（不经 Compose 直接运行时为 `http://localhost:5173,http://localhost:5174`） |
| `JIEBA_CUSTOM_WORDS` | jieba 自定义词汇 | 空 |
| `EXTRA_REFERER` / `EXTRA_TITLE` | 发给 OpenRouter 的标识头 | `https://kiwi-mem.local` / `kiwi-mem` |
| `MCP_ALLOWED_HOSTS` | MCP 2.0 域名登记，多个逗号分隔；1.7.0 仅预告 | 空 |
| `MCP_ALLOWED_ORIGINS` | 浏览器类 MCP 客户端的完整 Origin 登记 | 空 |

### 也可以用环境变量设置的运行时参数

这些参数平时在管理面板里改就行。读取优先级是 **数据库（面板里改过的）> 环境变量 > 代码默认值**。

| 变量 | 说明 | 默认值 |
|---|---|---|
| `SEMANTIC_THRESHOLD` | 语义检索相似度阈值 | `0.25` |
| `DEDUP_THRESHOLD` | 语义去重阈值 | `0.55` |
| `CLEANUP_HEAT_THRESHOLD` | 清理低热度阈值 | `0.15` |
| `AUTO_SOFTEN_ENABLED` | 自动软化开关 | `true` |
| `AUTO_SOFTEN_DAILY_LIMIT` | 每日软化上限 | `10` |
| `AUTO_SOFTEN_MIN_AGE` | 自动软化最小年龄（天） | `5` |
| `SOFTEN_COOLDOWN_DAYS` | 软化冷却天数 | `21` |
| `LOCK_RETIRE_ENABLED` | 自动 / Dream 锁定退役开关 | `true` |
| `LOCK_RETIRE_DAYS` | 锁定退役天数 | `90` |
| `MERGE_RETENTION_DAYS` | Dream merge 产物保留天数 | `90` |
| `MERGE_MIN_KEEP` | Dream merge 保底条数 | `20` |
| `SCENE_INJECT_ENABLED` | MemScene 场景注入开关 | `true` |
| `SCENE_INJECT_LIMIT` | 场景注入条数 | `2` |
| `SCENE_INJECT_MIN_SIM` | 场景相似度阈值 | `0.5` |
| `SEARCH_ENGINE` / `SEARCH_API_KEY` / `SEARCH_MAX_RESULTS` | 联网搜索引擎、Key、结果条数 | 空 / 空 / `5` |
| `EXT_DRAWER_THRESHOLD` | 外部 MCP 抽屉相似度阈值 | `0.40` |
| `EXT_DRAWER_MAX_OPEN` | 外部 MCP 抽屉同开上限 | `3` |
| `WEIGHT_SEMANTIC` / `WEIGHT_IMPORTANCE` / `WEIGHT_RECENCY` / `WEIGHT_HEAT` | 检索排序权重 | `0.5` / `0.15` / `0.1` / `0.25` |
| `RRF_K` | RRF 融合常数 | `60` |

### 只能在管理面板里改的配置键

下面几项是数据库里的配置键，不是环境变量，在管理面板「工具抽屉」或「全部配置」里修改：

| 配置键 | 说明 | 默认值 |
|---|---|---|
| `mcp_servers` | 外部 MCP server JSON 数组 | 空 |
| `mcp_manual_ids` | 手动常驻展开的外部抽屉 ID / 名称 | 空 |
| `mcp_mode` | 配置来源外部 MCP 模式（`off` / `auto` / `manual`） | `auto` |
| `reminder_tools_enabled` | 提醒工具全局开关（传统模式与工具抽屉共用） | `true` |

全部 87 项配置见管理面板的「⚙️ 全部配置」。

</details>

> 数据库说明：向量以文本 / JSON 形式存在普通列里，相似度在应用里计算，所以**普通的 PostgreSQL 16 就够用，不需要 pgvector 扩展**。Docker Compose 里用的 `pgvector/pgvector:pg16` 镜像只是沿用下来的选择。
>
> PostgreSQL 部署建议：可开启 `client_connection_check_interval = '30s'`，降低僵尸连接持锁导致启动迁移堵塞的概率。

---

## API 端点

<details>
<summary>点击展开端点概览（共 104 个路由 + 2 个 MCP 挂载点）</summary>

完整列表以 `main.py` 里的路由定义为准。所有端点都没有内建鉴权。

### 核心
| 路径 | 方法 | 说明 |
|---|---|---|
| `/` | GET | 健康检查 |
| `/api/status` | GET | 兼容旧接口，等同于 `/` |
| `/v1/chat/completions` | POST | 聊天转发（OpenAI 兼容） |
| `/v1/models` | GET | 模型列表 |
| `/v1/files/extract` | POST | 文件内容解析 |
| `/auth/verify` | POST | 兼容旧客户端，恒返回「无需密码」 |

### 记忆
| 路径 | 方法 | 说明 |
|---|---|---|
| `/debug/memories` | GET | 列表 / 搜索（`?q=`） |
| `/debug/memories` | POST / DELETE | 创建 / 清空全部（需确认短语） |
| `/debug/memories/{id}` | PUT / DELETE | 更新 / 删除 |
| `/debug/memories/{id}/toggle-permanent` | POST | 锁定切换 |
| `/debug/memories/batch-delete` | POST | 批量删除 |
| `/debug/memories/batch-update` | POST | 批量更新 |
| `/debug/memory-heat` | GET | 热度统计 |
| `/admin/extract-now` | POST | 手动提取 |
| `/admin/embedding-stats`、`/admin/migrate-embeddings` | GET | 向量状态与重建 |
| `/admin/categories*` | GET / POST / PUT / DELETE | 记忆分类 |
| `/search/messages` | GET | 搜索历史消息 |

### Dream
| 路径 | 方法 | 说明 |
|---|---|---|
| `/dream/start` | POST | 开始（流式返回过程） |
| `/dream/start-detached` | POST | 开始（后台运行） |
| `/dream/stop` | POST | 中止 |
| `/dream/status` | GET | 状态 |
| `/dream/history` | GET | 历史 |
| `/dream/scenes` | GET | MemScene 列表 |
| `/admin/dream/force-stop` | POST | 强制停止 |
| `/admin/dream/{id}` | DELETE | 删除一次 Dream 记录 |
| `/admin/scene/{id}` | PUT | 编辑场景 |

### 日历
| 路径 | 方法 | 说明 |
|---|---|---|
| `/calendar/{date}` | GET | 按日期查询 |
| `/calendar` | GET | 按范围查询 |
| `/admin/calendar/{date}` | PUT / DELETE | 编辑 / 删除页面 |
| `/admin/day-page` | GET | 生成日页面 |
| `/admin/daily-digest` | GET | 每日整理 |
| `/admin/week-summary`、`/admin/month-summary`、`/admin/quarter-summary`、`/admin/year-summary` | GET | 生成周 / 月 / 季 / 年总结 |
| `/admin/update-profile-now` | POST | 立即更新用户画像 |
| `/comments` | GET / POST | 页面评论 |
| `/comments/{id}` | DELETE | 删除评论 |

### 供应商与模型
| 路径 | 方法 | 说明 |
|---|---|---|
| `/admin/providers` | GET / POST | 列表 / 添加 |
| `/admin/providers/{id}` | PUT / DELETE | 更新 / 删除 |
| `/admin/test-provider/{id}` | POST | 一键测试连接 |
| `/admin/providers/{id}/models` | GET | 从服务商拉取模型列表 |
| `/admin/providers/{id}/saved-models` | GET / POST | 已保存的模型 |
| `/admin/all-saved-models` | GET | 全部已保存模型 |
| `/admin/credits` | GET | 余额查询 |

### 配置
| 路径 | 方法 | 说明 |
|---|---|---|
| `/admin` | GET | 管理面板 |
| `/admin/config` | GET | 所有配置 |
| `/admin/config/{key}` | PUT | 修改配置 |
| `/admin/system-prompt` | GET / PUT | 人设读写 |
| `/admin/default-prompts`、`/admin/restore-prompt/{key}` | GET / POST | 查看 / 恢复默认提示词 |
| `/admin/search-config`、`/admin/search-engines`、`/admin/search-test` | GET / PUT / POST | 联网搜索配置与测试 |
| `/admin/mcp/list-tools`、`/admin/mcp/clear-cache` | POST | 外部 MCP 工具列表与缓存 |
| `/admin/mcp-access-status` | GET | MCP 访问观察状态（只读） |
| `/admin/compression-summary`、`/admin/compression-summaries` | POST / GET | 上下文压缩摘要 |

### 同步与数据
| 路径 | 方法 | 说明 |
|---|---|---|
| `/sync/capabilities` | GET | 服务端支持的同步能力 |
| `/sync/conversations*` | GET / POST / PUT / PATCH / DELETE | 对话与消息 |
| `/sync/projects*` | GET / POST / PUT / PATCH / DELETE | 项目 |
| `/projects/{id}/files/{file_id}/process` | POST | 处理项目文件 |
| `/sync/settings` | GET / PUT | 客户端设置 |
| `/sync/export` | GET | 导出备份 |
| `/sync/import-backup` | POST | 导入备份 |
| `/sync/import` | POST | 导入客户端本地数据 |
| `/sync/reset` | DELETE | 重置数据 |

### 提醒
| 路径 | 方法 | 说明 |
|---|---|---|
| `/reminders` | GET / POST | 列表 / 创建 |
| `/reminders/{id}` | PUT / DELETE | 更新 / 删除 |
| `/reminders/due` | GET | 到期的提醒 |
| `/reminders/{id}/fire` | POST | 标记已触发 |

### MCP
| 端点 | 说明 |
|---|---|
| `/memory/mcp` | 记忆工具（6 个） |
| `/calendar/mcp` | 日历与 Dream 工具（11 个） |

</details>

---

## 文件结构

<details>
<summary>点击展开</summary>

```
kiwi-mem/
├── main.py                  # 网关核心
├── database.py              # 数据库（记忆 CRUD、RRF 检索、热度）
├── config.py                # 动态配置（87 项参数）
├── memory_extractor.py      # 记忆提取
├── daily_digest.py          # 每日整理 + 日历层级
├── calendar_periods.py      # 日历周期边界计算
├── dream.py                 # Dream 睡眠整合
├── anthropic_adapter.py     # Anthropic 原生格式适配器
├── tool_drawer.py           # 工具抽屉（向量路由按需加载）
├── mcp_server.py            # MCP Server
├── mcp_client.py            # MCP Client
├── mcp_access.py            # MCP 访问地址登记（2.0 预告，1.7.0 只观察不拦截）
├── web_search.py            # 联网搜索
├── admin-panel/             # Web 管理面板（index.html + css / js）
├── scripts/update.sh        # 一键更新脚本（自动备份 + 失败回滚）
├── scripts/test_*.py        # 回归测试与真库行为守卫
├── docs/UPGRADING.md        # 升级指南与 2.0 预告
├── docs/Release Acceptance.md  # 发布验收清单
├── CHANGELOG.md             # 更新日志
├── KNOWN_ISSUES.md          # 已知问题登记
├── system_prompt.txt        # 默认人设
├── .env.example             # 配置文件模板
├── Dockerfile
├── docker-compose.yml
└── LICENSE                  # AGPL-3.0-or-later
```

</details>

---

## 常见问题

**Q: 不会写代码能用吗？**
A: 能。照着上面的步骤复制命令就可以部署，之后的配置都在网页管理面板里完成。这个项目的发起人自己也不写代码。

**Q: 支持哪些 LLM？**
A: 大多数服务商（OpenRouter、OpenAI、DeepSeek、Ollama 等）用 OpenAI 兼容格式接入。Anthropic 可以直连官方 API，不需要中转站。在管理面板添加供应商时选对应的格式。

**Q: 记忆会无限增长吗？**
A: 不会。冷掉的记忆会被清理，Dream 会把碎片合并，日历会把久远的内容压缩，每次注入的条数也有上限。

**Q: Dream 要花多少钱？**
A: 没有一个通用的数字，它取决于你选的模型和记忆量，每个人差别很大。可以给 Dream 单独指定一个便宜的小模型来控制花费。

**Q: 部署好之后怎么跟上新版本？会丢记忆吗？**
A: 跑 `bash scripts/update.sh`，它会先列出这次有哪些更新、你确认后再动手。记忆、配置、供应商设置都不会丢，数据库表结构会自动升级，更新前还会自动备份、失败自动回滚。想让它每天自己更新也可以（`--install-cron`），但先看一下[第六步](#第六步以后怎么跟上新版本)里的适用场景。

**Q: 项目还在维护吗？**
A: 2026 年 12 月起暂停维护，预计 2027 年春天恢复。现有版本照常可用，详见[维护状态](#维护状态)。

**Q: 适合用来做工作知识库吗？**
A: 不太适合。kiwi-mem 是为记住一个人的生活、习惯和经历设计的，没有为文档检索做优化。企业知识库和文档 RAG 有更对口的工具。

---

## 这个项目是怎么来的

起因很简单：我想让 AI 记得我。

这里的每个功能，热度、Dream、日历、矛盾检测，都是我自己用的时候碰到了问题，然后在和 AI 的对话里一点点设计、实现、改出来的。产品方向由 [Lucie](https://github.com/LucieEveille) 决定，代码由 [Claude](https://claude.ai)（Anthropic）编写。

---

## 许可证

kiwi-mem 使用 [GNU Affero General Public License v3.0 or later](LICENSE)（AGPL-3.0-or-later）开源。

这意味着你可以自由使用、复制、修改和分发本项目；如果你修改了 kiwi-mem，并通过网络向用户提供服务，也需要向这些用户提供修改后版本的对应源码。这样可以防止有人把后端改成闭源服务，同时保留自托管和继续二次开发的自由。

---

<p align="center">
  <i>"记忆不是存储，是理解。"</i>
</p>

<p align="center">
  <sub>Built with love, for anyone who wants their AI to truly remember. 🥝</sub>
</p>
