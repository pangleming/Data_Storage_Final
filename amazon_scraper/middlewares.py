"""下载器中间件：代理轮换 + 浏览器指纹轮换。

- :class:`ProxyRotationMiddleware`：从代理列表文件中按轮询方式给每个
  请求分配一个代理；无代理文件时透传（单 IP 模式）。
- 指纹轮换在 Spider 的 :meth:`start` 中通过 ``meta["impersonate"]``
  随机选择 chrome 版本实现，见 :class:`amazon_scraper.spiders.amazon_product.AmazonProductSpider`。
"""
import random
from pathlib import Path

from scrapy import signals


class ProxyRotationMiddleware:
    """代理轮换中间件。

    从 ``settings.PROXY_FILE`` 指定的文件读取代理列表（每行一个，格式
    ``http://user:pass@host:port`` 或 ``host:port``），用轮询（round-robin）
    方式给每个请求分配代理。

    若未配置 ``PROXY_FILE`` 或文件为空，则不设置代理（单 IP 直连模式，
    仅适合小批量测试）。
    """

    def __init__(self, proxy_file: str):
        self._proxies: list[str] = []
        self._idx = 0
        if proxy_file:
            path = Path(proxy_file)
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        # 统一补全协议前缀，便于 curl_cffi / scrapy 识别
                        if not line.startswith(("http://", "https://", "socks5://")):
                            line = "http://" + line
                        self._proxies.append(line)

    @classmethod
    def from_crawler(cls, crawler):
        mw = cls(crawler.settings.get("PROXY_FILE", ""))
        crawler.signals.connect(mw.spider_opened, signal=signals.spider_opened)
        return mw

    def spider_opened(self, spider):
        spider.logger.info(
            "ProxyRotationMiddleware: loaded %d proxies", len(self._proxies)
        )

    def process_request(self, request, spider):
        """给请求轮换分配代理。

        :param request: 待下载的请求对象。
        :param spider: 当前爬虫实例。
        """
        if not self._proxies:
            return None
        proxy = self._proxies[self._idx % len(self._proxies)]
        self._idx += 1
        request.meta["proxy"] = proxy
        return None
