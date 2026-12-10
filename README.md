# Amazon 商品元数据爬虫（四人并行分片版）

从 25.3 万个去重 ASIN 中爬取 Amazon 商品页元数据（标题、年份、导演、演员、片长、格式、评分等），
产出 `products_pN.jsonl`，供后续 ETL 与 IMDb 匹配使用。

ASIN 已按行号取模切成 4 份，**四个人各跑一份，互不干扰**。每人进度独立保存在本地，断网、休眠、关机都能续爬。

## 目录结构

```
shared/
├── scrapy.cfg
├── requirements.txt
├── run.bat              # Windows 启动脚本
├── run.sh               # macOS / Linux 启动脚本
├── amazon_scraper/      # 爬虫代码
│   ├── settings.py      # 并发、重试、落盘等配置
│   ├── middlewares.py   # 代理轮换（本任务不用代理，可忽略）
│   ├── pipelines.py     # 原始 HTML gzip 落盘
│   └── spiders/amazon_product.py
├── asins/               # 已切好的分片，每人一份
│   ├── asins_p1.txt     # 63265 条
│   ├── asins_p2.txt     # 63265 条
│   ├── asins_p3.txt     # 63265 条
│   └── asins_p4.txt     # 63264 条
├── data/                # 运行产物（自动生成，不进 git）
│   ├── full/product/products_pN.jsonl
│   └── raw_html/        # 原始 HTML（每人约 3~4 GB）
└── jobs/                # 断点目录（自动生成，绝对不要删）
```

## 一、准备环境（只需做一次）

推荐 **Python 3.12**（3.13 也可以）。若在 3.14 上 `curl_cffi` 装不上，换 3.12 即可。

### Windows（PowerShell 或 CMD）

```bat
cd shared
python -m venv .venv
.venv\Scripts\python -m pip install -U pip
.venv\Scripts\pip install -r requirements.txt
```

### macOS / Linux

```bash
cd shared
python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -r requirements.txt
```

装完自检（应输出 `amazon_product`）：

```bat
.venv\Scripts\python -m scrapy list
```

```bash
.venv/bin/python -m scrapy list
```

## 二、领编号，启动

四人各领一个编号 **1 / 2 / 3 / 4**，只跑自己那份：

| 系统            | 命令（示例：编号 1）  |
| ------------- | ------------ |
| Windows       | `run.bat 1`  |
| macOS / Linux | `./run.sh 1` |

脚本已配置好全部参数，等价于：

```
-a asins_file=asins/asins_p1.txt          # 只爬自己的分片
-s JOBDIR=jobs/p1                         # 断点进度存这里
-s CONCURRENT_REQUESTS=16                 # 单 IP 保守并发
-s DOWNLOAD_DELAY=0.4
-o data/full/product/products_p1.jsonl    # 输出追加写，不覆盖
```

预计每人 5\~7 小时（约 6.3 万页 ÷ 3\~4 页/秒）。

## 三、断网 / 关机 / 休眠后如何恢复

**原封不动再执行一次同一条命令即可**（如 `run.bat 1`）：

- 已爬过的 ASIN 会被 `jobs/p1` 里的去重指纹自动跳过；
- 没爬完的请求会从断点继续；
- 输出文件是追加写，新数据接在旧数据后面。

三条铁律：

1. **不要删** **`jobs/`** **目录** —— 删了进度归零。
2. **不要去掉** **`JOBDIR`** **参数自己手敲命令** —— 会整份重爬。
3. **不要跑别人的编号** —— 会和别人重复爬同一批 ASIN。

## 四、查看进度

已爬条数（两个平台都能用）：

```bash
python -c "print(sum(1 for _ in open('data/full/product/products_p1.jsonl',encoding='utf-8')))"
```

各类结果统计（`success` 为成功条数，`False` 为失败条数）：

```bash
python -c "import json,collections;print(collections.Counter(json.loads(l).get('success') for l in open('data/full/product/products_p1.jsonl',encoding='utf-8')))"
```

失败原因分布（`movie_reason` / `http_status` 可看出 404、captcha 等）：

```bash
python -c "import json,collections;print(collections.Counter((json.loads(l).get('movie_reason'),json.loads(l).get('http_status')) for l in open('data/full/product/products_p1.jsonl',encoding='utf-8') if not json.loads(l).get('success')))"
```

## 五、跑完后提交产物

每人交回两样东西：

1. **元数据**：`data/full/product/products_pN.jsonl`
2. **原始 HTML**（溯源/重解析用）：
   - Windows：右键 `data\raw_html` → 压缩为 zip
   - macOS：`tar -czf raw_html_p1.tar.gz data/raw_html`

> `data/` 已被 `.gitignore` 排除，不要直接提交进 git（体积太大），用网盘/微信群文件回传即可。

## 六、注意事项

- **四个人必须使用不同的网络出口 IP**。如果大家都开着同一个 Clash/机场节点，Amazon 看到的仍是同一个 IP，验证码率会暴涨（等于没并行）。建议**关掉代理直连家里宽带**，并各自确认出口 IP 不同：
  ```Shell
  curl https://api.ipify.org
  ```
- **不要设置** `AMAZON_PROXY_FILE` 环境变量；本项目目录里没有 `proxies.txt`，直连即可。
- 遇到个别 ASIN 返回验证码（日志出现 captcha）属正常，爬虫会自动重试，失败会记录为对应 status，不影响整体。
- 控制台中文乱码不影响运行（脚本已强制 UTF-8）。
- 约 10% 的 ASIN 是已下架商品（404），任何方式都拿不到元数据，会被记为失败并在 ETL 阶段按比例统计。

