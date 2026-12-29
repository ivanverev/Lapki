"""Read product sitemaps and package images from a fixed set of catalogs."""

import re
import time
from dataclasses import dataclass
from http.client import HTTPException
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request, build_opener
from urllib.robotparser import RobotFileParser

from django.core.exceptions import ValidationError
from lxml import etree, html
from PIL import Image

from .client import NoRedirect
from .photos import thumbnail, validate_source

AGENT = "Lapki/1.0"
READ_ERRORS = (
    OSError,
    ValueError,
    HTTPException,
    etree.LxmlError,
    ValidationError,
    Image.DecompressionBombError,
    SyntaxError,
)


@dataclass(frozen=True)
class Source:
    host: str
    maps: tuple[str, ...]
    product: str
    image: str
    producer: str = ""
    encoding: str = "utf-8"


SOURCES = {
    "avz": Source(
        "avzvet.ru",
        ("/sitemap.xml",),
        r"/product/[^/]+/",
        '//*[contains(@class,"product-pic")]//img/@src',
        "АВЗ",
    ),
    "nita": Source(
        "pets.nita-farm.ru",
        ("/sitemap-iblock-3.xml",),
        r"/catalog/[^/]+/",
        '//meta[@property="og:image"]/@content',
        "НИТА-ФАРМ",
    ),
    "vet78": Source(
        "vet-78.ru",
        ("/sitemap-iblock-32.xml",),
        r"/catalogs/veterinarnye_preparaty/(?:[^/]+/)+\d+/",
        '//img[@itemprop="image"]/@src',
    ),
    "gomeovet": Source(
        "gomeovet.ru",
        ("/sitemap_product.xml", "/sitemap_product2.xml", "/sitemap_product3.xml"),
        r"/catalog1/[^/]+/",
        '//meta[@property="og:image"]/@content',
    ),
    "vetlek": Source(
        "www.vetlek.ru",
        ("/sitemap.xml",),
        r"/shop/\?gid=\d+&id=\d+",
        '//a[img[@class="item-img"]]/@href',
        encoding="cp1251",
    ),
}


class Reader:
    def __init__(self, host, delay=1, timeout=15):
        self.timeout = timeout
        self.host = host
        self.delay = delay
        self.next_request = 0
        self.opener = build_opener(NoRedirect())
        self.rules = None

    def absolute(self, link, base=""):
        url = urljoin(base or f"https://{self.host}/", link.strip()).split("#")[0]
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != self.host or len(url) > 1000:
            raise ValueError("Ссылка за пределами источника.")
        url = quote(url, safe=":/?&=.%+_-~")
        validate_source(url)
        return url

    def read(self, url, *, limit=8_000_000):
        url = self.absolute(url)
        if self.rules and not self.rules.can_fetch(AGENT, url):
            raise ValueError("Загрузка закрыта в robots.txt.")
        wait = self.next_request - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.next_request = time.monotonic() + self.delay
        request = Request(url, headers={"User-Agent": AGENT})
        with self.opener.open(request, timeout=self.timeout) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Превышен размер файла.")
        return data

    def load_rules(self):
        try:
            content = self.read("/robots.txt", limit=512_000)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            content = b""
        self.rules = RobotFileParser()
        self.rules.parse(content.decode("utf-8", errors="replace").splitlines())
        self.delay = max(self.delay, self.rules.crawl_delay(AGENT) or 0)

    def products(self, source):
        for url, _ in self.listings(source):
            yield url

    def listings(self, source):
        seen = set()
        for path in source.maps:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            tree = etree.fromstring(self.read(path), parser)
            for node in tree.xpath('/*[local-name()="urlset"]/*[local-name()="url"]'):
                loc = node.findtext("{*}loc")
                if not loc:
                    continue
                try:
                    url = self.absolute(loc)
                except (ValueError, ValidationError):
                    continue
                if url not in seen and re.fullmatch(source.product, url.split(self.host, 1)[1]):
                    seen.add(url)
                    title = node.findtext(".//{*}title") or node.findtext(".//{*}caption")
                    yield url, title or ""
        if not seen:
            raise ValueError("В карте сайта не найдено товаров.")

    def product(self, source, url):
        doc = html.fromstring(self.read(url), parser=html.HTMLParser(encoding=source.encoding))
        name = " ".join(doc.xpath("string(//h1)").split())
        if not name or len(name) > 300:
            raise ValueError("Отсутствует название или оно слишком длинное.")
        images = doc.xpath(source.image)
        if not images:
            return name, None
        image = self.absolute(images[0], url)
        data = self.read(image, limit=16_000_000)
        return name, thumbnail(BytesIO(data))
