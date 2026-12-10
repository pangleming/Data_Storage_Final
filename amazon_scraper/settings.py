"""Scrapy 配置 —— 支持本地模式与 Redis 分布式模式。

模式选择通过环境变量 ``AMAZON_USE_REDIS`` 控制：
- 设置为 ``1`` / ``true``：启用 scrapy-redis 分布式队列 + Redis 去重，
  ASIN 由 ``push_asins.py`` 推入 Redis 队列 ``amazon:asin_queue``，
  多个爬虫进程/多机可同时消费，天然支持断点续爬。
- 未设置或为空：本地模式，从 ``data/test/product/asins.txt`` 读取 ASIN，
  适合单机小规模测试（如 1000 条）。

代理池通过环境变量 ``AMAZON_PROXY_FILE`` 指定代理列表文件路径
（每行一个代理，格式 ``http://user:pass@host:port`` 或 ``host:port``）。
未设置则不使用代理（单 IP，高并发会触发风控，仅适合小批量测试）。
"""
import os
from pathlib import Path

BOT_NAME = "amazon_scraper"

# 项目根目录（本文件位于 <项目根>/amazon_scraper/settings.py），
# 所有运行时产物统一落在 <项目根>/data 下，避免依赖执行时的当前目录。
PROJECT_ROOT = Path(__file__).resolve().parents[1]

SPIDER_MODULES = ["amazon_scraper.spiders"]
NEWSPIDER_MODULE = "amazon_scraper.spiders"

# Amazon 的 robots.txt 禁止 /dp 路径，本任务面向商品元数据采集，按需关闭
ROBOTSTXT_OBEY = False

# 交给 curl_cffi 的浏览器指纹统一生成 User-Agent，避免 UA 与 sec-ch-ua 不一致被识别
USER_AGENT = None

# 通过 curl_cffi 模拟 Chrome 的 TLS/HTTP2 指纹，规避 Amazon 的风控拦截
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
DOWNLOAD_HANDLERS = {
    "http": "scrapy_impersonate.ImpersonateDownloadHandler",
    "https": "scrapy_impersonate.ImpersonateDownloadHandler",
}

DEFAULT_REQUEST_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

# ============================ 分布式 / Redis 配置 ============================
USE_REDIS = os.environ.get("AMAZON_USE_REDIS", "").lower() in ("1", "true", "yes")
REDIS_URL = os.environ.get("AMAZON_REDIS_URL", "redis://127.0.0.1:6379/0")

if USE_REDIS:
    # 调度器：把待爬请求持久化到 Redis，支持断点续爬 + 多机共享
    SCHEDULER = "scrapy_redis.scheduler.Scheduler"
    SCHEDULER_PERSIST = True          # 爬虫关闭后保留队列，下次继续
    SCHEDULER_QUEUE_CLASS = "scrapy_redis.queue.SpiderPriorityQueue"
    # 去重过滤器：基于 Redis 的请求指纹去重，多进程共享
    DUPEFILTER_CLASS = "scrapy_redis.dupefilter.RFPDupeFilter"
    # Spider 从这个 Redis key 消费 ASIN 请求
    REDIS_START_URLS_KEY = "amazon:asin_queue"
    # 队列空时是否阻塞等待新任务（分布式下建议 True）
    SCHEDULER_IDLE_BEFORE_CLOSE = 10

# ============================ 并发 / 限速 ============================
# 默认值针对"单 IP 无代理"场景较保守，避免触发 Amazon 风控。
# 有代理池时建议通过 -s 覆盖放大：
#   -s CONCURRENT_REQUESTS=32 -s CONCURRENT_REQUESTS_PER_DOMAIN=16 -s DOWNLOAD_DELAY=0.3
CONCURRENT_REQUESTS = 4
CONCURRENT_REQUESTS_PER_DOMAIN = 2
DOWNLOAD_DELAY = 1.0
RANDOMIZE_DOWNLOAD_DELAY = True
# AutoThrottle 会根据响应情况自动调整并发，避免瞬时打满
AUTOTHROTTLE_ENABLED = True
AUTOTHROTTLE_START_DELAY = 1
AUTOTHROTTLE_MAX_DELAY = 10
AUTOTHROTTLE_TARGET_CONCURRENCY = 2.0

# ============================ 中间件 / 管道 ============================
DOWNLOADER_MIDDLEWARES = {
    # 代理轮换：每个请求换一个代理 IP
    "amazon_scraper.middlewares.ProxyRotationMiddleware": 350,
}

ITEM_PIPELINES = {
    # 原始 HTML gzip 落盘：按 ASIN 分目录存储，便于后续重跑解析
    "amazon_scraper.pipelines.RawHtmlPipeline": 100,
}

# 原始 HTML 落盘目录（<项目根>/data/raw_html）
RAW_HTML_DIR = os.environ.get(
    "AMAZON_RAW_HTML_DIR",
    str(PROJECT_ROOT / "data" / "raw_html"),
)
# 代理列表文件路径
PROXY_FILE = os.environ.get("AMAZON_PROXY_FILE", "")

# ============================ 重试 / 超时 ============================
COOKIES_ENABLED = True
RETRY_ENABLED = True
RETRY_TIMES = 3
RETRY_HTTP_CODES = [403, 418, 429, 500, 502, 503, 504]
DOWNLOAD_TIMEOUT = 30

# 验证码 / 空页重试上限（超过则记为失败，不再重试）
MAX_CAPTCHA_RETRY = 2

FEED_EXPORT_ENCODING = "utf-8"
LOG_LEVEL = "INFO"
