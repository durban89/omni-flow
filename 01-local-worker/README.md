# Layer 1: Local Worker

本地数据生产层，运行在开发机或 CI，不对外暴露网络服务端口。

## 职责

- 采集公开需求信号、关键词与竞品信息，保留来源、时间和许可信息。
- 清洗、去重、富文本规范化（HTML 转 Markdown），并执行严格的数据契约校验。
- 借助 LLM 或合规模板扩展深度评测与导购内容。
- 人工审核（Review Queue）工作流与状态持久化流转。
- 将已审核/草案内容导出为 Hugo Markdown 文章与 Data 数据源，驱动静态站构建。
- 将联盟 Offer 映射同步至 Cloudflare KV。

## 目录结构

```text
01-local-worker/
├── pyproject.toml
├── src/local_worker/
│   ├── config.py              # 设置加载与校验
│   ├── models.py              # RawItem / ContentItem / SourceRef / SEO 数据契约
│   ├── errors.py              # 业务异常定义
│   ├── scraper/               # 数据源适配器与 HTTP 客户端
│   │   ├── base.py            # SourceAdapter 协议
│   │   ├── http.py            # 支持 robots.txt 与 Tenacity 重试的 HTTP 客户端
│   │   ├── json_file.py       # 本地文件导入适配器
│   │   ├── rss.py             # RSS / Atom 源适配器
│   │   ├── playwright_source.py # 动态浏览器抓取适配器
│   │   └── topic_search.py    # 搜索 API 选题发现适配器
│   ├── content/               # 清洗、生成、规范化、审核与导出
│   │   ├── text.py            # 富文本 HTML 转 Markdown、摘要提取、字数统计
│   │   ├── generator.py       # LLM 与合规模板内容扩展生成
│   │   ├── normalize.py       # RawItem 规范化并关联审核状态
│   │   ├── validate.py        # 唯一性与 SEO/状态门禁契约校验
│   │   ├── review.py          # 审核服务与 review_state.json 状态持久化
│   │   └── export_hugo.py     # 导出 Hugo Markdown 文章与 Data JSON
│   └── pipeline/              # 编排入口与同步工具
│       ├── run.py             # 分阶段执行入口 CLI
│       ├── affiliate_sync.py  # master DB 生成 Hugo 脱敏映射与 affiliate-offers.json
│       └── kv_sync.py         # Cloudflare KV bulk put 生成与同步
├── tests/                     # 单元与集成测试
├── drafts/                    # 人工/agent 手写稿（入库，content 优先使用）
└── build/                     # 构建产物；data/ 下仅 content_items、review_state、lead_history 入库
```

## 流水线阶段

| 阶段 | 命令 | 说明 |
| :--- | :--- | :--- |
| `scrape` | `python -m local_worker.pipeline.run scrape` | 采集各数据源并去重，跳过已生成的来源 URL、已用过的 topic query 和 `lead_history.json` 中已采集的线索，输出只含新线索的 `build/data/raw_items.json` |
| `content` | `python -m local_worker.pipeline.run content` | 规范化为 `ContentItem`，输出 `content_items.json`，并同步导出至 Hugo。**增量执行**：id（源 URL + 标题）已存在的条目会跳过，删除某条后重跑只补生成该条 |
| `brief` | `python -m local_worker.pipeline.run brief` | 为每条尚未生成的线索写一份写作 brief 到 `build/data/briefs/<item_id>.md`（含完整提示词、输出契约与可用 affiliate token）。把成稿存成 `drafts/<item_id>.json` 后，`content` 会优先使用它而不再调用 LLM |
| `validate` | `python -m local_worker.pipeline.run validate` | 校验内容契约、字数、唯一性、SEO 与审核发布门禁 |
| `export` | `python -m local_worker.pipeline.run export` | 将内容输出为 Hugo Markdown 文件 (`03-distribution/site/content/posts/*.md`) |
| `build` | `python -m local_worker.pipeline.run build` | 调用 Hugo 构建静态站产物输出到 `build/public/` |
| `deploy-pages` | `python -m local_worker.pipeline.run deploy-pages` | 先运行 `build`，再执行 `npx wrangler pages deploy` 发布到 Cloudflare Pages；项目名按模式取 `cloudflare.pages_project`（`test` → `condom-iq-dev`，`production` → `condom-iq`，`CLOUDFLARE_PAGES_PROJECT` 可覆盖） |
| `deploy-worker` | `python -m local_worker.pipeline.run deploy-worker` | 把 `02-cloudflare/worker/wrangler.toml` 生成为当前模式的 `wrangler.deploy.toml`（Worker 名按模式：`test` → `condom-iq-router-dev`，`production` → `condom-iq-router`；KV 按模式选 `CLOUDFLARE_KV_NAMESPACE_ID_DEV` / `_PROD`），再执行 `npx wrangler deploy` 发布 `/healthz` 与 `/out/*` |
| `sync-affiliate` | `python -m local_worker.pipeline.run sync-affiliate` | 从 `master-affiliate-db.json` 生成 Hugo 脱敏映射 + `affiliate-offers.json` |
| `sync-kv` | `python -m local_worker.pipeline.run sync-kv` | 校验 `affiliate-offers.json` 并生成 Cloudflare KV bulk 数据/同步到 KV（`production` 推 `CLOUDFLARE_KV_NAMESPACE_ID_PROD`，`test` 推 `CLOUDFLARE_KV_NAMESPACE_ID_DEV`） |
| `review` | `python -m local_worker.pipeline.run review` | 人工审核工作流（查看列表、通过审核、驳回） |
| `serve` | `python -m local_worker.pipeline.run serve` | 启动本地管理面板，用按钮触发上述阶段并浏览采集/内容结果（仅本机访问） |
| `all` | `python -m local_worker.pipeline.run all` | 串联完整流程：`sync-affiliate -> scrape -> content -> validate -> export -> build -> sync-kv` |

## 用 Freebuff / 人工写稿代替 LLM

当免费模型的输出太不稳定，可以让 agent 或自己按 brief 写稿，流水线只负责校验与发布：

```bash
cd 01-local-worker
python -m local_worker.pipeline.run scrape    # 采集线索
python -m local_worker.pipeline.run brief     # 生成 build/data/briefs/<item_id>.md
# 按 brief 写稿，保存为 01-local-worker/drafts/<item_id>.json：
# {"title": "...", "summary": "...", "body_markdown": "..."}
python -m local_worker.pipeline.run content   # 复用草稿，跳过 LLM，走同一套校验
```

- `content` 对草稿执行与 LLM 相同的检查：纯英文（禁中文字符）、≥200 词、affiliate token 必须在 allowlist 内、Hugo 短代码必须完整闭合。不合格的草稿会被忽略并打 warning，此时才回退到 LLM（若已配置）。
- 草稿优先于 LLM，但不绕过审核：新条目的状态仍是 `draft`，仍需 `review approve` 才会发布。
- `drafts/` 位于 `01-local-worker/drafts/` 并**纳入 git**，换了电脑 clone 下来即可继续用；文件名就是 `item_id`，同一来源 URL + 标题在任何机器上算出的 id 相同。目录可用 `pipeline.drafts_dir` 覆盖。
- `briefs/` 位于 `build/data/briefs/`（已 gitignore），属于可重建的中间产物；重跑 `brief` 不会覆盖已存在的草稿。
- 已生成的文章在 `03-distribution/site/content/posts/`，同样纳入 git，因此新机器上 `build` 能直接复现站点。
- 流水线状态 `build/data/content_items.json`、`review_state.json`、`lead_history.json` 也入库（其余 `build/data/*` 仍忽略）。前者记录 id/状态/词数，`review_state.json` 保存审核结论，`lead_history.json` 防止重复采集已覆盖的选题。
- `config/settings.yaml`、`config/master-affiliate-db.json`、`.env`、`wrangler.toml` 仍属本机配置，不随仓库走（按根目录 `README` 与 `docs/kv-setup.md` 重建）。

### 换一台电脑继续

```bash
git clone <repo> && cd <repo>
cp config/settings.example.yaml config/settings.yaml   # 再填模型/限速/KV 配置
cp config/master-affiliate-db.example.json config/master-affiliate-db.json  # 或从旧机器拷真实库
uv sync
cd 01-local-worker
python -m local_worker.pipeline.run serve
```

拿到旧机器的 `config/settings.yaml`、`config/master-affiliate-db.json` 与 `.env` 直接拷贝更省事。之后顺序与本地一致：`scrape → brief →（写 drafts）→ content`，已有草稿和文章都会从 git 里恢复。

注意 `raw_items.json` 不在 git 里，所以新 clone 上要先跑 `scrape` 生成它，`brief` 与 `content` 才有输入；`content` 会读到已入库的 `content_items.json`，不会重复生成已有文章。

## 本地管理面板（serve）

一个开发期用的临时控制台，省得反复手敲命令：

```bash
cd 01-local-worker
python -m local_worker.pipeline.run serve          # http://127.0.0.1:8787/
# 或
python -m local_worker.server --port 8787
```

- 按钮触发 `scrape` / `brief` / `content` / `validate` / `export` / `build` / `deploy-pages` / `deploy-worker` / `sync-affiliate` / `sync-kv`；每次点击都会以**子进程**运行现有 CLI 阶段，日志实时显示在页面上，同一时间只允许一个任务。
- 「同步 Pages」会先构建站点再执行 `wrangler pages deploy`，点击时会二次确认（页头 chip 显示目标项目名）。它只发布 Pages，不部署 Worker；需要 `CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_ACCOUNT_ID`（或 `wrangler login` 会话），缺失时错误会显示在运行日志里。
- 「部署 Worker」在 `02-cloudflare/worker` 执行 `npx wrangler deploy`，点击时会二次确认（页头 chip 显示 `cloudflare.worker_name`）。它不会先构建 Pages，也不写 KV；Worker 名与 KV 绑定都按右侧模式选择（`test` → `condom-iq-router-dev` + `condom-iq-dev`，`production` → `condom-iq-router` + `condom-iq`），不会覆盖线上 Worker。`wrangler.toml` 缺失时会直接报错并提示复制模板。
- 右侧模式下拉框不只传给任务：切换后页头 chip 与两个部署按钮的确认文案都会刷新，显示该模式实际会用的 Pages 项目和 Worker。
- 右侧可选 `test` / `production` 覆盖本次运行的 `--mode`，留空则用 `app.mode`。
- 「采集结果」「内容条目」两个表格读取 `build/data/raw_items.json` 与 `content_items.json`，点击行可看完整正文与来源链接。
- 「联盟 Offer」页管理 `config/master-affiliate-db.json`（唯一数据源）：列表、搜索、新增、编辑、删除。每个条目包含 token、产品名、masked_path、真实联盟链接、状态、geo、披露开关；保存前会校验 token 唯一性、产品名、masked_path 能否推导出 KV slug、http/https 链接、状态、ISO 两位国家码。写入是原子写并自动保留上一版 `master-affiliate-db.json.bak`。
- 改完 master DB 后，需要依次运行 `sync-affiliate`（重新生成 `config/affiliate-offers.json` 与站点 `affiliate-map.json`）与 `sync-kv`（推送到 Cloudflare KV），面板不会自动触发这两个外部写入。`sync-kv` 的目标 namespace 由模式决定（`test` → `condom-iq-dev`，`production` → `condom-iq`），可在右侧模式下拉框确认后再运行。
- 面板只绑定 `127.0.0.1`，没有登录鉴权，**不要**用 `--host 0.0.0.0` 暴露到公网，也不要部署到服务器；它只是本地便利工具。
- 任务只存在于内存，重启面板后历史列表清空，但数据文件与日志照旧。

## 测试 / 生产模式

在 `config/settings.yaml` 用 `app.mode` 选择配置档，`modes:` 下的同名块会**深度合并**覆盖基础配置，只需写差异部分：

```yaml
app:
  mode: "test"        # test | production

modes:
  test:
    pipeline: {max_items_per_run: 1}   # content 阶段最多生成 1 条
    scraper: {max_items_per_run: 1}    # scrape 阶段最多采集 1 条
  production:
    pipeline: {max_items_per_run: 20}
    scraper: {max_items_per_run: 20}
    # 上线换更强模型时在这里覆盖：
    # llm: {model: "your/stronger-model"}
```

临时切换而不改文件：

```bash
python -m local_worker.pipeline.run content --mode production
LOCAL_WORKER_MODE=production python -m local_worker.pipeline.run scrape
```

优先级：`--mode` > 环境变量 `LOCAL_WORKER_MODE` > `app.mode`，缺省为 `production`；写了 `modes:` 但模式名不存在会直接报错，不会静默回退。每条命令启动时会打印生效配置，例如：

```
[config] mode=test | scrape cap=1 | content cap=1 | model=nvidia/nemotron-3.5-lightning:free
```

注意：test 模式下 `scrape` 只保留 1 条**新**线索（会覆盖 `raw_items.json`），已生成过或已采集过的 URL、已用过的 seed query 都不再重复采集，适合每天验证一条新内容；累积多条请用 production 模式。

## 人工审核工作流 (Review Queue)

默认抓取并规范化的新内容均为 `status="draft"`、`reviewed=false`、`seo.noindex=true`。通过以下命令进行人工审核发布：

```bash
# 1. 查看待审核与已发布清单
python -m local_worker.pipeline.run review --action list

# 2. 审核通过指定文章（要求字数 >= 300 词，自动转为 status=published, reviewed=true, noindex=false）
python -m local_worker.pipeline.run review --action approve --target example-buying-guide --reviewer editor1 --notes "Ready for index"

# 3. 驳回不合规内容
python -m local_worker.pipeline.run review --action reject --target example-buying-guide --notes "Low quality"
```

审核决策保存在 `build/data/review_state.json`，重新运行流水线不会覆盖已有人工审核状态。在全自动 CI 场景下，可追加 `--auto-approve` 参数自动通过符合门禁的文章。

## 内容生成配置

`content:` 段（`model`、`temperature`、`max_words`、`timeout_seconds`）与 `llm:` 段会合并为一份 LLM 配置，`llm:` 中的同名键优先；`enable` 也接受 `enabled` 写法，缺省为关闭。只有 `llm.enable` 为真且环境中存在 `OPENAI_API_KEY` / `GEMINI_API_KEY` / `LLM_API_KEY` 之一时才会调用模型，否则使用模板生成。

**备用免费模型**：主 provider 返回错误（400/429/超时等）时，会自动用 `llm.fallback_model` 再试一次。默认是 Groq 的 OpenAI 兼容接口（`https://api.groq.com/openai/v1` + `openai/gpt-oss-120b`，免费额度 8K tokens/分钟、20 万/天），只需在 `.env` 填 `GROQ_API_KEY`（[免费申请](https://console.groq.com/keys)，不需要绑卡）。换 provider 时改 `fallback_base_url` / `fallback_model` / `fallback_api_key_env` 三个键即可；fallback 不发送 OpenRouter 独有的 `reasoning` 参数。`fallback_api_key_env` 设为空字符串表示不需要 key，可指向任意 OpenAI 兼容端点（例如无 key 的 `https://text.pollinations.ai/openai` + `openai`，或本机 `http://127.0.0.1:11434/v1` + Ollama 模型）。`category` 为 `health`、`medical` 或 `wellness` 的条目会走健康内容提示词，并只允许使用 master DB 中处于启用状态的联盟短代码。

模型会同时返回 `title`，生成的条目优先用它作为标题（选题线索的标题常常只是站点名，例如「衛生福利部食品藥物管理署」）；去重 id 仍由源 URL + 线索标题派生，所以改标题不会造成重复生成。

**语言**：站点的目标读者是海外英文市场（US / UK / CA / AU，兼及 HK / TW 的英文读者），因此 `app.default_locale` 为 `en-US`，提示词要求模型输出英文标题（≤ 65 字符、含主关键词、不出现站点名）、120–155 字符的英文 summary，以及固定的英文章节：健康类 `## The Issue` / `## Biological Background` / `## Recommended Solution`，导购类 `## Overview & Key Features` / `## In-Depth Analysis` / `## Pros & Cons` / `## Buying Advice`。

**LLM 失败时的行为**：先尝试备用模型；两者都失败后，普通源（RSS / JSON / 动态页）会退回模板生成；`topic` 选题线索是纯 LLM 生成的，失败时**不写入** `content_items.json`（模板骨架是英文，写进去还会占住 id 导致永远不再重试），只记录 warning 并在下次运行 `content` 时自动重试。此时若没有新条目，`content_items.json` 不会被重写。

## SEO 输出

`build` 阶段会把 `config/settings.yaml` 的 `app.base_url` 作为 `--baseURL` 传给 Hugo，canonical、`og:url` 与 `sitemap.xml` 都用它拼绝对地址——**上线前把 `app.base_url` 改成真实域名**（`hugo.toml` 里的 `baseURL` 只是本地预览的占位值）。

`layouts/_default/baseof.html` 为每个页面输出：canonical（优先 `seo.canonical`）、`robots`（`draft` 或 `seo.noindex` 为真时 `noindex, nofollow`）、OpenGraph / Twitter 卡片，文章页额外输出 schema.org `Article` JSON-LD。页面 `lang` 取条目的 `locale`，回落到站点 `locale`（`en-US`）。`layouts/robots.txt` 输出带绝对地址的 `Sitemap:` 行。

导出时会把正文开头的 `# 标题` 去掉（由模板输出唯一的 `<h1>`），并删除 `content/posts/` 中已不在数据集里的 md（`_index.md` 保留），避免孤儿页面随站点上线。

## 数据源适配器配置

支持 `json_file`、`rss`、`topic_search`（搜索 API 选题发现）以及 `playwright`（无头浏览器动态抓取）：

```yaml
scraper:
  sources:
    - id: curated
      type: json_file
      enabled: true
      path: "config/curated-input.example.json"
    - id: tech_feed
      type: rss
      enabled: true
      url: "https://example.com/rss.xml"
    - id: topic_health_en
      type: topic_search
      enabled: true
      queries:
        - "condom size chart how to measure fit"
      num_results: 8
      default_category: "health"
      default_tags: ["topic", "health"]
    - id: dynamic_page
      type: playwright
      enabled: false
      url: "https://example.com/products"
      wait_selector: ".product-grid"
```

### 🔎 选题发现（topic_search）

`topic_search` 通过搜索 API（默认 Exa，`POST https://api.exa.ai/search`）按关键词检索选题，只取标题、URL 与短摘要作为写作线索，**不抓取、不复用第三方正文**。生成的条目会带上 `topic` 标签，`content` 阶段据此使用「原创写作」提示词，模板兜底也不会把检索摘要写进正文。

`scrape` 会读取 `content_items.json` 中已有的来源 URL、已用过的 seed query 和标题，并读取 `build/data/lead_history.json`（记录历次采集到的线索，即使还没跑 `content`）。因此连续点 `scrape` 也会继续往下走，不会反复拿到同一条。某个 query 已生成过文章后，整条 query 会被跳过；`max_items_per_query` 控制一个 query 一次最多取几条（默认 0 不限，项目配置设为 1）。`max_attempts` 限制单次运行最多发起多少次搜索请求。

需要设置 `EXA_API_KEY`（写入 `.env` 或环境变量，`scrape` 阶段会加载项目根目录的 `.env`）。它调用的是文档化的 API 端点，因此不受 robots.txt 约束；被 robots 禁止的页面仍然会被 `playwright` 适配器拒绝。

### 📡 RSS 源

| 名称 | URL |
| :--- | :--- |
|BBC Technology                 | https://feeds.bbci.co.uk/news/technology/rss.xml |
|Hacker News (Best)             | https://hnrss.org/best                            |
|TechCrunch                     | https://techcrunch.com/feed/                      |
|The Verge                      | https://www.theverge.com/rss/index.xml            |

### 📄 JSON API

| 名称 | URL |
| :--- | :--- |
|JSONPlaceholder Posts                | https://jsonplaceholder.typicode.com/posts
|Hacker News Top Stories              | https://hacker-news.firebaseio.com/v0/topstories.json
|DummyJSON Products                   | https://dummyjson.com/products

### 🌐 Dynamic Page (需要 Playwright)
| 名称 | URL | wait_selector |
| :--- | :--- | :---: |

|Quotes to Scrape (JS)  | https://quotes.toscrape.com/js/         | .quote
|Books to Scrape        | https://books.toscrape.com/             | .product_pod
|SPA Quotes (scroll)    | https://quotes.toscrape.com/scroll      | .quote


## 测试与代码规范

```bash
uv run pytest 01-local-worker/tests
uv run ruff check 01-local-worker
```

依赖由仓库根目录的 uv workspace 统一管理（`uv sync` 安装，`uv.lock` 锁定版本）。只在该目录内运行 pytest 时，先 `cd` 到仓库根目录或用 `uv run --project .. pytest tests`。
