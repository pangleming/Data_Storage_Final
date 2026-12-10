"""数据管道：原始 HTML 落盘。

:class:`RawHtmlPipeline` 把每个成功响应的 HTML 原文以 gzip 形式存到
``data/raw_html/{asin 前两位}/{asin}.html.gz``。

为什么要存原始 HTML：
- 页面解析逻辑以后可能调整（如本次新增 Prime Video 分支），重跑解析时
  直接读本地 HTML 即可，无需重新发起网络请求；
- 全量爬取最昂贵的是网络请求，落盘后解析失败可反复重试；
- 便于审计与回溯。

只保存成功且非验证码页的响应，失败/空页不存。
"""
import gzip
import os
from pathlib import Path

from scrapy import signals


class RawHtmlPipeline:
    """把成功响应的 HTML gzip 落盘。"""

    def __init__(self, raw_html_dir: str):
        self._raw_html_dir = Path(raw_html_dir).resolve()
        self._raw_html_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_crawler(cls, crawler):
        pipe = cls(crawler.settings.get("RAW_HTML_DIR"))
        crawler.signals.connect(pipe.spider_opened, signal=signals.spider_opened)
        return pipe

    def spider_opened(self, spider):
        spider.logger.info("RawHtmlPipeline: saving HTML to %s", self._raw_html_dir)

    def process_item(self, item, spider):
        """把 item 对应的原始 HTML 落盘。

        要求 spider 在 yield item 时把响应对象放到 item["_response"]。
        仅当 success=True 时落盘。
        """
        if not item.get("success"):
            return item
        response = item.pop("_response", None)
        asin = item.get("asin")
        if response is None or not asin:
            return item
        # 按 asin 前两位分目录，避免单目录文件过多
        sub = asin[:2] if len(asin) >= 2 else "_"
        out_dir = self._raw_html_dir / sub
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{asin}.html.gz"
        with gzip.open(out_path, "wb") as f:
            f.write(response.body)
        return item
