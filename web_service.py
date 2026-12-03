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
            ("es-es", "bing"),
            ("es-es", "auto"),
            ("us-en", "bing"),
        ]
        for reg, back in attempts:
            try:
                with DDGS(timeout=10) as ddgs:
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
                    with DDGS(timeout=10) as ddgs:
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
        for tag in soup(["script", "style", "nav", "footer", "noscript", "aside"]):
            tag.decompose()

        title = ""
        if soup.title and soup.title.string:
            title = re.sub(r"\s+", " ", soup.title.string).strip()

        raw_text = soup.get_text(separator="\n")
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines()]
        clean_lines = [ln for ln in lines if len(ln) >= 20]
        body_text = "\n".join(clean_lines)
        if not body_text:
            body_text = re.sub(r"\s+", " ", raw_text).strip()

        return {
            "url": final_url,
            "title": title or final_url,
            "text": body_text[:max_chars],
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
