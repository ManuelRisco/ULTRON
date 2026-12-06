import asyncio
import difflib
import ipaddress
import json
import logging
import os
import re
import socket
import time
import unicodedata
from datetime import datetime
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from ddgs import DDGS

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|bmp|svg)(?:\?|$)", re.IGNORECASE)

_NEWS_RE = re.compile(
    r"\b(?:noticias?|que\s+paso\s+hoy|última\s+hora|ultima\s+hora|reciente|hoy\s+en|novedades)\b",
    re.IGNORECASE,
)
_AUTO_SEARCH_RE = re.compile(
    r"(?:\b(?:busca(?:me|lo|la)?|googlea|investiga|averigua|noticias?|precio\s+del?|"
    r"d[oó]lar|euro|bitcoin|btc|cotizaci[oó]n|clima|temperatura\s+en|tiempo\s+en|"
    r"qui[eé]n\s+gan[oó]|resultado\s+del?|marcador\s+de|cu[aá]ndo\s+sale|fecha\s+de\s+estreno|"
    r"[uú]ltima\s+versi[oó]n|actualmente|en\s+202\d)\b)",
    re.IGNORECASE,
)
_SEARCH_QUERY_STRIP_RE = re.compile(
    r"^\s*(?:(?:oye|ey|hey|hola|oe)\s+)?(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)?[\s,:-]*"
    r"(?:(?:por\s+favor|porfa)\s+)?(?:me\s+puedes\s+|puedes\s+)?"
    r"(?:busca(?:me|lo|la)?|googlea|investiga|averigua)?\s*(?:en\s+(?:internet|la\s+web|google))?\s*(?:sobre|acerca\s+de)?\s*",
    re.IGNORECASE,
)
_CASUAL_SOCIAL_ONLY_RE = re.compile(
    r"^(?:hola|hey|buenos\s+d[ií]as|buenas\s+tardes|buenas\s+noches|"
    r"(?:c[oó]mo|qu[eé])\s+(?:est[aá]s|tal|onda|haces|hay|pas[oó]\s+hoy)|"
    r"todo\s+bien|cuenta(?:me)?\s+(?:un|otro)\s+chiste|qui[eé]n\s+est[aá]\s+jugando|"
    r"qu[eé]\s+est[aá]n?\s+jugando)[?!.\s]*$",
    re.IGNORECASE,
)
_FACTUAL_VERIFY_RE = re.compile(
    r"(?:\b(?:qu[eé]\s+es|qui[eé]n\s+(?:es|fue|era|son)|cu[aá]ndo|d[oó]nde|"
    r"c[oó]mo\s+(?:funciona|se\s+hace|se\s+configura|se\s+instala|se\s+usa|hago\s+para)|"
    r"cu[aá]nto|cu[aá]l\s+es|cu[aá]les\s+son|diferencia\s+entre|"
    r"es\s+(?:verdad|cierto)|seguro\s+que|verifica|confirma|checa\s+si|revisa\s+si|"
    r"qu[eé]\s+pas[oó]\s+con|parche|actualizaci[oó]n|versi[oó]n|especificaciones|"
    r"requisitos|lanzamiento|estreno|gu[ií]a|build|tier\s+list|significa|"
    r"historia\s+de|recomi[eé]ndame|mejor\s+que|vs|comparativa|vale\s+la\s+pena|"
    r"explica|expl[ií]came|error|soluci[oó]n|opini[oó]n\s+sobre|qu[eé]\s+opinas\s+de)\b)",
    re.IGNORECASE,
)
_SKIP_FETCH_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "youtu.be",
        "tiktok.com",
        "www.tiktok.com",
        "instagram.com",
        "www.instagram.com",
        "facebook.com",
        "www.facebook.com",
        "x.com",
        "twitter.com",
        "pinterest.com",
        "www.pinterest.com",
        "linkedin.com",
        "www.linkedin.com",
        "twitch.tv",
        "www.twitch.tv",
        "bing.com",
        "www.bing.com",
        "google.com",
        "www.google.com",
        "duckduckgo.com",
        "search.yahoo.com",
    }
)
_PREFERRED_HOSTS = (
    "wikipedia.org",
    "techpowerup.com",
    "tomshardware.com",
    "techspot.com",
    "notebookcheck.net",
    "notebookcheck.org",
    "rtings.com",
    "gsmarena.com",
    "wccftech.com",
    "tweaktown.com",
    "videocardz.com",
    "kitguru.net",
    "guru3d.com",
    "pcgamer.com",
    "gamersnexus.net",
    "digitaltrends.com",
    "engadget.com",
    "arstechnica.com",
    "theverge.com",
    "nvidia.com",
    "amd.com",
    "intel.com",
    "github.com",
    "stackoverflow.com",
    "developer.mozilla.org",
    "python.org",
    "postgresql.org",
    "arxiv.org",
    "nature.com",
    "reddit.com",
    "profesionalreview.com",
    "muycomputer.com",
    "elchapuzasinformatico.com",
    "hardzone.es",
    "noticias3d.com",
    "computerhoy.com",
    "genbeta.com",
    "xataka.com",
    "3djuegos.com",
    "vandal.elespanol.com",
    "vidaextra.com",
    "hobbyconsolas.com",
    "eurogamer.net",
    "eurogamer.es",
    "levelup.com",
    "ign.com",
    "fandom.com",
    "reuters.com",
    "apnews.com",
    "bbc.com",
    "elpais.com",
    "infobae.com",
    "elcomercio.pe",
    "rpp.pe",
)
_LOW_PRIORITY_HOSTS = ("msn.com", "aol.com", "yahoo.com", "news.google.com")
_COMMUNITY_HOSTS = ("reddit.com", "stackoverflow.com", "github.com", "steamcommunity.com", "hackernews", "news.ycombinator.com")
_BOILERPLATE_LINE_RE = re.compile(
    r"(?:accept\s+all\s+cookies|acepta(?:r)?\s+(?:todas\s+las\s+)?cookies|pol[ií]tica\s+de\s+(?:privacidad|cookies)|"
    r"privacy\s+policy|terms\s+of\s+(?:service|use)|t[eé]rminos\s+y\s+condiciones|"
    r"suscr[ií]bete\s+a\s+nuestr|subscribe\s+to\s+our|inicia\s+sesi[oó]n|sign\s+in\s+to|"
    r"compartir\s+en\s+(?:facebook|twitter|whatsapp)|todos\s+los\s+derechos\s+reservados|all\s+rights\s+reserved|"
    r"publicidad|advertisement|skip\s+to\s+(?:main\s+)?content)",
    re.IGNORECASE,
)
_STOPWORDS_ES_EN = frozenset(
    {
        "para", "como", "sobre", "entre", "desde", "hasta", "pero", "porque", "cuando", "donde",
        "cual", "quien", "este", "esta", "estos", "estas", "todo", "toda", "todos", "todas",
        "unos", "unas", "unos", "pero", "mas", "muy", "solo", "puede", "pueden", "tiene", "tienen",
        "with", "from", "that", "this", "what", "when", "where", "which", "about", "into", "their",
        "there", "have", "will", "would", "your", "more", "than", "also", "been", "were", "they",
    }
)


def _normalize_ascii_tokens(text: str) -> set[str]:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    plain = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return {
        tok
        for tok in re.findall(r"[a-z0-9]{3,}", plain)
        if tok not in _STOPWORDS_ES_EN
    }


def _root_domain(url: str) -> str:
    host = (urlparse(url or "").hostname or "").strip().lower()
    if not host:
        return ""
    for prefix in ("www.", "m.", "amp.", "mobile.", "old.", "es.", "en."):
        if host.startswith(prefix) and len(host) > len(prefix) + 3:
            host = host[len(prefix):]
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("com", "co", "org", "net", "gob", "edu") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _is_near_duplicate_text(
    cand_title: str,
    cand_snippet: str,
    seen_texts: list[tuple[str, set[str]]],
) -> bool:
    comb = re.sub(r"\s+", " ", f"{cand_title} {cand_snippet}").strip().lower()
    if len(comb) < 20:
        return False
    cand_tokens = _normalize_ascii_tokens(comb)
    for prev_comb, prev_tokens in seen_texts:
        if comb == prev_comb:
            return True
        if cand_tokens and prev_tokens:
            inter = len(cand_tokens & prev_tokens)
            union = len(cand_tokens | prev_tokens)
            if union > 0 and (inter / union) >= 0.62:
                return True
        if abs(len(comb) - len(prev_comb)) <= 80:
            if difflib.SequenceMatcher(None, comb[:240], prev_comb[:240]).ratio() >= 0.76:
                return True
    return False


class WebService:
    """Investigación web multi-fuente (ddgs text/news + Wikipedia + lectura en paralelo anti-SSRF)."""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout
        _truthy = ("true", "1", "on", "yes", "si", "sí", "enabled", "activo", "activado")
        self.enabled = os.getenv("WEB_SEARCH_ENABLED", "true").strip().lower() in _truthy
        self.auto_verify_enabled = os.getenv("AUTO_WEB_VERIFY_ENABLED", "true").strip().lower() in _truthy
        self._query_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @staticmethod
    def extract_urls(text: str) -> list[str]:
        """Extrae URLs http/https del texto omitiendo enlaces directos de imagen."""
        urls: list[str] = []
        for match in _URL_RE.findall(text or ""):
            cleaned = match.rstrip(".,;:!?)")
            parsed = urlparse(cleaned)
            host = (parsed.hostname or "").lower()
            if _IMAGE_EXT_RE.search(parsed.path or ""):
                continue
            if host in ("cdn.discordapp.com", "media.discordapp.net") and _IMAGE_EXT_RE.search(cleaned):
                continue
            if cleaned not in urls:
                urls.append(cleaned)
        return urls

    @staticmethod
    def should_auto_search(text: str) -> tuple[bool, bool]:
        """Detecta si conviene consultar internet automáticamente: (needs_search, is_news)."""
        clean = (text or "").strip()
        if len(clean) < 6:
            return False, False
        is_news = bool(_NEWS_RE.search(clean))
        needs_search = is_news or bool(_AUTO_SEARCH_RE.search(clean))
        return needs_search, is_news

    @classmethod
    def might_need_web_verification(cls, text: str) -> bool:
        """Filtro rápido sin costo para decidir si consultar al planificador de conocimiento web."""
        clean = re.sub(r"\s+", " ", text or "").strip()
        if len(clean) < 10:
            return False
        if _CASUAL_SOCIAL_ONLY_RE.match(clean):
            return False
        needs_search, _ = cls.should_auto_search(clean)
        if needs_search:
            return True
        return bool(_FACTUAL_VERIFY_RE.search(clean))

    @staticmethod
    def _is_safe_public_url(url: str) -> bool:
        """Valida esquema http/https, puerto y bloquea destinos locales/privados (anti-SSRF)."""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.port is not None and parsed.port not in (80, 443):
            return False
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
            return False

        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except socket.gaierror:
            return False

        for info in infos:
            ip_str = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                return False
            if (
                not ip_obj.is_global
                or ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False
        return True

    @staticmethod
    def _normalize_ddgs_items(raw_items: list[dict[str, Any]], source_tag: str) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for item in raw_items or []:
            title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
            url = str(item.get("href") or item.get("url") or "").strip()
            host = (urlparse(url).hostname or "").lower()
            if host in ("www.bing.com", "bing.com", "www.google.com", "google.com", "search.yahoo.com"):
                continue
            snippet = re.sub(
                r"\s+",
                " ",
                str(item.get("body") or item.get("excerpt") or item.get("snippet") or ""),
            ).strip()
            date = str(item.get("date") or "").strip()
            if (title or snippet) and url:
                out.append(
                    {
                        "title": title or "Sin título",
                        "url": url,
                        "domain": _root_domain(url),
                        "snippet": snippet,
                        "date": date,
                        "engine": source_tag,
                    }
                )
        return out

    @classmethod
    def _sync_ddgs_search(
        cls,
        query: str,
        max_results: int,
        news: bool,
        *,
        region: str | None = None,
        backend: str = "auto",
    ) -> list[dict[str, str]]:
        raw_items: list[dict[str, Any]] = []
        if region is not None:
            attempts = [(region, backend)]
            if backend != "auto":
                attempts.append((region, "auto"))
        else:
            attempts = [
                ("es-es", "auto"),
                ("wt-wt", "auto"),
                ("us-en", "bing"),
            ]
        used_tag = f"{'news' if news else 'text'}:{backend}"
        for reg, back in attempts:
            try:
                with DDGS(timeout=6) as ddgs:
                    if news:
                        raw_items = list(
                            ddgs.news(query, region=reg, backend=back, max_results=max_results)
                        )
                    else:
                        raw_items = list(
                            ddgs.text(query, region=reg, backend=back, max_results=max_results)
                        )
                if raw_items:
                    used_tag = f"{'news' if news else 'text'}:{reg}:{back}"
                    break
            except Exception:
                continue

        if news and not raw_items:
            for reg, back in attempts[:2]:
                try:
                    with DDGS(timeout=6) as ddgs:
                        raw_items = list(
                            ddgs.text(query, region=reg, backend=back, max_results=max_results)
                        )
                    if raw_items:
                        used_tag = f"text_fallback:{reg}:{back}"
                        break
                except Exception:
                    continue

        return cls._normalize_ddgs_items(raw_items[:max_results], used_tag)

    async def search_web(
        self,
        query: str,
        max_results: int = 6,
        news: bool = False,
        *,
        region: str | None = None,
        backend: str = "auto",
    ) -> list[dict[str, str]]:
        """Busca en la web usando ddgs con timeout acotado y sin bloquear el loop."""
        clean_q = re.sub(r"\s+", " ", query or "").strip()
        if not clean_q:
            return []
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._sync_ddgs_search,
                    clean_q,
                    max_results,
                    news,
                    region=region,
                    backend=backend,
                ),
                timeout=11.0,
            )
        except Exception as exc:
            logger.debug("Fallo búsqueda web (%s/%s) para '%s': %s", region, backend, clean_q[:60], exc)
            return []

    async def fetch_wikipedia_summary(self, query: str, lang: str = "es") -> dict[str, str] | None:
        """Consulta la API oficial de Wikipedia (es/en) para una referencia enciclopédica rápida y limpia."""
        clean_q = re.sub(r"\s+", " ", query or "").strip()
        if len(clean_q) < 3:
            return None
        api_search = (
            f"https://{lang}.wikipedia.org/w/api.php"
            f"?action=query&list=search&srsearch={quote(clean_q[:100])}&srlimit=1&format=json"
        )
        headers = {"User-Agent": "UltronDiscordBot/2.0 (local research assistant)"}
        timeout = aiohttp.ClientTimeout(total=4.5)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(api_search) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
                hits = (data.get("query") or {}).get("search") or []
                if not hits:
                    return None
                page_title = str(hits[0].get("title") or "").strip()
                if not page_title:
                    return None
                # Verifica relevancia mínima entre la consulta y el título/snippet de Wikipedia
                q_toks = _normalize_ascii_tokens(clean_q)
                hit_toks = _normalize_ascii_tokens(f"{page_title} {hits[0].get('snippet', '')}")
                if q_toks and len(q_toks & hit_toks) == 0:
                    return None

                summary_url = (
                    f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/{quote(page_title.replace(' ', '_'))}"
                )
                async with session.get(summary_url) as sresp:
                    if sresp.status != 200:
                        return None
                    sdata = await sresp.json()
                extract = re.sub(r"\s+", " ", str(sdata.get("extract") or "")).strip()
                page_url = str(((sdata.get("content_urls") or {}).get("desktop") or {}).get("page") or "")
                if len(extract) < 60:
                    return None
                return {
                    "title": f"{page_title} (Wikipedia {lang.upper()})",
                    "url": page_url or f"https://{lang}.wikipedia.org/wiki/{quote(page_title.replace(' ', '_'))}",
                    "domain": "wikipedia.org",
                    "text": extract[:1800],
                    "snippet": extract[:360],
                    "date": "",
                    "engine": f"wikipedia:{lang}",
                }
        except Exception:
            return None

    @staticmethod
    def _extract_jsonld_text(soup: BeautifulSoup) -> list[str]:
        """Extrae textos estructurados de JSON-LD (articleBody, reviewBody, pros/cons) antes de limpiar scripts."""
        extras: list[str] = []
        seen_ld: set[str] = set()

        def _walk_ld(obj: Any) -> None:
            if isinstance(obj, list):
                for it in obj[:12]:
                    _walk_ld(it)
                return
            if not isinstance(obj, dict):
                return
            for key in ("articleBody", "reviewBody", "text"):
                val = obj.get(key)
                if isinstance(val, str):
                    txt = re.sub(r"\s+", " ", val).strip()
                    if len(txt) >= 60 and txt[:100].lower() not in seen_ld:
                        seen_ld.add(txt[:100].lower())
                        extras.append(txt[:1600])
            for note_key, lbl in (("positiveNotes", "Pros"), ("negativeNotes", "Contras")):
                notes = obj.get(note_key)
                if isinstance(notes, dict):
                    items = notes.get("itemListElement") or []
                    vals = [
                        re.sub(r"\s+", " ", str(it.get("name") or "")).strip()
                        for it in items
                        if isinstance(it, dict) and str(it.get("name") or "").strip()
                    ]
                    if vals:
                        line = f"{lbl}: " + "; ".join(vals[:6])
                        if line[:100].lower() not in seen_ld:
                            seen_ld.add(line[:100].lower())
                            extras.append(line)
            if "@graph" in obj:
                _walk_ld(obj["@graph"])
            if "review" in obj:
                _walk_ld(obj["review"])

        for sc in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)})[:6]:
            raw = sc.string or sc.get_text() or ""
            if not raw.strip() or len(raw) > 250_000:
                continue
            try:
                parsed = json.loads(raw)
            except Exception:
                continue
            _walk_ld(parsed)
        return extras

    @classmethod
    def _extract_html_text_sync(
        cls,
        raw_html: str,
        final_url: str,
        max_chars: int,
        query_hint: str = "",
    ) -> dict[str, str]:
        soup = BeautifulSoup(raw_html, "html.parser")
        jsonld_chunks = cls._extract_jsonld_text(soup)
        for tag in soup(
            ["script", "style", "nav", "footer", "header", "noscript", "aside", "form", "iframe", "svg", "button"]
        ):
            tag.decompose()

        title = ""
        if soup.title and soup.title.string:
            title = re.sub(r"\s+", " ", soup.title.string).strip()

        meta_desc = ""
        meta_tag = soup.find("meta", attrs={"name": "description"}) or soup.find(
            "meta", attrs={"property": "og:description"}
        )
        if meta_tag and meta_tag.get("content"):
            meta_desc = re.sub(r"\s+", " ", str(meta_tag["content"])).strip()

        def _collect_paras(node: Any) -> list[str]:
            items: list[str] = []
            for elem in node.find_all(["h1", "h2", "h3", "p", "li", "tr", "dd", "blockquote"]):
                txt = re.sub(r"\s+", " ", elem.get_text(" ", strip=True)).strip()
                if len(txt) < 28 or _BOILERPLATE_LINE_RE.search(txt):
                    continue
                items.append(txt)
            return items

        candidate_nodes: list[Any] = []
        candidate_nodes.extend(soup.find_all("article"))
        candidate_nodes.extend(soup.find_all("main"))
        raw_paragraphs: list[str] = []
        best_len = 0
        for node in candidate_nodes:
            paras = _collect_paras(node)
            plen = sum(len(x) for x in paras)
            if plen > best_len:
                best_len = plen
                raw_paragraphs = paras

        # Si el primer/mejor <article> o <main> resultó ser un bloque corto/teaser, lee el body completo
        if best_len < 700:
            body_node = soup.body or soup
            body_paras = _collect_paras(body_node)
            if sum(len(x) for x in body_paras) > best_len:
                raw_paragraphs = body_paras
                best_len = sum(len(x) for x in body_paras)

        if len(raw_paragraphs) < 3 or best_len < 400:
            fallback_node = soup.body or soup
            raw_text = fallback_node.get_text(separator="\n")
            for ln in raw_text.splitlines():
                clean_ln = re.sub(r"\s+", " ", ln).strip()
                if len(clean_ln) >= 28 and not _BOILERPLATE_LINE_RE.search(clean_ln):
                    raw_paragraphs.append(clean_ln)

        if jsonld_chunks:
            raw_paragraphs = jsonld_chunks + raw_paragraphs

        # Deduplica párrafos repetidos dentro de la misma página
        unique_paras: list[str] = []
        seen_norms: set[str] = set()
        for p in raw_paragraphs:
            norm_p = p.lower()[:120]
            if norm_p in seen_norms:
                continue
            seen_norms.add(norm_p)
            unique_paras.append(p)

        # Prioriza lead inicial + párrafos más densos y relevantes para la consulta
        q_tokens = _normalize_ascii_tokens(query_hint)
        if q_tokens and len(unique_paras) > 5:
            lead = unique_paras[:2]
            scored_rest: list[tuple[float, int, str]] = []
            for idx, p in enumerate(unique_paras[2:], start=2):
                p_toks = _normalize_ascii_tokens(p)
                overlap = len(q_tokens & p_toks)
                has_nums = 1.0 if re.search(r"\d", p) else 0.0
                score = overlap * 2.5 + has_nums * 0.6 + min(1.0, len(p) / 280.0)
                scored_rest.append((score, idx, p))
            scored_rest.sort(key=lambda x: (-x[0], x[1]))
            chosen_rest = sorted(scored_rest[:10], key=lambda x: x[1])
            ordered_paras = lead + [p for _, _, p in chosen_rest]
        else:
            ordered_paras = unique_paras[:14]

        body_text = "\n".join(ordered_paras).strip()
        if not body_text:
            body_text = re.sub(r"\s+", " ", soup.get_text(" ")).strip()

        if meta_desc and meta_desc[:60].lower() not in body_text[:400].lower():
            body_text = f"{meta_desc}\n{body_text}".strip()

        return {
            "url": final_url,
            "domain": _root_domain(final_url),
            "title": title or final_url,
            "text": body_text[:max_chars],
        }

    async def fetch_url_text(
        self,
        url: str,
        max_chars: int = 2600,
        *,
        query_hint: str = "",
    ) -> dict[str, str] | None:
        """Descarga y extrae párrafos relevantes validando anti-SSRF en cada redirección."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-PE,es;q=0.9,en;q=0.8",
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        current_url = url
        raw_html = ""
        ctype = ""
        final_url = url

        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                for _ in range(5):
                    safe = await asyncio.to_thread(self._is_safe_public_url, current_url)
                    if not safe:
                        logger.warning("URL bloqueada por seguridad/SSRF: %s", current_url)
                        return None
                    async with session.get(current_url, allow_redirects=False) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("Location")
                            if not loc:
                                return None
                            current_url = urljoin(current_url, loc)
                            continue
                        if resp.status >= 400:
                            return None
                        final_url = str(resp.url)
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if not any(t in ctype for t in ("text/html", "text/plain", "application/xhtml")):
                            return None
                        raw_bytes = await resp.content.read(2 * 1024 * 1024)
                        charset = resp.charset or "utf-8"
                        raw_html = raw_bytes.decode(charset, errors="replace")
                        break
                else:
                    return None
        except Exception as exc:
            logger.debug("Error descargando URL %s: %s", url, exc)
            return None

        if not raw_html:
            return None

        if "text/plain" in ctype:
            clean_txt = re.sub(r"\s+", " ", raw_html).strip()[:max_chars]
            return {
                "url": final_url,
                "domain": _root_domain(final_url),
                "title": final_url,
                "text": clean_txt,
            }

        return await asyncio.to_thread(
            self._extract_html_text_sync, raw_html, final_url, max_chars, query_hint
        )

    @staticmethod
    def _canonical_url(url: str) -> str:
        clean = (url or "").strip().split("#", 1)[0]
        return clean.rstrip("/")

    @staticmethod
    def _host_priority(url: str) -> tuple[bool, int]:
        host = (urlparse(url).hostname or "").lower()
        if not host or host in _SKIP_FETCH_HOSTS:
            return False, 99
        for pref in _PREFERRED_HOSTS:
            if host == pref or host.endswith("." + pref):
                return True, 0
        for low in _LOW_PRIORITY_HOSTS:
            if host == low or host.endswith("." + low):
                return True, 2
        return True, 1

    async def deep_research(
        self,
        queries: list[str],
        *,
        urls: list[str] | None = None,
        news: bool = False,
        max_results_per_query: int = 6,
        max_pages_to_read: int = 5,
        include_news_pass: bool = True,
        include_wikipedia: bool = True,
    ) -> dict[str, Any]:
        """Investigación profunda multi-ángulo, multi-región y anti-duplicados con lectura paralela de sitios distintos."""
        clean_queries: list[str] = []
        seen_q: set[str] = set()
        for q in queries or []:
            cq = re.sub(r"\s+", " ", q or "").strip()
            cq = _SEARCH_QUERY_STRIP_RE.sub("", cq).strip() or cq
            cq = re.sub(r"[¿?¡!\"']+", " ", cq)
            cq = re.sub(r"\s*:\s*", " ", cq)
            cq = re.sub(r"\s+", " ", cq).strip()
            if cq and cq.lower() not in seen_q:
                seen_q.add(cq.lower())
                clean_queries.append(cq[:160])
            if len(clean_queries) >= 4:
                break

        cache_key = "||".join(clean_queries).lower()
        if clean_queries and not urls and not news:
            cached = self._query_cache.get(cache_key)
            if cached and (time.monotonic() - cached[0]) <= 300.0:
                return dict(cached[1])

        search_tasks: list[Any] = []
        if clean_queries:
            # Consulta 1 (principal): español + global para ampliar variedad de sitios
            search_tasks.append(
                self.search_web(clean_queries[0], max_results=max_results_per_query, news=news, region="es-es", backend="auto")
            )
            search_tasks.append(
                self.search_web(clean_queries[0], max_results=max_results_per_query, news=False, region="wt-wt", backend="yahoo")
            )
            # Consultas 2..4 (ángulos distintos: inglés/técnico, comunidad/opiniones, comparativas)
            for idx, q in enumerate(clean_queries[1:], start=1):
                if idx == 1:
                    search_tasks.append(
                        self.search_web(q, max_results=max_results_per_query, news=False, region="us-en", backend="auto")
                    )
                    search_tasks.append(
                        self.search_web(q, max_results=max_results_per_query, news=False, region="us-en", backend="yahoo")
                    )
                elif idx == 2:
                    search_tasks.append(
                        self.search_web(q, max_results=max_results_per_query, news=False, region="us-en", backend="bing")
                    )
                else:
                    search_tasks.append(
                        self.search_web(q, max_results=max_results_per_query, news=False, region="wt-wt", backend="auto")
                    )
            # Barrido de noticias recientes (trae medios frescos distintos a los blogs SEO)
            if include_news_pass or news:
                news_q = clean_queries[1] if (len(clean_queries) >= 2 and not news) else clean_queries[0]
                search_tasks.append(
                    self.search_web(news_q, max_results=5, news=True, region="wt-wt", backend="auto")
                )
                if news:
                    search_tasks.append(
                        self.search_web(clean_queries[0], max_results=5, news=True, region="es-es", backend="auto")
                    )

        wiki_tasks: list[Any] = []
        if include_wikipedia and clean_queries and not news:
            wiki_tasks.append(self.fetch_wikipedia_summary(clean_queries[0], lang="es"))
            if len(clean_queries) >= 2:
                wiki_tasks.append(self.fetch_wikipedia_summary(clean_queries[1], lang="en"))

        all_results = await asyncio.gather(*(search_tasks + wiki_tasks), return_exceptions=True)
        raw_batches: list[list[dict[str, str]]] = []
        for item in all_results[: len(search_tasks)]:
            if isinstance(item, list):
                raw_batches.append(item)

        wiki_pages: list[dict[str, str]] = []
        for w_item in all_results[len(search_tasks):]:
            if isinstance(w_item, dict) and w_item.get("text"):
                wiki_pages.append(w_item)

        # Intercalado round-robin entre batches + control estricto de diversidad por dominio y anti-duplicados
        dedup_results: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        seen_texts: list[tuple[str, set[str]]] = []
        domain_counts: dict[str, int] = {}

        max_batch_len = max((len(b) for b in raw_batches), default=0)
        for pos in range(max_batch_len):
            for batch in raw_batches:
                if pos >= len(batch):
                    continue
                item = batch[pos]
                u = item.get("url") or ""
                cu = self._canonical_url(u)
                dom = item.get("domain") or _root_domain(u)
                if not cu or cu in seen_urls:
                    continue
                if dom and domain_counts.get(dom, 0) >= 2:
                    continue
                title = item.get("title") or ""
                snippet = item.get("snippet") or ""
                if _is_near_duplicate_text(title, snippet, seen_texts):
                    continue
                seen_urls.add(cu)
                if dom:
                    domain_counts[dom] = domain_counts.get(dom, 0) + 1
                comb_low = re.sub(r"\s+", " ", f"{title} {snippet}").strip().lower()
                seen_texts.append((comb_low, _normalize_ascii_tokens(comb_low)))
                dedup_results.append(item)
                if len(dedup_results) >= 14:
                    break
            if len(dedup_results) >= 14:
                break

        # Selección de páginas a leer a fondo: MÁXIMO 1 página por dominio raíz (máxima diversidad)
        candidate_urls: list[str] = []
        seen_cand_urls: set[str] = set()
        seen_cand_domains: set[str] = set()
        for wp in wiki_pages:
            seen_cand_domains.add("wikipedia.org")

        for u in urls or []:
            cu = self._canonical_url(u)
            if cu and cu not in seen_cand_urls:
                seen_cand_urls.add(cu)
                candidate_urls.append(u)

        ranked_results = sorted(
            enumerate(dedup_results),
            key=lambda pair: (
                0 if any(ch in (pair[1].get("domain") or "") for ch in _COMMUNITY_HOSTS) else 1,
                self._host_priority(pair[1].get("url") or "")[1],
                pair[0],
            ),
        )
        # Intercala fuentes técnicas/noticias y comunidad para no leer solo un tipo de sitio
        preferred_order = sorted(
            enumerate(dedup_results),
            key=lambda pair: (self._host_priority(pair[1].get("url") or "")[1], pair[0]),
        )
        merged_candidates: list[dict[str, str]] = []
        for idx in range(max(len(preferred_order), len(ranked_results))):
            if idx < len(preferred_order):
                merged_candidates.append(preferred_order[idx][1])
            if idx < len(ranked_results):
                merged_candidates.append(ranked_results[idx][1])

        fetch_pool_size = max(max_pages_to_read + 9, 14)
        for item in merged_candidates:
            u = item.get("url") or ""
            cu = self._canonical_url(u)
            dom = item.get("domain") or _root_domain(u)
            allowed, _ = self._host_priority(u)
            if allowed and u and cu not in seen_cand_urls and (not dom or dom not in seen_cand_domains):
                seen_cand_urls.add(cu)
                if dom:
                    seen_cand_domains.add(dom)
                candidate_urls.append(u)
            if len(candidate_urls) >= fetch_pool_size:
                break

        query_hint_str = " ".join(clean_queries)
        pages: list[dict[str, str]] = []
        if wiki_pages:
            pages.append(wiki_pages[0])

        urls_to_fetch = candidate_urls[:fetch_pool_size]
        if urls_to_fetch:
            async def _safe_fetch(target_url: str) -> dict[str, str] | None:
                try:
                    return await asyncio.wait_for(
                        self.fetch_url_text(target_url, max_chars=2400, query_hint=query_hint_str),
                        timeout=5.5,
                    )
                except Exception:
                    return None

            fetched_list = await asyncio.gather(*(_safe_fetch(u) for u in urls_to_fetch))
            valid_fetched = [
                p for p in fetched_list
                if p and p.get("text") and len(p["text"].strip()) >= 180
            ]
            # Prioriza artículos completos (>= 480 chars) ordenados por densidad informativa antes que stubs cortos
            rich_fetched = sorted(
                [p for p in valid_fetched if len(p["text"].strip()) >= 480],
                key=lambda x: len(x["text"]),
                reverse=True,
            )
            stub_fetched = [p for p in valid_fetched if len(p["text"].strip()) < 480]
            for p in rich_fetched + stub_fetched:
                pages.append(p)
                if len(pages) >= max_pages_to_read:
                    break

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        domains_consulted: list[str] = []
        for p in pages:
            d = p.get("domain") or _root_domain(p.get("url") or "")
            if d and d not in domains_consulted:
                domains_consulted.append(d)
        for item in dedup_results:
            d = item.get("domain") or _root_domain(item.get("url") or "")
            if d and d not in domains_consulted:
                domains_consulted.append(d)

        distill_parts: list[str] = [
            f"Fecha actual: {now_str} | Sitios distintos consultados ({len(domains_consulted)}): {', '.join(domains_consulted[:12])}"
        ]
        reply_parts: list[str] = [
            f"Fecha actual: {now_str} | Sitios consultados ({len(domains_consulted)}): {', '.join(domains_consulted[:10])}"
        ]

        if pages:
            for idx, p in enumerate(pages, start=1):
                dom_lbl = p.get("domain") or _root_domain(p.get("url") or "") or "web"
                distill_parts.append(
                    f"[Lectura profunda #{idx} | {dom_lbl} | {p['title']}]:\n{p['text'][:1450]}"
                )
                reply_parts.append(
                    f"[Fuente {dom_lbl} - {p['title'][:80]}]: {p['text'][:650]}"
                )

        if dedup_results:
            fetched_domains = {p.get("domain") or _root_domain(p.get("url") or "") for p in pages}
            extra_lines = ["[Otros sitios y titulares distintos encontrados]:"]
            for idx, item in enumerate(dedup_results, start=1):
                dom_lbl = item.get("domain") or _root_domain(item.get("url") or "")
                date_tag = f" ({item['date']})" if item.get("date") else ""
                tag_extra = "" if dom_lbl not in fetched_domains else " (ya leída arriba)"
                extra_lines.append(
                    f"{idx}. [{dom_lbl}{tag_extra}] {item['title']}{date_tag} — {item['snippet'][:240]}"
                )
            distill_parts.append("\n".join(extra_lines))
            # En reply_parts solo snippets de dominios no leídos para cero repetición
            non_fetched_lines = [
                f"- [{item.get('domain') or _root_domain(item.get('url') or '')}] {item['title']}: {item['snippet'][:180]}"
                for item in dedup_results
                if (item.get("domain") or _root_domain(item.get("url") or "")) not in fetched_domains
            ][:6]
            if non_fetched_lines:
                reply_parts.append("[Otras fuentes distintas]:\n" + "\n".join(non_fetched_lines))

        source_urls: list[str] = []
        for p in pages:
            if p.get("url") and p["url"] not in source_urls:
                source_urls.append(p["url"])
        for item in dedup_results:
            u = item.get("url")
            if u and u not in source_urls:
                source_urls.append(u)
            if len(source_urls) >= 12:
                break

        distill_context = (
            "\n\n".join(distill_parts)[:10500] if (dedup_results or pages) else ""
        )
        reply_context = (
            "\n\n".join(reply_parts)[:3200] if (dedup_results or pages) else ""
        )
        out = {
            "queries": clean_queries,
            "results": dedup_results,
            "pages": pages,
            "domains_consulted": domains_consulted,
            "source_urls": source_urls[:12],
            "distill_context": distill_context,
            "reply_context": reply_context,
        }
        if clean_queries and not urls and not news and (out["results"] or out["pages"]):
            self._query_cache[cache_key] = (time.monotonic(), out)
            if len(self._query_cache) > 32:
                oldest = next(iter(self._query_cache))
                self._query_cache.pop(oldest, None)
        return out

    async def build_web_context(
        self,
        query: str,
        urls: list[str] | None = None,
        news: bool = False,
        do_search: bool = True,
    ) -> str:
        """Arma contexto multi-fuente diverso para consultas web directas."""
        if not do_search and not urls:
            return ""
        res = await self.deep_research(
            [query] if (do_search and query.strip()) else [],
            urls=urls,
            news=news,
            max_results_per_query=6,
            max_pages_to_read=4,
        )
        return str(res.get("reply_context") or "")[:3200]
