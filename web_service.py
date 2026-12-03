import asyncio
import ipaddress
import logging
import os
import re
import socket
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup
from ddgs import DDGS

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>()\"']+", re.IGNORECASE)
_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|bmp|svg)(?:\?|$)", re.IGNORECASE)

_NEWS_RE = re.compile(
    r"\b(?:noticias?|que\s+paso\s+hoy|última\s+hora|ultima\s+hora|reciente|hoy\s+en)\b",
    re.IGNORECASE,
)
_AUTO_SEARCH_RE = re.compile(
    r"(?:\b(?:busca(?:me|lo|la)?|googlea|investiga|averigua|noticias?|precio\s+del?|"
    r"d[oó]lar|euro|bitcoin|btc|cotizaci[oó]n|clima|temperatura\s+en|tiempo\s+en|"
    r"qui[eé]n\s+gan[oó]|resultado\s+del?|marcador\s+de|cu[aá]ndo\s+sale|fecha\s+de\s+estreno|"
    r"[uú]ltima\s+versi[oó]n|actualmente|en\s+2026|en\s+2025)\b)",
    re.IGNORECASE,
)
_SEARCH_QUERY_STRIP_RE = re.compile(
    r"^\s*(?:(?:oye|ey|hey|hola)\s+)?(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)?[\s,:-]*"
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
    r"historia\s+de|recomi[eé]ndame|mejor\s+que|vs|comparativa|explica|expl[ií]came|"
    r"error|soluci[oó]n)\b)",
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
    }
)
_PREFERRED_HOSTS = (
    "wikipedia.org",
    "fandom.com",
    "nvidia.com",
    "amd.com",
    "intel.com",
    "techpowerup.com",
    "python.org",
    "github.com",
    "developer.mozilla.org",
    "xataka.com",
    "3djuegos.com",
    "vandal.elespanol.com",
    "bbc.com",
    "reuters.com",
    "elpais.com",
)


class WebService:
    """Acceso a internet en tiempo real: búsqueda DuckDuckGo (ddgs) y lectura segura de URLs."""

    def __init__(self, timeout: float = 12.0) -> None:
        self.timeout = timeout
        self.enabled = os.getenv("WEB_SEARCH_ENABLED", "true").strip().lower() in (
            "true",
            "1",
            "on",
            "yes",
            "si",
        )
        self.auto_verify_enabled = os.getenv("AUTO_WEB_VERIFY_ENABLED", "true").strip().lower() in (
            "true",
            "1",
            "on",
            "yes",
            "si",
            "sí",
        )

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
            if host in ("cdn.discordapp.com", "media.discordapp.net") and _IMAGE_EXT_RE.search(
                cleaned
            ):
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
        if len(clean) < 8:
            return False
        if _CASUAL_SOCIAL_ONLY_RE.match(clean):
            return False
        needs_search, _ = cls.should_auto_search(clean)
        if needs_search:
            return True
        if "?" in clean:
            return True
        return bool(_FACTUAL_VERIFY_RE.search(clean))

    @staticmethod
    def _is_safe_public_url(url: str) -> bool:
        """Valida esquema http/https y bloquea destinos locales/privados (anti-SSRF)."""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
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
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False
        return True

    @staticmethod
    def _sync_ddgs_search(query: str, max_results: int, news: bool) -> list[dict[str, str]]:
        results: list[dict[str, str]] = []
        raw_items: list[dict[str, Any]] = []
        attempts = [
            ("es-es", "auto"),
            ("es-es", "bing"),
            ("wt-wt", "auto"),
            ("us-en", "bing"),
        ]
        for reg, back in attempts:
            try:
                with DDGS(timeout=7) as ddgs:
                    if news:
                        raw_items = list(
                            ddgs.news(query, region=reg, backend=back, max_results=max_results)
                        )
                    else:
                        raw_items = list(
                            ddgs.text(query, region=reg, backend=back, max_results=max_results)
                        )
                if raw_items:
                    break
            except Exception:
                continue

        if news and not raw_items:
            for reg, back in attempts:
                try:
                    with DDGS(timeout=7) as ddgs:
                        raw_items = list(
                            ddgs.text(query, region=reg, backend=back, max_results=max_results)
                        )
                    if raw_items:
                        break
                except Exception:
                    continue

        for item in raw_items[:max_results]:
            title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
            url = str(item.get("href") or item.get("url") or "").strip()
            snippet = re.sub(
                r"\s+",
                " ",
                str(item.get("body") or item.get("excerpt") or item.get("snippet") or ""),
            ).strip()
            date = str(item.get("date") or "").strip()
            if title or snippet:
                results.append(
                    {
                        "title": title or "Sin título",
                        "url": url,
                        "snippet": snippet,
                        "date": date,
                    }
                )
        return results

    async def search_web(
        self,
        query: str,
        max_results: int = 5,
        news: bool = False,
    ) -> list[dict[str, str]]:
        """Busca en la web usando DuckDuckGo (ddgs) sin bloquear el event loop."""
        clean_q = re.sub(r"\s+", " ", query or "").strip()
        if not clean_q:
            return []
        try:
            return await asyncio.to_thread(
                self._sync_ddgs_search, clean_q, max_results, news
            )
        except Exception as exc:
            logger.warning("Fallo búsqueda web para '%s': %s", clean_q[:80], exc)
            return []

    async def fetch_url_text(
        self,
        url: str,
        max_chars: int = 3500,
    ) -> dict[str, str] | None:
        """Descarga y extrae texto limpio de una página web pública."""
        safe = await asyncio.to_thread(self._is_safe_public_url, url)
        if not safe:
            logger.warning("URL bloqueada por seguridad/privacidad: %s", url)
            return None

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    if resp.status >= 400:
                        return None
                    final_url = str(resp.url)
                    if not await asyncio.to_thread(self._is_safe_public_url, final_url):
                        return None

                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if not any(t in ctype for t in ("text/html", "text/plain", "application/xhtml")):
                        return None

                    raw_bytes = await resp.content.read(2 * 1024 * 1024)
                    charset = resp.charset or "utf-8"
                    raw_html = raw_bytes.decode(charset, errors="replace")
        except Exception as exc:
            logger.warning("Error descargando URL %s: %s", url, exc)
            return None

        if "text/plain" in ctype:
            clean_txt = re.sub(r"\s+", " ", raw_html).strip()[:max_chars]
            return {"url": final_url, "title": final_url, "text": clean_txt}

        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "aside", "form", "iframe", "svg"]):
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

        main_container = soup.find("article") or soup.find("main")
        body_text = ""
        if main_container is not None:
            raw_main = main_container.get_text(separator="\n")
            main_lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_main.splitlines()]
            main_clean = "\n".join(ln for ln in main_lines if len(ln) >= 20)
            if len(main_clean) >= 250:
                body_text = main_clean

        if not body_text:
            raw_text = soup.get_text(separator="\n")
            lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
            clean_lines = [ln for ln in lines if len(ln) >= 20]
            body_text = "\n".join(clean_lines)
            if not body_text:
                body_text = re.sub(r"\s+", " ", raw_text).strip()

        if meta_desc and meta_desc[:60].lower() not in body_text[:400].lower():
            body_text = f"{meta_desc}\n{body_text}".strip()

        return {
            "url": final_url,
            "title": title or final_url,
            "text": body_text[:max_chars],
        }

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
        return True, 1

    async def deep_research(
        self,
        queries: list[str],
        *,
        urls: list[str] | None = None,
        news: bool = False,
        max_results_per_query: int = 5,
        max_pages_to_read: int = 2,
    ) -> dict[str, Any]:
        """Realiza búsqueda multiconsulta en DuckDuckGo y lee páginas relevantes en paralelo."""
        clean_queries: list[str] = []
        seen_q: set[str] = set()
        for q in queries or []:
            cq = re.sub(r"\s+", " ", q or "").strip()
            cq = _SEARCH_QUERY_STRIP_RE.sub("", cq).strip() or cq
            if cq and cq.lower() not in seen_q:
                seen_q.add(cq.lower())
                clean_queries.append(cq[:160])
            if len(clean_queries) >= 2:
                break

        raw_batches: list[list[dict[str, str]]] = []
        if clean_queries:
            raw_batches = list(
                await asyncio.gather(
                    *(
                        self.search_web(q, max_results=max_results_per_query, news=news)
                        for q in clean_queries
                    )
                )
            )

        dedup_results: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        for batch in raw_batches:
            for item in batch:
                u = item.get("url") or ""
                cu = self._canonical_url(u)
                key = cu or item.get("title", "")
                if key and key not in seen_urls:
                    seen_urls.add(key)
                    dedup_results.append(item)

        if news and clean_queries and len(dedup_results) < 3:
            extra_web = await self.search_web(
                clean_queries[0], max_results=max_results_per_query, news=False
            )
            for item in extra_web:
                u = item.get("url") or ""
                key = self._canonical_url(u) or item.get("title", "")
                if key and key not in seen_urls:
                    seen_urls.add(key)
                    dedup_results.append(item)

        dedup_results = dedup_results[:8]

        candidate_urls: list[str] = []
        seen_cand: set[str] = set()
        for u in urls or []:
            cu = self._canonical_url(u)
            if cu and cu not in seen_cand:
                seen_cand.add(cu)
                candidate_urls.append(u)

        ranked_results = sorted(
            enumerate(dedup_results[:6]),
            key=lambda pair: (self._host_priority(pair[1].get("url") or "")[1], pair[0]),
        )
        for _, item in ranked_results:
            u = item.get("url") or ""
            cu = self._canonical_url(u)
            allowed, _ = self._host_priority(u)
            if allowed and u and cu not in seen_cand:
                seen_cand.add(cu)
                candidate_urls.append(u)

        urls_to_fetch = candidate_urls[:max_pages_to_read]
        pages: list[dict[str, str]] = []
        if urls_to_fetch:
            async def _safe_fetch(target_url: str) -> dict[str, str] | None:
                try:
                    return await asyncio.wait_for(
                        self.fetch_url_text(target_url, max_chars=2400),
                        timeout=8.0,
                    )
                except Exception:
                    return None

            fetched_list = await asyncio.gather(*(_safe_fetch(u) for u in urls_to_fetch))
            pages = [p for p in fetched_list if p and p.get("text")]

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        distill_parts: list[str] = [f"Fecha actual: {now_str}"]
        reply_parts: list[str] = [f"Fecha actual: {now_str}"]

        if dedup_results:
            res_lines = ["[Resultados de búsqueda]:"]
            for idx, item in enumerate(dedup_results, start=1):
                date_tag = f" ({item['date']})" if item.get("date") else ""
                res_lines.append(
                    f"{idx}. {item['title']}{date_tag} — {item['snippet']} [{item['url']}]"
                )
            res_block = "\n".join(res_lines)
            distill_parts.append(res_block)
            reply_parts.append("\n".join(res_lines[:6]))

        if pages:
            full_page_blocks = [
                f"[Lectura completa de {p['title']} ({p['url']})]:\n{p['text']}"
                for p in pages
            ]
            compact_page_blocks = [
                f"[Lectura de {p['title']} ({p['url']})]:\n{p['text'][:1000]}"
                for p in pages
            ]
            distill_parts.extend(full_page_blocks)
            reply_parts.extend(compact_page_blocks)

        source_urls: list[str] = []
        for p in pages:
            if p.get("url") and p["url"] not in source_urls:
                source_urls.append(p["url"])
        for item in dedup_results[:5]:
            u = item.get("url")
            if u and u not in source_urls:
                source_urls.append(u)

        distill_context = (
            "\n\n".join(distill_parts)[:5500] if (dedup_results or pages) else ""
        )
        reply_context = (
            "\n\n".join(reply_parts)[:2800] if (dedup_results or pages) else ""
        )
        return {
            "queries": clean_queries,
            "results": dedup_results,
            "pages": pages,
            "source_urls": source_urls[:8],
            "distill_context": distill_context,
            "reply_context": reply_context,
        }

    async def build_web_context(
        self,
        query: str,
        urls: list[str] | None = None,
        news: bool = False,
        do_search: bool = True,
    ) -> str:
        """Arma un bloque compacto con resultados web y contenido de URLs para el LLM."""
        sections: list[str] = [f"Fecha actual: {datetime.now().strftime('%Y-%m-%d %H:%M')}"]

        if urls:
            for u in urls[:2]:
                page = await self.fetch_url_text(u, max_chars=1400)
                if page and page.get("text"):
                    sections.append(
                        f"[Contenido de {page['title']} ({page['url']})]:\n{page['text']}"
                    )

        if do_search and query.strip():
            cleaned_q = _SEARCH_QUERY_STRIP_RE.sub("", query).strip() or query.strip()
            results = await self.search_web(cleaned_q, max_results=5, news=news)
            if results:
                res_lines = ["[Resultados recientes de internet]:"]
                for idx, item in enumerate(results, start=1):
                    date_tag = f" ({item['date']})" if item.get("date") else ""
                    res_lines.append(
                        f"{idx}. {item['title']}{date_tag} — {item['snippet']} [{item['url']}]"
                    )
                sections.append("\n".join(res_lines))

        if len(sections) <= 1:
            return ""
        joined = "\n\n".join(sections)
        return joined[:2400]
