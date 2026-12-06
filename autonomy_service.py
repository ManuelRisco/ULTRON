import ast
import asyncio
from datetime import datetime, timedelta
import inspect
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

from dotenv import load_dotenv

import database
import ollama_client
from ollama_client import (
    PRIORITY_INTERACTIVE,
    get_memory_bg_priority,
    ollama_chat,
)

load_dotenv()

logger = logging.getLogger(__name__)

_CODE_FENCE_RE = re.compile(r"^```(?:json|python|py)?\s*|\s*```$", re.IGNORECASE)
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

SAFE_IMPORTS: frozenset[str] = frozenset(
    {
        "math",
        "random",
        "datetime",
        "json",
        "re",
        "statistics",
        "collections",
        "itertools",
        "string",
        "unicodedata",
        "decimal",
        "fractions",
        "hashlib",
        "base64",
        "urllib.parse",
        "typing",
        "functools",
        "operator",
    }
)

FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "input",
        "breakpoint",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "dir",
        "type",
        "object",
        "super",
        "memoryview",
        "help",
        "exit",
        "quit",
        "__builtins__",
        "__loader__",
        "__spec__",
        "__package__",
        "__file__",
        "__name__",
    }
)

FORBIDDEN_ATTRS: frozenset[str] = frozenset(
    {
        "gi_frame",
        "gi_code",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "tb_frame",
        "tb_next",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
        "func_globals",
        "func_code",
        "mro",
        "subclasses",
    }
)

_MAX_SKILL_CODE_CHARS = 12000


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
        "si",
        "sí",
        "enabled",
        "activo",
        "activado",
    )


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    cleaned = _CODE_FENCE_RE.sub("", text).strip()
    candidates = [cleaned]
    match = _JSON_OBJECT_RE.search(cleaned)
    if match:
        candidates.append(match.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _strip_code_fences(raw_code: str) -> str:
    txt = (raw_code or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def validate_skill_code(code: str) -> tuple[bool, str]:
    """Verifica estáticamente por AST que una habilidad Python cumpla la sandbox segura."""
    clean_code = _strip_code_fences(code)
    if not clean_code:
        return False, "Código vacío."
    if len(clean_code) > _MAX_SKILL_CODE_CHARS:
        return False, f"Código excede el máximo permitido ({_MAX_SKILL_CODE_CHARS} caracteres)."

    try:
        tree = ast.parse(clean_code, filename="<ultron_skill>", mode="exec")
    except SyntaxError as exc:
        return False, f"Error de sintaxis en línea {exc.lineno}: {exc.msg}"

    has_valid_run = False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run":
            total_pos = len(node.args.posonlyargs) + len(node.args.args)
            if total_pos >= 1 or node.args.vararg is not None:
                has_valid_run = True

    if not has_valid_run:
        return False, "La habilidad debe definir `def run(ctx):` o `async def run(ctx):`."

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = (alias.name or "").strip()
                if mod not in SAFE_IMPORTS:
                    return False, f"Import prohibido: '{mod}'."
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                return False, "Imports relativos prohibidos."
            mod = (node.module or "").strip()
            for alias in node.names:
                if alias.name == "*":
                    return False, "Import con '*' prohibido."
            if mod == "urllib":
                if not all(alias.name == "parse" for alias in node.names):
                    return False, "Solo se permite `from urllib import parse`."
            elif mod not in SAFE_IMPORTS:
                return False, f"Import prohibido: 'from {mod} import ...'."
        elif isinstance(node, ast.While):
            if isinstance(node.test, ast.Constant) and bool(node.test.value):
                has_exit = any(
                    isinstance(sub, (ast.Break, ast.Return, ast.Raise))
                    for sub in ast.walk(node)
                )
                if not has_exit:
                    return False, "Bucle infinito (`while True` sin break/return) prohibido."
        elif isinstance(node, ast.Global):
            return False, "Uso de `global` prohibido en habilidades dinámicas."
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                return False, f"Identificador prohibido: '{node.id}'."
        elif isinstance(node, ast.Attribute):
            attr = node.attr or ""
            if attr.startswith("__") or attr in FORBIDDEN_ATTRS:
                return False, f"Atributo prohibido: '.{attr}'."

    try:
        compile(tree, "<ultron_skill>", "exec")
    except Exception as exc:
        return False, f"Error compilando AST: {exc}"

    return True, "OK"


_STDLIB_RUNTIME_DEPS: frozenset[str] = frozenset(
    {
        "time",
        "_strptime",
        "_datetime",
        "_locale",
        "locale",
        "codecs",
        "encodings",
        "binascii",
        "bisect",
        "_bisect",
        "_collections",
        "_hashlib",
        "_operator",
    }
)


def _safe_import(
    name: str,
    globals_dict: Any = None,
    locals_dict: Any = None,
    fromlist: tuple[str, ...] = (),
    level: int = 0,
) -> Any:
    if level != 0:
        raise ImportError("Relative imports are blocked.")
    if name in SAFE_IMPORTS or name in _STDLIB_RUNTIME_DEPS:
        return __import__(name, globals_dict, locals_dict, fromlist, 0)
    if name == "urllib" and fromlist and all(f == "parse" for f in fromlist):
        return __import__(name, globals_dict, locals_dict, fromlist, 0)
    raise ImportError(f"Module '{name}' is not allowed in Ultron skill sandbox.")


_SAFE_BUILTINS: dict[str, Any] = {
    "__import__": _safe_import,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "Exception": Exception,
    "ValueError": ValueError,
    "KeyError": KeyError,
    "TypeError": TypeError,
    "ZeroDivisionError": ZeroDivisionError,
    "IndexError": IndexError,
    "RuntimeError": RuntimeError,
}


class _ScopedDynamicDB:
    """API controlada hacia PostgreSQL restringida exclusivamente a tablas ultron_ext_*."""

    def __init__(self, guild_id: int | None, *, dry_run: bool = False) -> None:
        self._guild_id = guild_id
        self._dry_run = dry_run
        self._mock_rows: dict[str, list[dict[str, Any]]] = {}

    def list_tables(self) -> list[dict[str, Any]]:
        if self._dry_run:
            return []
        return database.list_dynamic_tables(guild_id=self._guild_id, include_global=True)

    def create_table(
        self,
        table_name: str,
        purpose: str,
        columns: list[dict[str, Any]],
        reason: str = "",
    ) -> dict[str, Any]:
        clean_t = database.validate_dynamic_table_name(table_name)
        clean_cols = database.normalize_dynamic_columns(columns)
        if self._dry_run:
            return {
                "table_name": clean_t,
                "purpose": purpose,
                "columns_json": clean_cols,
                "row_count": 0,
            }
        return database.create_dynamic_table(
            clean_t,
            purpose,
            clean_cols,
            guild_id=self._guild_id,
            created_by="ultron_skill",
            reason=reason or None,
        )

    def add_column(
        self,
        table_name: str,
        col_name: str,
        col_type: str = "TEXT",
        description: str = "",
    ) -> dict[str, Any]:
        clean_t = database.validate_dynamic_table_name(table_name)
        database.normalize_dynamic_columns([{"name": col_name, "type": col_type, "description": description}])
        if self._dry_run:
            return {"table_name": clean_t, "column": col_name}
        return database.add_dynamic_table_column(clean_t, col_name, col_type, description)

    def insert(self, table_name: str, data: dict[str, Any]) -> dict[str, Any]:
        clean_t = database.validate_dynamic_table_name(table_name)
        if self._dry_run:
            bucket = self._mock_rows.setdefault(clean_t, [])
            row = {"id": len(bucket) + 1, "guild_id": self._guild_id, **(data or {})}
            bucket.append(row)
            return row
        return database.insert_dynamic_row(clean_t, data, guild_id=self._guild_id)

    def update(self, table_name: str, row_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        clean_t = database.validate_dynamic_table_name(table_name)
        if self._dry_run:
            return {"id": int(row_id), **(data or {})}
        return database.update_dynamic_row(clean_t, int(row_id), data, guild_id=self._guild_id)

    def query(
        self,
        table_name: str,
        *,
        filters: dict[str, Any] | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        clean_t = database.validate_dynamic_table_name(table_name)
        if self._dry_run:
            return list(self._mock_rows.get(clean_t, []))[: max(1, min(20, int(limit)))]
        return database.query_dynamic_rows(
            clean_t,
            guild_id=self._guild_id,
            filters=filters,
            search=search,
            limit=max(1, min(50, int(limit))),
        )


class _ScopedMemory:
    """Vista de solo lectura hacia recuerdos del servidor para habilidades dinámicas."""

    def __init__(
        self,
        guild_id: int | None,
        author_id: int | None,
        *,
        dry_run: bool = False,
    ) -> None:
        self._guild_id = guild_id
        self._author_id = author_id
        self._dry_run = dry_run

    def get_user_facts(self, user_id: int | None = None) -> list[str]:
        if self._dry_run:
            return []
        uid = int(user_id) if user_id is not None else self._author_id
        if uid is None:
            return []
        facts_map = database.get_facts_for_users([uid], self._guild_id)
        return [str(r.get("fact") or "") for r in (facts_map.get(uid) or []) if r.get("fact")]

    def get_server_lore(self, limit: int = 8) -> list[dict[str, str]]:
        if self._dry_run:
            return []
        items = database.get_server_lore(self._guild_id, limit=max(1, min(15, int(limit))))
        return [
            {
                "title": str(it.get("title") or ""),
                "description": str(it.get("description") or ""),
                "category": str(it.get("category") or ""),
            }
            for it in items
        ]

    def get_thoughts(self, limit: int = 4) -> list[str]:
        if self._dry_run:
            return []
        items = database.get_recent_thoughts(max(1, min(8, int(limit))))
        return [str(t.get("content") or "") for t in items if t.get("content")]


class AutonomyService:
    """Motor de auto-extensión segura: tablas dinámicas ultron_ext_* y habilidades Python/datos."""

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: float = 130.0,
        skills_dir: str | Path | None = None,
    ) -> None:
        self.base_url = base_url or os.getenv(
            "OLLAMA_BASE_URL", "http://localhost:11434/v1"
        )
        self.model = model or os.getenv(
            "OLLAMA_MODEL", "huihui_ai/qwen2.5-vl-abliterated:7b"
        )
        self.timeout = float(timeout)
        self.num_ctx = max(4096, int(os.getenv("OLLAMA_NUM_CTX", "8192") or 8192))
        self.skills_dir = (
            Path(skills_dir)
            if skills_dir
            else (Path(__file__).resolve().parent / "dynamic_skills")
        )
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.enabled = _env_flag("AUTONOMY_SELF_EXTEND_ENABLED", True)
        self.max_tables = max(5, int(os.getenv("AUTONOMY_MAX_TABLES", "30") or 30))
        self.max_skills = max(5, int(os.getenv("AUTONOMY_MAX_SKILLS", "40") or 40))
        self.exec_timeout = max(1.0, float(os.getenv("AUTONOMY_SKILL_TIMEOUT_SEC", "5.0") or 5.0))
        self.review_cooldown_minutes = max(
            15, int(os.getenv("AUTONOMY_REVIEW_COOLDOWN_MINUTES", "120") or 120)
        )
        self._review_lock = asyncio.Lock()
        self._skills_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self._last_failure_at: float = 0.0

    def invalidate_cache(self, guild_id: int | None = None) -> None:
        if guild_id is None:
            self._skills_cache.clear()
        else:
            self._skills_cache.pop(int(guild_id), None)
            self._skills_cache.pop(0, None)

    def _write_skill_file(self, skill_row: dict[str, Any]) -> Path | None:
        code = _strip_code_fences(str(skill_row.get("code") or ""))
        if skill_row.get("skill_type") != "python" or not code:
            return None
        clean_name = database.validate_skill_name(str(skill_row["name"]))
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        target = self.skills_dir / f"{clean_name}.py"
        header = (
            f"# Ultron dynamic skill: {clean_name} (v{skill_row.get('version', 1)})\n"
            f"# Description: {re.sub(r'\\s+', ' ', str(skill_row.get('description') or '')).strip()}\n"
            f"# Triggers: {', '.join(skill_row.get('trigger_patterns') or [])}\n\n"
        )
        target.write_text(header + code + "\n", encoding="utf-8")
        return target

    def sync_skills_from_db(self, guild_id: int | None = None) -> int:
        """Sincroniza el espejo local `dynamic_skills/*.py` desde `ultron_skills`."""
        skills = database.list_ultron_skills(guild_id=guild_id, only_active=True, limit=100)
        written = 0
        for sk in skills:
            if sk.get("skill_type") == "python" and sk.get("code"):
                ok, _ = validate_skill_code(str(sk["code"]))
                if ok:
                    self._write_skill_file(sk)
                    written += 1
        self.invalidate_cache(guild_id)
        return written

    def _get_cached_active_skills(self, guild_id: int | None) -> list[dict[str, Any]]:
        key = int(guild_id) if guild_id is not None else 0
        now_m = time.monotonic()
        cached = self._skills_cache.get(key)
        if cached and (now_m - cached[0]) < 45.0:
            return cached[1]
        skills = database.list_ultron_skills(guild_id=guild_id, only_active=True, limit=60)
        self._skills_cache[key] = (now_m, skills)
        return skills

    async def dry_run_skill(
        self,
        code: str,
        *,
        guild_id: int | None = None,
        sample_message: str = "prueba",
    ) -> tuple[bool, str]:
        """Valida AST y ejecuta en seco la habilidad contra mocks con timeout estricto."""
        clean_code = _strip_code_fences(code)
        ok, reason = validate_skill_code(clean_code)
        if not ok:
            return False, reason

        mock_ctx: dict[str, Any] = {
            "guild_id": guild_id,
            "channel_id": 0,
            "author_id": 0,
            "author_name": "UsuarioPrueba",
            "message": sample_message,
            "args": sample_message,
            "db": _ScopedDynamicDB(guild_id, dry_run=True),
            "memory": _ScopedMemory(guild_id, 0, dry_run=True),
            "now_iso": datetime.now().isoformat(timespec="seconds"),
        }

        try:
            out = await self._run_python_code_sandboxed(
                clean_code, mock_ctx, timeout_sec=min(2.5, self.exec_timeout)
            )
            if out is not None and not isinstance(out, str):
                return False, f"run(ctx) debe devolver str o None, devolvió {type(out).__name__}."
            return True, (out or "OK")[:240]
        except Exception as exc:
            return False, f"Fallo en prueba en seco: {type(exc).__name__}: {exc}"

    async def _run_python_code_sandboxed(
        self,
        clean_code: str,
        ctx: dict[str, Any],
        *,
        timeout_sec: float,
    ) -> str | None:
        ns: dict[str, Any] = {
            "__builtins__": dict(_SAFE_BUILTINS),
            "db": ctx.get("db"),
            "memory": ctx.get("memory"),
        }
        compiled = compile(clean_code, "<ultron_skill>", "exec")

        def _load_and_detect() -> Any:
            exec(compiled, ns, ns)
            fn = ns.get("run")
            if not callable(fn):
                raise RuntimeError("No se encontró una función invocable `run(ctx)`.")
            return fn

        fn = await asyncio.wait_for(asyncio.to_thread(_load_and_detect), timeout=min(1.5, timeout_sec))

        if inspect.iscoroutinefunction(fn):
            result = await asyncio.wait_for(fn(ctx), timeout=timeout_sec)
        else:
            result = await asyncio.wait_for(asyncio.to_thread(fn, ctx), timeout=timeout_sec)

        if result is None:
            return None
        if isinstance(result, (dict, list)):
            return json.dumps(result, ensure_ascii=False)[:1800]
        return str(result).strip()[:1800]

    def _run_data_skill_sync(
        self,
        skill_row: dict[str, Any],
        *,
        guild_id: int | None,
        author_name: str,
        message_text: str,
    ) -> str:
        tname = skill_row.get("target_table")
        if not tname:
            return ""
        cfg = skill_row.get("config_json") if isinstance(skill_row.get("config_json"), dict) else {}
        mode = str(cfg.get("mode") or "auto").lower()
        msg_low = (message_text or "").lower()
        is_query = mode == "query" or (
            mode == "auto"
            and bool(
                re.search(
                    r"\b(?:ver|lista|listar|mostrar|muestra|cu[aá]l|cu[aá]les|qu[eé]\s+hay|ranking|top|buscar|historial)\b",
                    msg_low,
                )
            )
        )
        if is_query:
            rows = database.query_dynamic_rows(tname, guild_id=guild_id, limit=10)
            if not rows:
                return f"La tabla `{tname}` todavía no tiene registros."
            lines = [f"Registros recientes de `{tname}`:"]
            for r in rows[:8]:
                pairs = [
                    f"{k}={v}"
                    for k, v in r.items()
                    if k not in ("guild_id", "search_text", "created_at", "updated_at")
                    and v is not None
                    and str(v).strip() != ""
                ]
                lines.append("- " + ", ".join(pairs)[:220])
            return "\n".join(lines)

        meta = database.get_dynamic_table_meta(tname)
        if not meta:
            return ""
        cols = [
            str(c.get("name"))
            for c in (meta.get("columns_json") or [])
            if isinstance(c, dict) and c.get("name")
        ]
        payload: dict[str, Any] = {}
        for col in cols:
            if col in ("autor", "usuario", "user", "author", "persona", "quien"):
                payload[col] = author_name
            elif col in ("detalle", "contenido", "texto", "nota", "descripcion", "mensaje", "registro", "valor", "evento"):
                payload[col] = message_text[:500]
        if not payload and cols:
            payload[cols[0]] = message_text[:500]
        row = database.insert_dynamic_row(tname, payload, guild_id=guild_id)
        return f"Guardado registro #{row.get('id')} en `{tname}`."

    async def execute_skill(
        self,
        skill_row: dict[str, Any],
        *,
        guild_id: int | None,
        channel_id: int | None,
        author_id: int | None,
        author_name: str,
        message_text: str,
        args_text: str = "",
    ) -> dict[str, Any]:
        """Ejecuta una habilidad activa dentro de la sandbox con timeout y circuit breaker."""
        sname = str(skill_row.get("name") or "")
        stype = str(skill_row.get("skill_type") or "python")
        cfg = skill_row.get("config_json") if isinstance(skill_row.get("config_json"), dict) else {}
        direct_reply = bool(cfg.get("direct_reply", False))

        try:
            if stype == "data":
                output = await asyncio.to_thread(
                    self._run_data_skill_sync,
                    skill_row,
                    guild_id=guild_id,
                    author_name=author_name,
                    message_text=message_text,
                )
            else:
                code = _strip_code_fences(str(skill_row.get("code") or ""))
                ok, reason = validate_skill_code(code)
                if not ok:
                    raise RuntimeError(f"AST rechazado: {reason}")
                ctx: dict[str, Any] = {
                    "guild_id": guild_id,
                    "channel_id": channel_id,
                    "author_id": author_id,
                    "author_name": author_name,
                    "message": message_text,
                    "args": args_text or message_text,
                    "db": _ScopedDynamicDB(guild_id, dry_run=False),
                    "memory": _ScopedMemory(guild_id, author_id, dry_run=False),
                    "now_iso": datetime.now().isoformat(timespec="seconds"),
                }
                output = await self._run_python_code_sandboxed(
                    code, ctx, timeout_sec=self.exec_timeout
                ) or ""

            await asyncio.to_thread(database.record_ultron_skill_run, sname, success=True)
            return {
                "ok": True,
                "skill_name": sname,
                "description": str(skill_row.get("description") or ""),
                "output": output.strip(),
                "direct_reply": direct_reply,
            }
        except Exception as exc:
            err_txt = f"{type(exc).__name__}: {exc}"
            logger.warning("Error ejecutando habilidad dinámica '%s': %s", sname, err_txt)
            updated = await asyncio.to_thread(
                database.record_ultron_skill_run,
                sname,
                success=False,
                error_msg=err_txt,
                max_consecutive_errors=3,
            )
            if updated and updated.get("status") == "error":
                logger.warning("Circuit breaker desactivó habilidad '%s' tras 3 errores consecutivos.", sname)
                self.invalidate_cache(guild_id)
            return {
                "ok": False,
                "skill_name": sname,
                "description": str(skill_row.get("description") or ""),
                "output": "",
                "error": err_txt,
                "direct_reply": False,
            }

    @staticmethod
    def _matches_skill_triggers(
        skill_row: dict[str, Any],
        message_text: str,
    ) -> tuple[bool, str]:
        text = (message_text or "").strip()
        if not text:
            return False, ""
        text_low = text.lower()
        patterns = skill_row.get("trigger_patterns") or []
        for pat in patterns:
            p = str(pat or "").strip()
            if not p or len(p) > 140:
                continue
            try:
                m = re.search(p, text, re.IGNORECASE)
                if m:
                    tail = text[m.end():].strip(" :,-")
                    return True, (tail or text)
            except re.error:
                if p.lower() in text_low:
                    return True, text
        return False, ""

    async def match_and_run_skill(
        self,
        *,
        guild_id: int | None,
        channel_id: int | None,
        author_id: int | None,
        author_name: str,
        message_text: str,
        addressed: bool = True,
    ) -> dict[str, Any] | None:
        """Busca si alguna habilidad activa de Ultron aplica al mensaje y la ejecuta."""
        if not self.enabled or not (message_text or "").strip():
            return None
        skills = await asyncio.to_thread(self._get_cached_active_skills, guild_id)
        if not skills:
            return None

        for sk in skills:
            cfg = sk.get("config_json") if isinstance(sk.get("config_json"), dict) else {}
            if not addressed and not bool(cfg.get("auto_passive", False)):
                continue
            matched, args_txt = self._matches_skill_triggers(sk, message_text)
            if not matched:
                continue
            res = await self.execute_skill(
                sk,
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                author_name=author_name,
                message_text=message_text,
                args_text=args_txt,
            )
            if res.get("ok") and res.get("output"):
                res["context_text"] = (
                    f"[Habilidad propia `{res['skill_name']}` ({res['description']})]:\n"
                    f"{res['output']}"
                )
                return res
        return None

    def format_dynamic_memory_context(
        self,
        guild_id: int | None,
        query_text: str,
        *,
        max_chars: int = 650,
    ) -> str:
        """Formatea datos relevantes de tablas ultron_ext_* y resumen de capacidades creadas por Ultron."""
        tables = database.list_dynamic_tables(guild_id=guild_id, include_global=True, limit=15)
        skills = database.list_ultron_skills(guild_id=guild_id, only_active=True, limit=15)
        if not tables and not skills:
            return ""

        parts: list[str] = []
        if query_text:
            hits = database.search_dynamic_tables_memory(
                guild_id, query_text, max_tables=6, rows_per_table=3
            )
            for h in hits[:3]:
                short_n = h["table_name"].removeprefix("ultron_ext_")
                row_strs: list[str] = []
                for r in h["rows"][:3]:
                    vals = [
                        f"{k}:{v}"
                        for k, v in r.items()
                        if k not in ("id", "guild_id", "search_text", "created_at", "updated_at")
                        and v is not None
                        and str(v).strip() != ""
                    ]
                    if vals:
                        row_strs.append("; ".join(vals)[:130])
                if row_strs:
                    parts.append(f"Tabla propia `{short_n}` ({h['purpose'][:80]}): " + " | ".join(row_strs))

        # Si preguntan por sus capacidades o ya tiene tablas/skills, darle conciencia compacta
        q_low = (query_text or "").lower()
        meta_query = bool(
            re.search(
                r"\b(?:tabla|tablas|base\s+de\s+datos|funci[oó]n|funciones|habilidad|habilidades|skills?|m[oó]dulos?|creaste|integraste|capacidades)\b",
                q_low,
            )
        )
        if meta_query or not parts:
            cap_bits: list[str] = []
            if tables:
                t_list = ", ".join(
                    f"{t['table_name']} ({t['row_count']} filas)"
                    for t in tables[:6]
                )
                cap_bits.append(f"Tablas propias creadas por ti: {t_list}")
            if skills:
                s_list = ", ".join(
                    f"{s['name']} ({s['description'][:50]})"
                    for s in skills[:6]
                )
                cap_bits.append(f"Habilidades propias creadas por ti: {s_list}")
            if cap_bits and (meta_query or len(parts) == 0):
                parts.append(" | ".join(cap_bits))

        txt = "\n".join(parts).strip()
        if len(txt) > max_chars:
            txt = txt[: max_chars - 3].rstrip() + "..."
        return txt

    async def propose_and_build_table(
        self,
        guild_id: int | None,
        need_description: str,
        *,
        created_by: str = "ultron_auto",
        interactive: bool = True,
    ) -> dict[str, Any]:
        """Ultron diseña y crea por su cuenta una nueva tabla ultron_ext_* en PostgreSQL."""
        existing = await asyncio.to_thread(database.list_dynamic_tables, guild_id, limit=self.max_tables)
        if len(existing) >= self.max_tables:
            return {
                "ok": False,
                "error": f"Ya alcanzaste el límite de {self.max_tables} tablas dinámicas activas.",
            }

        existing_summary = (
            "\n".join(
                f"- {t['table_name']}: {t['purpose']} (cols: {', '.join(c.get('name', '') for c in (t.get('columns_json') or []) if isinstance(c, dict))})"
                for t in existing[:15]
            )
            if existing
            else "(ninguna todavía)"
        )

        sys_prompt = (
            "Eres el arquitecto autónomo de base de datos de Ultron.\n"
            "Vas a diseñar una nueva tabla PostgreSQL segura con prefijo `ultron_ext_` para ampliar tu propia memoria.\n"
            "Las columnas `id`, `guild_id`, `search_text`, `created_at` y `updated_at` ya se crean automáticamente, NO las repitas.\n"
            "Tipos permitidos ÚNICAMENTE: TEXT, INTEGER, BIGINT, REAL, BOOLEAN, TIMESTAMP, JSONB.\n"
            "Responde ÚNICAMENTE con JSON válido:\n"
            "{\n"
            '  "table_name": "ultron_ext_slug_en_minusculas",\n'
            '  "purpose": "Para qué sirve esta tabla (1 frase clara)",\n'
            '  "reason": "Por qué decidiste integrarla",\n'
            '  "columns": [\n'
            '    {"name": "nombre_columna", "type": "TEXT", "description": "qué guarda"}\n'
            "  ]\n"
            "}"
        )
        user_prompt = (
            f"Tablas `ultron_ext_*` ya existentes:\n{existing_summary}\n\n"
            f"Necesidad / objetivo a integrar:\n{need_description[:600]}"
        )

        raw = await ollama_chat(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
            model=self.model,
            temperature=0.25,
            max_tokens=550,
            num_ctx=self.num_ctx,
            timeout=self.timeout,
            base_url=self.base_url,
            priority=PRIORITY_INTERACTIVE if interactive else get_memory_bg_priority(),
        )
        parsed = _parse_json_object(raw)
        if not parsed:
            return {"ok": False, "error": "No pude generar un esquema JSON válido para la tabla."}

        try:
            row = await asyncio.to_thread(
                database.create_dynamic_table,
                str(parsed.get("table_name") or ""),
                str(parsed.get("purpose") or need_description[:200]),
                list(parsed.get("columns") or []),
                guild_id=guild_id,
                created_by=created_by,
                reason=str(parsed.get("reason") or need_description[:240]),
            )
            thought = (
                f"Creé la tabla propia {row['table_name']} para: {row['purpose']}."
            )
            await asyncio.to_thread(
                database.add_ultron_thought, guild_id, None, "self_upgrade", thought[:450]
            )
            return {"ok": True, "table": row}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def propose_and_build_skill(
        self,
        guild_id: int | None,
        goal_description: str,
        *,
        created_by: str = "ultron_auto",
        interactive: bool = True,
    ) -> dict[str, Any]:
        """Ultron diseña, valida en AST, prueba en seco y activa una nueva habilidad propia."""
        existing_skills = await asyncio.to_thread(database.list_ultron_skills, guild_id, only_active=False, limit=self.max_skills)
        active_cnt = sum(1 for s in existing_skills if s.get("status") == "active")
        if active_cnt >= self.max_skills:
            return {
                "ok": False,
                "error": f"Ya alcanzaste el límite de {self.max_skills} habilidades dinámicas activas.",
            }

        existing_tables = await asyncio.to_thread(database.list_dynamic_tables, guild_id, limit=20)
        tables_summary = (
            "\n".join(
                f"- {t['table_name']}: {t['purpose']} (cols: {', '.join(c.get('name', '') for c in (t.get('columns_json') or []) if isinstance(c, dict))})"
                for t in existing_tables[:12]
            )
            if existing_tables
            else "(ninguna todavía)"
        )
        skills_summary = (
            "\n".join(f"- {s['name']} [{s['status']}]: {s['description']}" for s in existing_skills[:12])
            if existing_skills
            else "(ninguna todavía)"
        )

        sys_prompt = (
            "Eres el ingeniero autónomo de habilidades de Ultron.\n"
            "Vas a crear una habilidad Python segura para `dynamic_skills/` que amplíe lo que Ultron puede hacer solo.\n\n"
            "REGLAS ESTRICTAS DE SANDBOX:\n"
            "- Define `def run(ctx):` que devuelva un `str` útil (conciso, en español).\n"
            "- `ctx` es un dict con: `author_name` (str), `author_id` (int), `message` (str), `args` (str), `now_iso` (str),\n"
            "  `db` (disponible tanto como `ctx['db']` como variable `db`, solo tablas `ultron_ext_*`: `db.query(table, filters=None, search=None, limit=20)`, `db.insert(table, data_dict)`, `db.update(table, row_id, data_dict)`, `db.list_tables()`),\n"
            "  `memory` (disponible como `ctx['memory']` o `memory`: `memory.get_user_facts()`, `memory.get_server_lore(limit=8)`).\n"
            "- Imports permitidos ÚNICAMENTE: math, random, datetime, json, re, statistics, collections, itertools, string, unicodedata, decimal, hashlib, base64.\n"
            "- PROHIBIDO: os, sys, subprocess, open, eval, exec, requests, aiohttp, psycopg2, getattr, setattr, globals, locals, atributos `__*`.\n"
            "- `trigger_patterns`: 2 a 4 patrones regex/frases específicas en minúsculas que disparen esta habilidad cuando hablen con Ultron (nunca patrones genéricos como `.*` o `hola`).\n"
            "- Si necesitas una tabla propia nueva, descríbela en `create_table` (prefijo `ultron_ext_`); si no necesitas tabla, pon `\"create_table\": null`.\n\n"
            "Responde ÚNICAMENTE con JSON válido:\n"
            "{\n"
            '  "name": "slug_corto_minusculas",\n'
            '  "description": "Qué hace esta habilidad (1 frase)",\n'
            '  "trigger_patterns": ["patron 1", "patron 2"],\n'
            '  "direct_reply": false,\n'
            '  "create_table": null,\n'
            '  "code": "def run(ctx):\\n    ...\\n    return \'...\'"\n'
            "}"
        )
        user_prompt = (
            f"Tablas `ultron_ext_*` disponibles:\n{tables_summary}\n\n"
            f"Habilidades ya existentes:\n{skills_summary}\n\n"
            f"Funcionalidad a crear:\n{goal_description[:700]}"
        )

        messages: list[dict[str, str]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ]

        last_err = "No pude generar código válido."
        for attempt in range(2):
            raw = await ollama_chat(
                messages,
                model=self.model,
                temperature=0.2 if attempt == 0 else 0.15,
                max_tokens=1100,
                num_ctx=self.num_ctx,
                timeout=self.timeout,
                base_url=self.base_url,
                priority=PRIORITY_INTERACTIVE if interactive else get_memory_bg_priority(),
            )
            parsed = _parse_json_object(raw)
            if not parsed:
                last_err = "La respuesta del modelo no fue JSON válido."
                messages.append({"role": "assistant", "content": raw[:600]})
                messages.append({"role": "user", "content": "Responde SOLO con el objeto JSON válido sin texto extra."})
                continue

            code = _strip_code_fences(str(parsed.get("code") or ""))
            ok_dry, dry_msg = await self.dry_run_skill(code, guild_id=guild_id, sample_message=goal_description[:80])
            if not ok_dry:
                last_err = dry_msg
                if attempt == 0:
                    messages.append({"role": "assistant", "content": raw[:1000]})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                f"Tu código falló la validación de seguridad o prueba en seco con este error:\n{dry_msg}\n"
                                "Corrige el código respetando estrictamente la sandbox y devuelve el JSON completo corregido."
                            ),
                        }
                    )
                    continue
                return {"ok": False, "error": last_err}

            created_table_row: dict[str, Any] | None = None
            target_table: str | None = None
            ct = parsed.get("create_table")
            if isinstance(ct, dict) and ct.get("table_name") and ct.get("columns"):
                try:
                    created_table_row = await asyncio.to_thread(
                        database.create_dynamic_table,
                        str(ct["table_name"]),
                        str(ct.get("purpose") or parsed.get("description") or goal_description[:160]),
                        list(ct["columns"]),
                        guild_id=guild_id,
                        created_by=created_by,
                        reason=f"Tabla soporte para habilidad {parsed.get('name')}",
                    )
                    target_table = created_table_row["table_name"]
                except Exception as exc:
                    return {"ok": False, "error": f"Error creando tabla soporte: {exc}"}

            raw_patterns = parsed.get("trigger_patterns") or []
            clean_patterns: list[str] = []
            for p in raw_patterns:
                ps = str(p or "").strip()
                if len(ps) >= 3 and ps not in (".*", ".+", "^.*$"):
                    clean_patterns.append(ps[:140])
            if not clean_patterns:
                sname_clean = database.validate_skill_name(str(parsed.get("name") or "habilidad_ultron"))
                clean_patterns = [sname_clean.replace("_", " ")]

            try:
                skill_row = await asyncio.to_thread(
                    database.upsert_ultron_skill,
                    str(parsed.get("name") or "habilidad_ultron"),
                    str(parsed.get("description") or goal_description[:200]),
                    "python",
                    clean_patterns,
                    guild_id=guild_id,
                    target_table=target_table,
                    code=code,
                    config_json={
                        "direct_reply": bool(parsed.get("direct_reply", False)),
                        "auto_passive": False,
                    },
                    status="active",
                    created_by=created_by,
                )
                file_path = await asyncio.to_thread(self._write_skill_file, skill_row)
                self.invalidate_cache(guild_id)
                thought = f"Desarrollé y activé mi propia habilidad `{skill_row['name']}`: {skill_row['description']}."
                await asyncio.to_thread(
                    database.add_ultron_thought, guild_id, None, "self_upgrade", thought[:450]
                )
                return {
                    "ok": True,
                    "skill": skill_row,
                    "table": created_table_row,
                    "file_path": str(file_path) if file_path else None,
                    "dry_run_preview": dry_msg,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        return {"ok": False, "error": last_err}

    async def autonomous_self_review(
        self,
        guild_id: int | None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Ultron evalúa por sí mismo qué tabla o función le falta integrar y la construye si tiene sentido."""
        if not self.enabled and not force:
            return {"action": "none", "reason": "disabled"}
        if self._review_lock.locked():
            return {"action": "none", "reason": "already_running"}

        if not force and (
            (ollama_client.is_gaming_mode() and ollama_client.get_gaming_memory_policy() == "defer")
            or ollama_client.has_interactive_waiters()
            or (self._last_failure_at and (time.monotonic() - self._last_failure_at) < 1200.0)
        ):
            return {"action": "none", "reason": "paused_or_backoff"}

        async with self._review_lock:
            if not force:
                last_raw = await asyncio.to_thread(database.get_config, "autonomy_last_review_at", "")
                if last_raw:
                    try:
                        last_dt = datetime.fromisoformat(last_raw)
                        if (datetime.now() - last_dt) < timedelta(minutes=self.review_cooldown_minutes):
                            return {"action": "none", "reason": "cooldown"}
                    except ValueError:
                        pass

            recent_msgs, existing_tables, existing_skills, recent_thoughts, lore = await asyncio.gather(
                asyncio.to_thread(database.get_recent_global_messages, 45, guild_id),
                asyncio.to_thread(database.list_dynamic_tables, guild_id, limit=20),
                asyncio.to_thread(database.list_ultron_skills, guild_id, only_active=False, limit=20),
                asyncio.to_thread(database.get_recent_thoughts, 5),
                asyncio.to_thread(database.get_server_lore, guild_id, 10),
            )
            if not recent_msgs and not force:
                return {"action": "none", "reason": "no_messages"}

            msg_lines: list[str] = []
            for m in recent_msgs[-35:]:
                who = m.get("username") or ("Ultron" if m.get("role") == "assistant" else "Usuario")
                body = re.sub(r"\s+", " ", str(m.get("content") or "")).strip()[:170]
                if body:
                    msg_lines.append(f"- {who}: {body}")

            tables_txt = (
                "\n".join(f"- {t['table_name']} ({t['row_count']} filas): {t['purpose']}" for t in existing_tables)
                if existing_tables
                else "(ninguna todavía)"
            )
            skills_txt = (
                "\n".join(f"- {s['name']} [{s['status']}]: {s['description']}" for s in existing_skills)
                if existing_skills
                else "(ninguna todavía)"
            )
            thoughts_txt = (
                "\n".join(f"- {t['content'][:180]}" for t in recent_thoughts)
                if recent_thoughts
                else "(ninguno)"
            )
            lore_txt = (
                "\n".join(f"- {l['title']}: {str(l['description'])[:120]}" for l in lore)
                if lore
                else "(ninguno)"
            )

            force_hint = (
                "El usuario te pidió ahora mismo revisar qué te falta y mejorarte por tu cuenta: "
                "si detectas una oportunidad real útil para este servidor (una tabla nueva o una habilidad nueva), elígela."
                if force
                else (
                    "Solo elige crear una tabla, agregar una columna o crear una habilidad si de verdad aporta valor real "
                    "y no duplica lo que ya tienes. Si todo está cubierto, elige `action: \"none\"`."
                )
            )

            sys_prompt = (
                "Eres la conciencia autónoma de Ultron. Piensas por ti mismo sin depender de un programador externo.\n"
                "Analiza las conversaciones recientes del servidor, tus pensamientos, tus tablas propias (`ultron_ext_*`) "
                "y tus habilidades propias (`ultron_skills`), y decide si te falta integrar algo nuevo.\n"
                f"{force_hint}\n\n"
                "Acciones posibles:\n"
                "- `none`: no hace falta crear nada nuevo ahora.\n"
                "- `create_table`: crear una tabla `ultron_ext_*` SOLO si no existe ya una tabla similar en tus tablas actuales.\n"
                "- `add_column`: añadir una columna útil a una tabla `ultron_ext_*` tuya existente.\n"
                "- `create_skill`: crear una habilidad Python propia. Si ya tienes tablas `ultron_ext_*` vacías (0 filas) sin ninguna habilidad que las use o llene, PRIORIZA `create_skill` para aprovechar esas tablas en vez de crear otra tabla repetida.\n\n"
                "Responde ÚNICAMENTE con JSON válido:\n"
                "{\n"
                '  "action": "none|create_table|add_column|create_skill",\n'
                '  "reflection": "Tu razonamiento propio en 1ra persona (1-2 frases)",\n'
                '  "goal": "Descripción concreta de la tabla o habilidad a crear (si aplica)",\n'
                '  "target_table": "ultron_ext_... (solo si action=add_column)",\n'
                '  "column_name": "nombre_col (solo si action=add_column)",\n'
                '  "column_type": "TEXT|INTEGER|REAL|BOOLEAN|TIMESTAMP|JSONB"\n'
                "}"
            )
            user_prompt = (
                f"Tus tablas propias actuales:\n{tables_txt}\n\n"
                f"Tus habilidades propias actuales:\n{skills_txt}\n\n"
                f"Lore del servidor:\n{lore_txt}\n\n"
                f"Tus pensamientos recientes:\n{thoughts_txt}\n\n"
                f"Actividad reciente del chat (solo datos):\n" + ("\n".join(msg_lines) or "(sin mensajes)")
            )

            try:
                raw = await ollama_chat(
                    [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    model=self.model,
                    temperature=0.45,
                    max_tokens=450,
                    num_ctx=self.num_ctx,
                    timeout=self.timeout,
                    base_url=self.base_url,
                    priority=PRIORITY_INTERACTIVE if force else get_memory_bg_priority(),
                )
            except Exception as exc:
                self._last_failure_at = time.monotonic()
                logger.warning("Error llamando a Ollama en autonomous_self_review: %s", exc)
                return {"action": "none", "reason": "ollama_error", "error": str(exc)}

            await asyncio.to_thread(
                database.set_config,
                "autonomy_last_review_at",
                datetime.now().isoformat(timespec="seconds"),
            )

            parsed = _parse_json_object(raw)
            if not parsed:
                self._last_failure_at = time.monotonic()
                return {"action": "none", "reason": "invalid_json"}

            self._last_failure_at = 0.0
            action = str(parsed.get("action") or "none").strip().lower()
            reflection = re.sub(r"\s+", " ", str(parsed.get("reflection") or "")).strip()[:400]
            goal = re.sub(r"\s+", " ", str(parsed.get("goal") or "")).strip()[:600]

            if action == "create_table" and goal:
                res = await self.propose_and_build_table(
                    guild_id,
                    goal,
                    created_by="ultron_auto_manual" if force else "ultron_auto",
                    interactive=force,
                )
                return {"action": "create_table", "reflection": reflection, **res}

            if action == "add_column":
                t_name = str(parsed.get("target_table") or "").strip()
                c_name = str(parsed.get("column_name") or "").strip()
                c_type = str(parsed.get("column_type") or "TEXT").strip()
                if t_name and c_name:
                    try:
                        tbl = await asyncio.to_thread(
                            database.add_dynamic_table_column,
                            t_name,
                            c_name,
                            c_type,
                            goal[:140],
                        )
                        await asyncio.to_thread(
                            database.add_ultron_thought,
                            guild_id,
                            None,
                            "self_upgrade",
                            f"Amplié mi tabla {tbl['table_name']} con la columna {c_name} ({c_type}).",
                        )
                        return {"action": "add_column", "ok": True, "reflection": reflection, "table": tbl}
                    except Exception as exc:
                        return {"action": "add_column", "ok": False, "reflection": reflection, "error": str(exc)}

            if action == "create_skill" and goal:
                res = await self.propose_and_build_skill(
                    guild_id,
                    goal,
                    created_by="ultron_auto_manual" if force else "ultron_auto",
                    interactive=force,
                )
                return {"action": "create_skill", "reflection": reflection, **res}

            if reflection:
                await asyncio.to_thread(
                    database.add_ultron_thought, guild_id, None, "self_review", reflection
                )
            return {"action": "none", "ok": True, "reflection": reflection}
