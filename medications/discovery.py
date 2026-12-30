"""Find new manufacturer and pharmacy photos for review, never for direct display."""

import re
from collections import defaultdict
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit

from .models import CatalogProposal, folded
from .proposals import proposal_key, propose_product
from .sources import READ_ERRORS, SOURCES

MAKERS = {"avz": ("авз с п", "агроветзащита"), "nita": ("нита фарм",)}
LATIN = "a b v g d e zh z i y k l m n o p r s t u f kh ts ch sh shch _ y _ e yu ya"
LETTERS = str.maketrans(dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюя", LATIN.split(), strict=True)))


def words(value):
    return " ".join(re.findall(r"[^\W_]+", folded(value)))


def variants(target):
    latin = words(target.translate(LETTERS))
    return {target, latin, latin.replace("kh", "h").replace("ts", "c").replace("ks", "x")} - {""}


def starts_with(label, target):
    return (label + " ").startswith(target + " ")


class CandidateSearch:
    def __init__(self):
        self.refresh_at = {}
        self.titles = {}

    def index(self, key, loader):
        if monotonic() >= self.refresh_at.get(key, 0):
            self.refresh_at[key] = monotonic() + 900
            source = SOURCES[key]
            titles = defaultdict(list)
            for url, title in loader.reader(source.host).listings(source):
                # The pharmacy supplies titles. Manufacturer maps use transliterated slugs.
                if key in MAKERS:
                    title = unquote(urlsplit(url).path.rstrip("/").split("/")[-1])
                label = words(title[:300])
                if label:
                    titles[label.split()[0]].append((label, url))
            self.titles[key] = titles
            self.refresh_at[key] = monotonic() + 86400
        return self.titles.get(key, {})

    def find(self, item, loader):
        target = words(item.name)
        if len(target) < 5:
            return
        producer = words(item.producer)
        keys = [key for key, names in MAKERS.items() if any(name in producer for name in names)]
        for key in [*keys, "gomeovet"]:
            try:
                if self.suggest(key, target, loader):
                    return
            except READ_ERRORS as exc:
                if isinstance(exc, HTTPError):
                    loader.pause(SOURCES[key].host, exc)
                if key == "gomeovet":
                    raise

    def suggest(self, key, target, loader):
        source = SOURCES[key]
        titles = self.index(key, loader)
        names = variants(target) if key in MAKERS else {target}
        matches = [
            (len(label), url)
            for name in names
            for label, url in titles.get(name.split()[0], ())
            if starts_with(label, name)
        ]
        if not matches:
            return False
        # Try at most three distinct product pages per source and visible card.
        urls = list(dict.fromkeys(url for _, url in sorted(matches)))[:3]
        candidates = {proposal_key(key, url): url for url in urls}
        previous = CatalogProposal.objects.filter(key__in=candidates)
        for token, state, digest in previous.values_list("key", "state", "digest"):
            # A text-only suggestion or a link to another card cannot fill this gap.
            if state == CatalogProposal.State.PENDING and digest:
                return True
            del candidates[token]
        for url in candidates.values():
            try:
                name, picture = loader.reader(source.host).product(source, url)
            except HTTPError as exc:
                if exc.code in (404, 410):
                    continue
                raise
            if picture and starts_with(words(name), target):
                propose_product(key, url, name, source.producer, picture)
                return True
        return False
