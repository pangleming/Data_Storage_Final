"""按 ASIN 列表抓取 Amazon 商品详情页元数据。

支持两种运行模式（由环境变量 ``AMAZON_USE_REDIS`` 控制）：

- **本地模式**（默认）：从 ``-a asins_file=asins/asins_pN.txt`` 指定的
  分片文件读取 ASIN（四人并行时每人一份），单机爬取。
- **Redis 分布式模式**：ASIN 由 ``push_asins.py`` 推入 Redis 队列
  ``amazon:asin_queue``，多个爬虫进程/多机共享消费，支持断点续爬。

支持两种页面模板：
1. 零售商品页（实体影碟 DVD / Blu-ray / VHS 等）：含 ``#productTitle``，
   走 :meth:`parse_product`。
2. Prime Video 流媒体数字版详情页：不含 ``#productTitle``，标题/年份/演职
   人员等嵌在 ``application/ld+json`` 与 ``og:*`` meta 中，走
   :meth:`parse_video`。
"""
import json
import random
import re
from datetime import datetime, timezone
from pathlib import Path

import scrapy
from scrapy.http import Response

from amazon_scraper.settings import USE_REDIS

# Redis 模式下继承 RedisSpider（从 Redis 队列消费 ASIN），否则用普通 Spider
BaseSpider = scrapy.Spider
if USE_REDIS:
    try:
        from scrapy_redis.spiders import RedisSpider

        BaseSpider = RedisSpider
    except ImportError:  # pragma: no cover
        BaseSpider = scrapy.Spider

DEFAULT_ASINS_FILE = (
    Path(__file__).resolve().parents[2] / "asins" / "asins.txt"
)

# 用于轮换的浏览器指纹（curl_cffi 支持的 impersonate 版本），随机选择以增加指纹多样性
_FINGERPRINTS = [
    "chrome", "chrome120", "chrome124", "chrome131",
    "edge", "edge101", "safari", "safari17_0",
]


class AmazonProductSpider(BaseSpider):
    name = "amazon_product"
    allowed_domains = ["amazon.com"]

    # Redis 队列 key（仅 Redis 模式生效）；push_asins.py 把 ASIN JSON 推到这里
    if USE_REDIS:
        redis_key = "amazon:asin_queue"

    def __init__(self, asins_file: str | None = None, *args, **kwargs):
        """初始化爬虫。

        - 本地模式：加载 ASIN 列表文件。
        - Redis 模式：不预加载，由 ``start`` 从 Redis 队列消费。

        :param asins_file: 可选，ASIN 列表文件路径（每行一个 ASIN）。
            本地模式下必须通过 ``-a asins_file=asins/asins_pN.txt`` 指定
            自己负责的分片（N=1..4）；漏传会直接报错退出。
        """
        super().__init__(*args, **kwargs)
        self.asins: list[str] = []
        # session cookie 热身结果（首次请求时懒加载），让 Prime Video 页返回
        # 服务端渲染的影片数据而非登录墙
        self._session_cookies: dict[str, str] | None = None
        if not USE_REDIS:
            path = Path(asins_file) if asins_file else DEFAULT_ASINS_FILE
            if not path.exists():
                raise SystemExit(
                    f"找不到 ASIN 文件: {path}\n"
                    "请用 -a asins_file=asins/asins_pN.txt 指定自己负责的分片（N=1~4），"
                    "或直接使用 run.bat / run.sh 并传入编号。"
                )
            self.asins = [
                line.strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.logger.info("loaded %d asins from %s", len(self.asins), path)
        else:
            self.logger.info("Redis mode: consuming ASINs from queue %s", self.redis_key)

    def _warm_up_session(self) -> dict[str, str]:
        """热身：先请求一个已知零售商品页拿到 session-id 等 cookie。

        Prime Video 详情页对未带 session 的请求返回登录墙（无影片数据）；
        先访问任意商品页拿到 ``session-id`` cookie 后，再请求详情页就能拿到
        服务端渲染的影片数据。

        用 curl_cffi 直接发请求（与 scrapy-impersonate 同一引擎），走代理文件
        中的第一个代理。失败时返回空 dict，不阻断主流程。

        :return: 热身得到的 cookie dict；失败返回空 dict。
        """
        try:
            from curl_cffi import requests as cffi_requests
        except ImportError:
            return {}
        # 取代理文件中的第一个代理用于热身
        proxy_url = None
        proxy_file = self.settings.get("PROXY_FILE", "")
        if proxy_file and Path(proxy_file).exists():
            for line in Path(proxy_file).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    proxy_url = line if line.startswith(("http://", "https://")) else f"http://{line}"
                    break
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        try:
            r = cffi_requests.get(
                "https://www.amazon.com/dp/B000063W1R",
                impersonate="chrome",
                proxies=proxies,
                timeout=20,
            )
            cookies = dict(r.cookies)
            self.logger.info(
                "session warm-up done: %d cookies (%s)",
                len(cookies), ",".join(list(cookies.keys())[:6]),
            )
            return cookies
        except Exception as e:
            self.logger.warning("session warm-up failed: %s", e)
            return {}

    def _build_request(self, asin: str, retry: int = 0) -> scrapy.Request:
        """构造一个 ASIN 的详情页请求。

        - ``meta["impersonate"]``：随机选择一个浏览器指纹，交给
          scrapy-impersonate 模拟对应 TLS/HTTP2 指纹，绕过 Amazon 风控；
        - ``cookies``：强制返回美元价格与英文页面，并带上热身拿到的
          session-id，使 Prime Video 页返回服务端渲染数据；
        - ``meta["asin"]`` / ``meta["retry"]``：供解析与重试逻辑使用。

        :param asin: Amazon 商品 ID。
        :param retry: 已重试次数（验证码/空页时递增）。
        :return: 构造好的 scrapy.Request。
        """
        # 懒加载 session cookie：只热身一次
        if self._session_cookies is None:
            self._session_cookies = self._warm_up_session()
        cookies = {"i18n-prefs": "USD", "lc-main": "en_US"}
        cookies.update(self._session_cookies or {})
        return scrapy.Request(
            f"https://www.amazon.com/dp/{asin}",
            callback=self.parse_product,
            errback=self.parse_error,
            meta={
                "asin": asin,
                "impersonate": random.choice(_FINGERPRINTS),
                "retry": retry,
            },
            cookies=cookies,
        )

    async def start(self):
        """Scrapy 2.13+ 的起始请求生成器。

        - Redis 模式：调用父类（RedisSpider）的 ``start_requests`` 从
          Redis 队列消费（通过 :meth:`make_request_from_data` 构造请求）；
        - 本地模式：从 ``self.asins`` 逐个构造请求。
        """
        if USE_REDIS:
            # RedisMixin.start_requests -> next_requests 从 redis 弹出数据
            for req in self.start_requests():
                yield req
        else:
            for asin in self.asins:
                yield self._build_request(asin)

    def make_request_from_data(self, data):
        """Redis 模式：从 Redis 队列取出的数据构造请求。

        队列里每条数据是 JSON，形如 ``{"asin": "B000xxx"}``，也兼容纯字符串
        ASIN。取出后用 :meth:`_build_request` 构造带指纹的请求。

        :param data: Redis 弹出的原始字节数据。
        :return: scrapy.Request。
        """
        text = data.decode("utf-8", errors="ignore").strip()
        try:
            obj = json.loads(text)
            asin = obj["asin"] if isinstance(obj, dict) else str(obj)
        except (json.JSONDecodeError, KeyError, TypeError):
            asin = text
        asin = asin.strip()
        if not asin:
            return None
        return self._build_request(asin)

    # 影视类商品的"Product information"详情表中常见的 label
    _MOVIE_LABELS = {
        "actors",
        "director",
        "release date",
        "release_date",
        "format",
        "media type",
        "media format",
        "run time",
        "runtime",
        "studio",
        "language",
        "subtitles",
        "region",
        "aspect ratio",
        "number of discs",
        "color",
        "contributors",
        "nr of discs",
        "genre",
        "audio",
    }

    # 用于判断是否为影视类商品的关键词
    _MOVIE_CATEGORY_KEYWORDS = ("movies & tv", "movies", "tv", "television")
    _MOVIE_FORMAT_KEYWORDS = (
        "dvd",
        "blu-ray",
        "blu ray",
        "vhs",
        "4k",
        "ultra hd",
        "streaming",
    )

    @staticmethod
    def _first(response: Response, *selectors: str) -> str | None:
        """按顺序尝试多个选择器，返回第一个非空的文本值。

        选择器以 ``/`` 或 ``(`` 开头时按 XPath 处理，否则按 CSS 处理。
        所有结果会做空白字符归一化（``\\s+`` -> 单个空格），跳过空字符串。

        :param response: Scrapy 响应对象。
        :param selectors: 一个或多个 CSS/XPath 选择器，按优先级排列。
        :return: 第一个命中的非空字符串；全部未命中返回 ``None``。
        """
        for selector in selectors:
            query = response.xpath if selector.startswith(("/", "(")) else response.css
            values = query(selector).getall()
            for value in values:
                cleaned = re.sub(r"\s+", " ", value).strip()
                if cleaned:
                    return cleaned
        return None

    @classmethod
    def _extract_detail_bullets(cls, response: Response) -> dict[str, str]:
        """从详情区抽取 label -> value。"""
        items: dict[str, str] = {}

        # 1) 新版：#detailBullets_feature_div 下的 <li>，第一个 span 是 label，最后一个 span 是 value
        for li in response.css("#detailBullets_feature_div li"):
            spans = [
                re.sub(r"\s+", " ", s).strip(" :\t\n\u200f\u200e")
                for s in li.css("span::text").getall()
                if s and s.strip()
            ]
            if len(spans) >= 2:
                key = spans[0].lower().rstrip(":")
                value = spans[-1].strip()
                if key and value:
                    items[key] = value

        # 2) productOverview 的 a-color-secondary 标签行（label + 相邻值）
        for label in response.css("#productOverview_feature_div span.a-color-secondary"):
            key = re.sub(r"\s+", " ", label.css("::text").get("")).strip().lower().rstrip(":")
            value = label.xpath("following-sibling::span[1]//text()").getall()
            value = re.sub(r"\s+", " ", " ".join(value)).strip()
            if key and value and key not in items:
                items[key] = value

        # 3) 兜底：productOverview / productDetails 表格 th/td
        for table_css in (
            "#productOverview_feature_div table",
            "#productDetails_detailBullets_sections1",
            "#productDetails_techSpec_section_1",
            "#productDetails_db_sections",
        ):
            for tr in response.css(f"{table_css} tr"):
                key = " ".join(tr.css("th *::text").getall()).strip().lower().rstrip(":")
                value = " ".join(tr.css("td *::text").getall()).strip()
                if key and value and key not in items:
                    items[key] = value

        # 4) 老页面：#productDescription 里的 label/value 对（span.a-text-bold + 相邻 span）
        #    部分早期商品把 Genre / Release Date / Media Type 写在商品描述区，
        #    格式如 <span class="a-text-bold">Release Date: </span><span>5-DEC-2006</span>
        for label in response.css("#productDescription span.a-text-bold"):
            key = re.sub(r"\s+", " ", label.css("::text").get("")).strip().lower().rstrip(":")
            value = " ".join(label.xpath("following-sibling::span[1]//text()").getall())
            value = re.sub(r"\s+", " ", value).strip()
            if key and value and key not in items:
                items[key] = value

        # 只保留影视相关字段
        return {k: v for k, v in items.items() if k in cls._MOVIE_LABELS}

    @staticmethod
    def _split_actors(raw: str) -> list[str]:
        """把详情表里的演员字符串拆成人名列表。

        Amazon 详情表的 ``Actors`` 字段用逗号、分号或 ``and`` 分隔多人，
        例如 ``"Bela Lugosi, Jack Haley and Jean Parker"``。

        :param raw: 原始演员字符串；为空时返回空列表。
        :return: 去空白后的人名列表。
        """
        if not raw:
            return []
        # Amazon 用逗号、分号、"and" 分隔演员
        parts = re.split(r"[,;]|\band\b", raw)
        return [p.strip(" .\t\n") for p in parts if p.strip(" .\t\n")]

    @staticmethod
    def _parse_year(raw: str) -> int | None:
        """从任意字符串中提取 19xx/20xx 年份。

        :param raw: 可能包含年份的字符串（如 ``"September 20, 2011"``）。
        :return: 4 位年份整数；找不到返回 ``None``。
        """
        if not raw:
            return None
        m = re.search(r"(19|20)\d{2}", raw)
        return int(m.group(0)) if m else None

    @staticmethod
    def _parse_iso8601_duration(raw: str) -> str | None:
        """把 ISO 8601 时长（如 ``PT1H29M``）转成可读字符串 ``1h 29m``。

        Prime Video 的 ``og:video:duration`` / ld+json 的 ``duration``
        使用 ISO 8601 时长格式。只解析 H/M/S，其他单位忽略。

        :param raw: ISO 8601 时长字符串，例如 ``"PT1H29M5S"``。
        :return: 形如 ``"1h 29m 5s"`` 的字符串；无法解析返回 ``None``。
        """
        if not raw:
            return None
        m = re.match(r"^P(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", raw.strip())
        if not m or not m.groups():
            return None
        parts = []
        h, mi, s = m.groups()
        if h:
            parts.append(f"{h}h")
        if mi:
            parts.append(f"{mi}m")
        if s:
            parts.append(f"{s}s")
        return " ".join(parts) or None

    @classmethod
    def _clean_title(cls, raw_title: str, fmt: str | None) -> tuple[str, int | None]:
        """清洗标题：去掉格式/套装/季数等商品后缀，提取年份。"""
        if not raw_title:
            return "", None
        title = raw_title.strip()

        # 1) 先从标题里抽出可能的年份 (1997)，用于 IMDb 匹配
        year = None
        year_match = re.search(r"\((19|20)\d{2}\)", title)
        if year_match:
            year = int(year_match.group(0).strip("()"))

        # 2) 去掉所有 (...) 和 [...] 括号内容（格式、版本、年份都清掉）
        title = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*", " ", title)

        # 3) 去掉尾部的载体/套装/季数等商品修饰词（不区分大小写）
        suffix_patterns = [
            r"\s*-\s*Season\s+\d+.*$",
            r"\s*:\s*Season\s+\d+.*$",
            r"\s*-\s*The Complete (Series|Collection|Seasons).*$",
            r"\s*:\s*The Complete (Series|Collection|Seasons).*$",
            r"\s*The Complete (Series|Collection|Seasons)\b.*$",
            r"\s*-\s*The (Complete|Ultimate|Collector's|Special|Anniversary) (Edition|Collection).*$",
            r"\s*\(?\b(DVD|Blu-?ray|VHS|4K|Ultra HD|Digital Copy|UV|Vudu|Multi-Format|Import|NTSC|Widescreen|Full Screen|Unrated|Rated|Remastered|Anniversary Edition|Special Edition|Collector's Edition|Director's Cut|S\.A\.V\.E\.)\b\)?\s*$",
            r"\s+\b(DVD|Blu-?ray|VHS|4K|Ultra HD|Digital Copy|UV|Vudu|Multi-Format|Import|NTSC|Widescreen|Full Screen|Unrated|Rated|Remastered|S\.A\.V\.E\.)\s*$",
            r"\s*-\s*(Dubbed|Subtitled|Widescreen|Fullscreen).*$",
        ]
        for pat in suffix_patterns:
            title = re.sub(pat, " ", title, flags=re.IGNORECASE)

        # 4) 去掉常见的 "- Widescreen Edition" 类后缀
        for suffix in (
            "widescreen edition",
            "full screen edition",
            "fullscreen edition",
            "collector's edition",
            "special edition",
            "anniversary edition",
        ):
            title = re.sub(rf"\s*-\s*{re.escape(suffix)}$", "", title, flags=re.IGNORECASE)

        title = re.sub(r"\s+", " ", title).strip(" -:\t\n.,")

        # 5) 若格式已知，去掉标题末尾残留的格式词
        if fmt:
            for tok in fmt.split(","):
                tok = tok.strip().lower()
                if tok:
                    title = re.sub(rf"\s+{re.escape(tok)}$", "", title, flags=re.IGNORECASE)

        return title.strip(), year

    @classmethod
    def _is_movie(cls, category: str | None, fmt: str | None) -> tuple[bool, str | None]:
        """判断商品是否为影视类，返回 (是否电影, 判断依据)。"""
        cat_l = (category or "").lower()
        for kw in cls._MOVIE_CATEGORY_KEYWORDS:
            if kw in cat_l:
                return True, f"category:{kw}"
        fmt_l = (fmt or "").lower()
        for kw in cls._MOVIE_FORMAT_KEYWORDS:
            if kw in fmt_l:
                return True, f"format:{kw}"
        return False, None

    @classmethod
    def _is_video_page(cls, response: Response) -> bool:
        """判断响应是否为 Prime Video 流媒体详情页。

        Prime Video 详情页（带有效 session 时）有两种服务端渲染形态，判定条件
        满足任一即可：
        - ``og:type`` 包含 ``video``；
        - 存在 ``og:video`` meta；
        - ``application/ld+json`` 中含 Movie/TVSeries/VideoObject 节点；
        - 存在 ``h1[data-automation-id="title"]``（Prime Video 新版模板的标题元素）；
        - 存在 ``data-automation-id="imdb-rating-badge"``（Prime Video 专属 IMDb 评分徽标）。

        :param response: Scrapy 响应对象。
        :return: 是 Prime Video 页返回 ``True``，否则 ``False``。
        """
        if response.css("#productTitle"):
            return False
        if response.css('h1[data-automation-id="title"]'):
            return True
        if response.css('[data-automation-id="imdb-rating-badge"]'):
            return True
        og_type = response.css('meta[property="og:type"]::attr(content)').get("")
        if "video" in og_type.lower():
            return True
        if response.css('meta[property="og:video"]').get() is not None:
            return True
        ld = cls._extract_ld_json_movie(response)
        return bool(ld.get("name"))

    @classmethod
    def _extract_ld_json_movie(cls, response: Response) -> dict:
        """从页面 ``application/ld+json`` 脚本中抽取影视结构化数据。

        Prime Video 详情页通常嵌入 schema.org 的 Movie/TVSeries/VideoObject
        JSON-LD，其中 ``name`` / ``director`` / ``actor`` /
        ``datePublished`` / ``duration`` 字段比 DOM 文本更稳定。

        :param response: Scrapy 响应对象。
        :return: 包含 name / director / actors / datePublished / duration
            / imdbRating 的字典；未找到返回空 dict。
        """
        result: dict = {}
        for script in response.css('script[type="application/ld+json"]::text').getall():
            try:
                data = json.loads(script)
            except (json.JSONDecodeError, TypeError):
                continue
            # 处理 @graph 列表
            nodes = data.get("@graph") if isinstance(data, dict) else None
            candidates = [data] if isinstance(data, dict) else []
            if isinstance(nodes, list):
                candidates.extend(nodes)
            for node in candidates:
                if not isinstance(node, dict):
                    continue
                ntype = node.get("@type")
                types = set(ntype) if isinstance(ntype, list) else {str(ntype)}
                if not (types & {"Movie", "TVSeries", "TVEpisode", "VideoObject", "Clip"}):
                    continue
                result.setdefault("name", node.get("name"))
                result.setdefault("datePublished", node.get("datePublished"))
                result.setdefault("duration", node.get("duration"))
                # director: 可能是 dict {name} 或 list
                director = node.get("director")
                if director:
                    if isinstance(director, list):
                        result["director"] = ", ".join(
                            d.get("name", "") for d in director if isinstance(d, dict)
                        ) or result.get("director")
                    elif isinstance(director, dict):
                        result["director"] = director.get("name")
                    elif isinstance(director, str):
                        result["director"] = director
                # actor: 通常是 list of dict
                actors = node.get("actor")
                if actors and isinstance(actors, list):
                    names = [
                        a.get("name")
                        for a in actors
                        if isinstance(a, dict) and a.get("name")
                    ]
                    if names:
                        result["actors"] = names
                # aggregateRating -> IMDb / Amazon 评分
                rating = node.get("aggregateRating")
                if isinstance(rating, dict):
                    rv = rating.get("ratingValue")
                    if rv is not None:
                        try:
                            result["rating"] = float(rv)
                        except (TypeError, ValueError):
                            pass
                # 只取第一个命中的结构化节点即可
                if result.get("name"):
                    return result
        return result

    def parse_video(self, response: Response):
        """解析 Prime Video 流媒体详情页并产出影视元数据。

        Prime Video 有两种服务端渲染形态，本方法按优先级抽取：
        1. ``application/ld+json`` 结构化节点（部分老页面）；
        2. ``og:*`` meta 标签；
        3. 新版 ``data-automation-id`` / ``data-testid`` 模板：
           - 标题：``h1[data-automation-id="title"]``
           - IMDb 评分：``[data-automation-id="imdb-rating-badge"]`` 的
             ``aria-label``（如 ``"IMDb Rating 5.5"``）
           - 年份：IMDb 徽标后的 4 位数字
           - 时长：``[aria-label^="Runtime"]`` 的 ``aria-label``
             （如 ``"Runtime 1 h 29 min"``）
           - 导演 / 演员：``[data-testid="metadata-row"]`` 与
             ``[data-testid="cast-title"]`` 下的链接文本。

        :param response: Prime Video 详情页响应。
        :yields: 一条包含完整影视字段的 dict，``success=True``。
        """
        asin = response.meta["asin"]
        ld = self._extract_ld_json_movie(response)

        # ---- 标题：ld+json > og:title > h1[data-automation-id=title] > h1 ----
        title = ld.get("name") or self._first(
            response,
            'meta[property="og:title"]::attr(content)',
            'h1[data-automation-id="title"]::text',
            "#aiv-content-title::text",
            "h1::text",
        )
        if title:
            title = re.sub(r"\s*[:：]\s*(观看|租借|Buy|Rent|Watch).*$", "", title, flags=re.IGNORECASE)
            title = title.strip()

        # ---- IMDb 评分徽标：aria-label="IMDb Rating 5.5" ----
        imdb_badge = response.css(
            '[data-automation-id="imdb-rating-badge"]::attr(aria-label)'
        ).get("")
        imdb_rating = None
        imdb_match = re.search(r"([\d.]+)", imdb_badge)
        if imdb_match:
            try:
                imdb_rating = float(imdb_match.group(1))
            except ValueError:
                imdb_rating = None

        # ---- 年份：ld+json > release-year-badge > og > 标题内 ----
        date_published = ld.get("datePublished")
        year = self._parse_year(date_published) if date_published else None
        if not year:
            # <span data-automation-id="release-year-badge" aria-label="Released 1983">1983</span>
            ry = response.css(
                '[data-automation-id="release-year-badge"]::attr(aria-label)'
            ).get("")
            year = self._parse_year(ry)
        if not year:
            og_year = response.css(
                'meta[property="og:video:release_year"]::attr(content)'
            ).get()
            year = self._parse_year(og_year or "")

        # ---- 时长：ld+json > og > runtime-badge ----
        duration = ld.get("duration") or response.css(
            'meta[property="og:video:duration"]::attr(content)'
        ).get()
        run_time = self._parse_iso8601_duration(duration)
        if not run_time:
            rt_aria = response.css(
                '[data-automation-id="runtime-badge"]::attr(aria-label)'
            ).get("")
            m = re.search(r"Runtime\s+(.+)", rt_aria)
            if m:
                run_time = m.group(1).strip()

        # ---- 导演：data-testid="metadata-row" 中含 "Director" 的行 ----
        director = ld.get("director")
        if not director:
            for row in response.css('[data-testid="metadata-row"]'):
                label = " ".join(row.css('::text').getall()).strip().lower()
                if "director" in label:
                    names = [a.strip() for a in row.css('a::text').getall() if a.strip()]
                    if names:
                        director = ", ".join(names)
                    break

        # ---- 演员：data-testid="cast-texts" 下的链接文本（每个 span 含一名演员）----
        actors = ld.get("actors") or []
        if not actors:
            actors = [
                a.strip()
                for a in response.css('[data-testid="cast-texts"] a::text').getall()
                if a.strip()
            ]
        seen = set()
        actors = [a for a in actors if not (a in seen or seen.add(a))]

        # Amazon 评分（ld+json 的 aggregateRating）
        rating = ld.get("rating")
        # 若只有 IMDb 评分，把它放到 rating 字段便于统一展示
        if rating is None:
            rating = imdb_rating

        # 标题清洗 + 年份兜底（从标题里抽 (1983)）
        title_clean, year_from_title = self._clean_title(title, None)
        year = year or year_from_title

        # Prime Video 一定是影视类
        is_movie, movie_reason = True, "prime_video"

        yield {
            "asin": asin,
            "url": response.url,
            "success": True,
            "is_movie": is_movie,
            "movie_reason": movie_reason,
            "category": "Prime Video",
            "format": "Streaming",
            "title": title,
            "title_clean": title_clean,
            "year": year,
            "release_date": date_published,
            "director": director,
            "actors": actors,
            "studio": None,
            "run_time": run_time,
            "language": None,
            "subtitles": None,
            "color": None,
            "aspect_ratio": None,
            # ---- 通用字段 ----
            "brand": None,
            "price": None,
            "currency": None,
            "rating": rating,
            "imdb_rating": imdb_rating,
            "review_count": None,
            "availability": None,
            "image_url": self._first(
                response,
                'meta[property="og:image"]::attr(content)',
            ),
            "feature_bullets": [],
            "http_status": response.status,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            # RawHtmlPipeline 通过该字段把原始 HTML 落盘
            "_response": response,
        }

    def parse_product(self, response: Response):
        """零售商品页（DVD/Blu-ray/VHS 等实体影碟）的解析入口。

        若页面不含 ``#productTitle``，先判定是否为 Prime Video 流媒体页：
        是则转交 :meth:`parse_video`；否则按验证码/空页处理。

        :param response: Amazon 商品详情页响应。
        :yields: 一条包含完整商品/影视字段的 dict。
        """
        asin = response.meta["asin"]
        title = self._first(response, "#productTitle::text")

        # 无 #productTitle 时，先判断是不是 Prime Video 流媒体页（另一种合法模板）
        if not title:
            if self._is_video_page(response):
                yield from self.parse_video(response)
                return

            # 命中验证码/风控页或疑似空页时，换代理+换指纹重试
            blocked = (
                "api-services-support" in response.text
                or "Enter the characters you see below" in response.text
                or "/checkpoint/" in response.url
                or "/errors/" in response.url
            )
            retry = response.meta.get("retry", 0)
            max_retry = self.settings.getint("MAX_CAPTCHA_RETRY", 2)
            if retry < max_retry:
                self.logger.warning(
                    "captcha/empty for %s (retry %d/%d), re-queueing",
                    asin, retry + 1, max_retry,
                )
                # 重新入队：dont_filter=True 绕过去重，_build_request 会换新指纹
                yield self._build_request(asin, retry + 1).replace(dont_filter=True)
                return

            yield {
                "asin": asin,
                "url": response.url,
                "success": False,
                "error": "captcha" if blocked else "empty_page",
                "http_status": response.status,
                "retry": retry,
                "scraped_at": datetime.now(timezone.utc).isoformat(),
            }
            return

        brand = self._first(response, "#bylineInfo::text")
        if not brand:
            brand = self._first(
                response,
                '//*[@id="productOverview_feature_div"]//tr[th//text()[contains(., "Brand")]]//td//span/text()',
                '//*[@id="detailBullets_feature_div"]//li[span//text()[contains(., "Brand")]]//span[last()]/text()',
            )
        if brand:
            brand = re.sub(r"^(Visit the|Brand:)\s*", "", brand)
            brand = re.sub(r"\s+Store$", "", brand).strip()

        rating_title = response.css("#acrPopover::attr(title)").get() or ""
        rating_match = re.search(r"([\d.]+)\s+out of 5", rating_title)
        rating = float(rating_match.group(1)) if rating_match else None

        review_text = self._first(response, "#acrCustomerReviewText::text") or ""
        review_match = re.search(r"([\d,]+)", review_text)
        review_count = int(review_match.group(1).replace(",", "")) if review_match else None

        price = self._first(
            response,
            "#corePriceDisplay_desktop_feature_div span.a-price span.a-offscreen::text",
            "#corePrice_feature_div span.a-price span.a-offscreen::text",
            "#priceblock_ourprice::text",
            ".a-price span.a-offscreen::text",
        )
        currency = None
        if price:
            currency_match = re.match(r"([A-Z]{3}|[$€£¥])", price)
            currency = currency_match.group(1) if currency_match else None

        category = " > ".join(
            text.strip()
            for text in response.css(
                "#wayfinding-breadcrumbs_feature_div li a::text"
            ).getall()
            if text.strip()
        ) or None

        feature_bullets = [
            re.sub(r"\s+", " ", text).strip()
            for text in response.css("#feature-bullets li span.a-list-item::text").getall()
            if text.strip()
        ][:10]

        # ---- 影视类元数据 ----
        details = self._extract_detail_bullets(response)
        actors_raw = details.get("actors") or details.get("contributors")
        actors = self._split_actors(actors_raw)
        director = details.get("director")
        release_date = details.get("release date")
        fmt = details.get("format") or details.get("media format") or details.get("media type")
        run_time = details.get("run time") or details.get("runtime")
        studio = details.get("studio")
        language = details.get("language")
        subtitles = details.get("subtitles")
        color = details.get("color")
        aspect_ratio = details.get("aspect ratio")

        # 标题清洗 + 年份（优先用 release date，其次从标题里抽）
        title_clean, year_from_title = self._clean_title(title, fmt)
        year = self._parse_year(release_date) or year_from_title

        # 判断是否影视类商品
        is_movie, movie_reason = self._is_movie(category, fmt)

        yield {
            "asin": asin,
            "url": response.url,
            "success": True,
            # ---- 影视过滤 / 匹配所需 ----
            "is_movie": is_movie,
            "movie_reason": movie_reason,
            "category": category,
            "format": fmt,
            "title": title,
            "title_clean": title_clean,
            "year": year,
            "release_date": release_date,
            "director": director,
            "actors": actors,
            "studio": studio,
            "run_time": run_time,
            "language": language,
            "subtitles": subtitles,
            "color": color,
            "aspect_ratio": aspect_ratio,
            # ---- 通用商品字段 ----
            "brand": brand,
            "price": price,
            "currency": currency,
            "rating": rating,
            "imdb_rating": None,
            "review_count": review_count,
            "availability": self._first(response, "#availability span::text"),
            "image_url": self._first(
                response,
                "#landingImage::attr(src)",
                "#imgTagWrapperId img::attr(src)",
            ),
            "feature_bullets": feature_bullets,
            "http_status": response.status,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            # RawHtmlPipeline 通过该字段把原始 HTML 落盘
            "_response": response,
        }

    def parse_error(self, failure):
        """请求异常（如 404、连接超时）时的回调。

        :param failure: Twisted Failure 对象，包含异常类型、值与原始请求。
        :yields: 一条 ``success=False`` 的失败记录，含错误类型与 HTTP 状态码。
        """
        asin = failure.request.meta.get("asin")
        response = getattr(failure.value, "response", None)
        yield {
            "asin": asin,
            "url": failure.request.url,
            "success": False,
            "error": f"{failure.type.__name__}: {failure.value}",
            "http_status": response.status if response is not None else None,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        }
