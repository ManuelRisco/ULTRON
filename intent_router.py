import re
import unicodedata
from typing import Any

_LEADING_VOCATIVE_RE = re.compile(
    r"^\s*(?:(?:oye|ey|hey|hola|oe|che|weon|wn|wena|bro|mano|causa)\s+)?"
    r"(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)\b[\s,:;!\-]*",
    re.IGNORECASE,
)
_LEADING_POLITE_RE = re.compile(
    r"^(?:(?:por\s+favor|porfa|pls|plis)\s+)?(?:me\s+puedes\s+|puedes\s+|podr[ií]as\s+|quiero\s+que\s+)?",
    re.IGNORECASE,
)
_TRAILING_VOCATIVE_RE = re.compile(
    r"[\s,!.]*(?:\b(?:por\s+favor|porfa|pls|plis|ahora|porfis)\b[\s,!.]*)?"
    r"(?:\b(?:[uú]+l+t+r+[oó]+n+(?:cito|sito|azo|[ií]n|zote)?|ultro)\b[\s,!.]*)?"
    r"(?:\b(?:por\s+favor|porfa|pls|plis|ahora|porfis)\b[\s,!.]*)?$",
    re.IGNORECASE,
)

_YES_CONFIRM_RE = re.compile(
    r"^(?:si+|sip|sep|claro|dale|va|acepto|confirmo|si\s+confirmo|de\s+una|"
    r"ok(?:ay)?|simon|listo|empieza|comienza|esta\s+bien|dale\s+no\s*mas|por\s+supuesto)[!.\s]*$"
)
_NO_CANCEL_RE = re.compile(
    r"^(?:no+|nop|nel|cancela(?:r)?|cancelo|no\s+quiero|olvidalo|dejalo|mejor\s+no)[!.\s]*$"
)

_VOICE_CANCEL_RE = re.compile(
    r"(?:cancela(?:r)?|deten|para|deja)\s+(?:de\s+)?(?:el\s+)?(?:entrenamiento|clonacion|grabar)\s+(?:de\s+|la\s+|mi\s+)?voz"
)
_VOICE_DELETE_SELF_RE = re.compile(
    r"\b(?:borra|elimina|olvida|quita)\s+mi\s+voz\b"
)
_VOICE_USE_DEFAULT_RE = re.compile(
    r"\b(?:usa|vuelve\s+a|regresa\s+a|ponte)\s+tu\s+voz(?:\s+(?:normal|original|real|propia|por\s+defecto))?\b"
    r"|\b(?:voz\s+(?:normal|original|por\s+defecto))\b"
    r"|\b(?:deja\s+de\s+(?:imitar|usar\s+la\s+voz))\b"
)
_VOICE_LIST_RE = re.compile(
    r"\b(?:que\s+voces\s+(?:tienes|hay|sabes|aprendiste)|lista\s+de\s+voces|voces\s+(?:guardadas|aprendidas|clonadas)|cuales\s+voces)\b"
)
_VOICE_MODE_LISTEN_RE = re.compile(
    r"\b(?:en\s+(?:el\s+canal\s+de\s+)?voz|en\s+llamada)\s+(?:solo\s+escucha|no\s+hables|callate)\b"
)
_VOICE_MODE_ALWAYS_RE = re.compile(
    r"\b(?:en\s+(?:el\s+canal\s+de\s+)?voz|en\s+llamada)\s+(?:responde\s+a\s+todo|responde\s+siempre|habla\s+siempre)\b"
)
_VOICE_MODE_WAKE_RE = re.compile(
    r"\b(?:en\s+(?:el\s+canal\s+de\s+)?voz|en\s+llamada)\s+(?:responde\s+cuando\s+te\s+llamen|modo\s+normal)\b"
)

_VOICE_TRAIN_SELF_RE = re.compile(
    r"\b(?:entrena(?:r|s)?|entrenes|clona(?:r|s)?|clones|aprende(?:r|s)?|aprendas|"
    r"replica(?:r|s)?|repliques|estudia(?:r|s)?|estudies|graba(?:r|s)?|grabes)\s+"
    r"(?:mi\s+voz|una\s+voz\s+(?:mia|para\s+mi))\b"
)
_VOICE_TRAIN_TARGET_RE = re.compile(
    r"\b(?:entrena(?:r|s)?|entrenes|clona(?:r|s)?|clones|replica(?:r|s)?|repliques|"
    r"aprende(?:r|s)?|aprendas|estudia(?:r|s)?|estudies)\s+"
    r"(?:(?:una\s+)?nueva\s+voz\s+(?:de\s+|para\s+)?|(?:la\s+)?voz\s+de\s+|la\s+voz\s+a\s+)(.+)$",
    re.IGNORECASE,
)
_VOICE_TRAIN_GENERIC_RE = re.compile(
    r"\b(?:entrena(?:r|s)?\s+(?:una\s+)?nueva\s+voz|quiero\s+entrenar\s+(?:una\s+)?voz|modo\s+(?:de\s+)?(?:usar|entrenar)\s+(?:la\s+)?voz)\b"
)

_VOICE_USE_SELF_RE = re.compile(
    r"\b(?:usa(?:r|s)?|uses|utiliza(?:r|s)?|utilices|habla(?:r|s)?\s+con|hables\s+con|"
    r"imita(?:r|s)?|imites|ponte|pongas|replica(?:r|s)?|repliques)\s+mi\s+voz\b"
)
_VOICE_USE_TARGET_RE = re.compile(
    r"\b(?:usa(?:r|s)?|uses|utiliza(?:r|s)?|utilices|habla(?:r|s)?\s+con|hables\s+con|"
    r"ponte|pongas|cambia(?:r|s)?(?:\s+tu\s+voz)?\s+a|cambies(?:\s+tu\s+voz)?\s+a|"
    r"imita(?:r|s)?|imites|pon(?:gas)?\s+(?:la\s+)?)\s*(?:la\s+)?voz\s+(?:de\s+|del\s+)(.+)$",
    re.IGNORECASE,
)

_VOICE_LEAVE_RE = re.compile(
    r"^(?:sal(?:te|ta)?|desconectate|vete|bajate|cuelga)\b.*\b(?:voz|canal(?:\s+de\s+voz)?|llamada|call|vc)\b"
    r"|^(?:sal(?:te|ta)?|desconectate|cuelga)\s*(?:de\s+(?:aqui|ahi|la\s+llamada|voz))?$"
)
_VOICE_JOIN_RE = re.compile(
    r"^(?:entra(?:r|te)?|metete|mete(?:r|te)?|ven(?:te)?|conectate|unete|sube(?:te)?|pasa(?:te)?)"
    r"(?:\s+(?:conmigo|aqui|aca|ya))?"
    r"(?:\s+(?:al?|en)\s+(?:la\s+)?(?:(?:canal\s+(?:de\s+)?)?voz|llama?da|call|voice|vc))?"
    r"(?:\s+(?:de|a|al|llamado)?\s*(.+))?$"
)

_VOICE_STATUS_RE = re.compile(
    r"\b(?:quien(?:es)?\s+(?:esta|estan|hay)\s+(?:en\s+(?:el\s+)?(?:canal\s+de\s+)?voz|en\s+(?:la\s+)?llamada|en\s+vc|callados?|sin\s+hablar|muteados?|transmitiendo|stremeando|en\s+stream|en\s+directo)"
    r"|(?:quien|alguien)\s+(?:no\s+habla|esta\s+transmitiendo|transmite)\b"
    r"|(?:ve|mira|revisa|checa)\s+(?:las?\s+)?transmisiones?"
    r"|(?:estado|gente|personas)\s+(?:del?\s+)?(?:canal\s+de\s+)?voz)\b"
)

_ACTIVITY_STATUS_RE = re.compile(
    r"\b(?:que\s+(?:esta|estan|anda|andan)\s+jugando"
    r"|quien(?:es)?\s+(?:esta|estan)\s+jugando"
    r"|que\s+juega(?:\s+mas)?\b"
    r"|cada\s+cuanto\s+juega"
    r"|cuantas?\s+horas?\s+(?:juega|jugo)"
    r"|(?:ve|ver|mira|revisa|muestra)\s+(?:los\s+)?estados?(?:\s+de(?:\s+los)?\s+usuarios?)?"
    r"|estados?\s+de\s+(?:los\s+)?usuarios"
    r"|actividad\s+de\s+(?:juegos|usuarios)"
    r"|top\s+(?:de\s+)?juegos"
    r"|juegos?\s+del\s+servidor)\b"
)

_LEARN_CHANNEL_RE = re.compile(
    r"^(?:aprende|estudia|lee|memoriza|analiza)\s+(?:todo\s+)?(?:el\s+historial\s+(?:de\s+)?)?(?:este\s+)?canal\b"
)
_LEARN_SERVER_RE = re.compile(
    r"^(?:aprende|estudia|lee|memoriza|analiza)\s+(?:todo\s+)?(?:el\s+servidor|todos\s+los\s+canales)\b"
)
_STOP_LEARNING_RE = re.compile(
    r"^(?:deten|para|cancela)\s+(?:el\s+)?aprendizaje\b"
)
_LISTEN_SERVER_ON_RE = re.compile(
    r"^(?:activa\s+(?:la\s+)?escucha\s+(?:en\s+)?(?:todo\s+)?el\s+servidor|escucha\s+todo\s+el\s+servidor)\b"
)
_LISTEN_SERVER_OFF_RE = re.compile(
    r"^(?:desactiva|apaga)\s+(?:la\s+)?escucha\s+(?:en\s+)?(?:todo\s+)?el\s+servidor\b"
)
_AUTONOMOUS_ON_RE = re.compile(
    r"^(?:activa\s+(?:el\s+)?modo\s+autonomo|ponte\s+autonomo|modo\s+autonomo)\b"
)
_AUTONOMOUS_OFF_RE = re.compile(
    r"^(?:desactiva\s+(?:el\s+)?modo\s+autonomo|quita\s+(?:el\s+)?modo\s+autonomo|"
    r"sal\s+de(?:l)?\s+modo\s+autonomo|apaga\s+(?:el\s+)?modo\s+autonomo)\b"
)
_GAMING_MODE_OFF_RE = re.compile(
    r"^(?:desactiva|quita|apaga|deshabilita)\s+(?:el\s+)?modo\s+(?:juego|gaming|gamer)\b|"
    r"^sal\s+de(?:l)?\s+modo\s+(?:juego|gaming|gamer)\b|"
    r"^modo\s+(?:juego|gaming|gamer)\s+(?:off|desactivado|apagado)\b|"
    r"^ya\s+deje\s+de\s+jugar\b"
)
_GAMING_MODE_STATUS_RE = re.compile(
    r"^(?:estado\s+(?:del\s+)?modo\s+(?:juego|gaming|gamer)|"
    r"modo\s+(?:juego|gaming|gamer)\s+(?:estado|status)|"
    r"(?:estas|sigues)\s+en\s+modo\s+(?:juego|gaming|gamer)|"
    r"como\s+esta\s+(?:el\s+)?modo\s+(?:juego|gaming|gamer))\b"
)
_GAMING_MODE_ON_RE = re.compile(
    r"^(?:activa|enciende|habilita|pon)\s+(?:el\s+)?modo\s+(?:juego|gaming|gamer)\b|"
    r"^(?:entra|ponte)\s+(?:en|al)\s+modo\s+(?:juego|gaming|gamer)\b|"
    r"^modo\s+(?:juego|gaming|gamer)\s*(?:on|activado|activar|encendido)?$|"
    r"^voy\s+a\s+jugar\b"
)
_REMEMBER_FACT_RE = re.compile(
    r"^(?:recuerda|acuerdate|anota|guarda|grabate|aprende|no\s+(?:te\s+)?olvides)\s+"
    r"(?:bien\s+)?(?:de\s+)?(?:que\s+)?"
    r"(?!cuando\b|aquella\s+vez\b|esa\s+vez\b|lo\s+que\b|como\s+cuando\b)(.+)$"
)
_REMEMBER_TRAILING_RE = re.compile(
    r"^(?:(?:esc[uú]chame|mira|oye|acu[eé]rdate|gr[aá]bate|an[oó]tate)\s+)?(.+?)"
    r"[,.\s]+(?:no\s+(?:te\s+)?lo\s+olvides|no\s+olvides\s+(?:eso|esto)|acu[eé]rdate\s+(?:de\s+eso|bien)|recu[eé]rdalo|gr[aá]balo|an[oó]talo)[!.\s]*$",
    re.IGNORECASE,
)
_LINK_ALIAS_NICK_RE = re.compile(
    r"^(?:(?:apunta|anota|recuerda|sabe)\s+que\s+)?(?:a\s+)?(.+?)\s+le\s+(?:dicen|llaman)\s+[\"']?(.+?)[\"']?[!.\s]*$",
    re.IGNORECASE,
)
_LINK_ALIAS_ROLE_RE = re.compile(
    r"^(?:el\s+(?:apodo|alias|nombre(?:\s+real)?)\s+de\s+)(.+?)\s+es\s+[\"']?(.+?)[\"']?[!.\s]*$",
    re.IGNORECASE,
)
_LINK_SELF_ALIAS_RE = re.compile(
    r"^(?:mi\s+nombre\s+(?:real\s+)?es|ll[aá]mame|puedes\s+llamarme)\s+[\"']?([a-zA-Z0-9áéíóúÁÉÍÓÚñÑ_-]{2,28})[\"']?[!.\s]*$",
    re.IGNORECASE,
)
_LINK_MENTION_IS_RE = re.compile(
    r"^(?:(?:apunta|anota|recuerda|sabe)\s+que\s+)?([a-zA-Z0-9áéíóúÁÉÍÓÚñÑ_-]{2,28})\s+es\s+(<@!?\d+>|@[^\s,!?]+)[!.\s]*$",
    re.IGNORECASE,
)
_LINK_SAME_PERSON_RE = re.compile(
    r"^(?:(?:esc[uú]chame|mira|oye|apunta|anota|recuerda|guarda|sabe)\s+(?:que\s+)?)?"
    r"([a-zA-Z0-9áéíóúÁÉÍÓÚñÑ_.-]{2,28})\s+y\s+([a-zA-Z0-9áéíóúÁÉÍÓÚñÑ_.-]{2,28})\s+"
    r"son\s+(?:la\s+misma\s+persona|el\s+mismo|lo\s+mismo)\b",
    re.IGNORECASE,
)
_WHO_IS_RE = re.compile(
    r"^(?:(?:dime|di)\s+(?:(?:con\s+[a-z]{4,14}|exactamente|bien|claro)\s+)?)?"
    r"(?:quien\s+(?:es|era|vendria\s+siendo)|que\s+sabes\s+(?:de|sobre))\s+(.+?)"
    r"(?:\s+(?:en\s+(?:el\s+|este\s+)?(?:server|servidor|discord|grupo)|aqui|aca))?[?.\s]*$"
)
_KG_OVERVIEW_RE = re.compile(
    r"\b(?:red\s+de\s+conocimientos|tu\s+red\s+de\s+conocimientos|quien\s+es\s+quien(?:\s+en\s+(?:el\s+)?(?:server|servidor))?|lista\s+de\s+(?:apodos|alias|identidades))\b"
)
_TEACH_EXAMPLE_RE = re.compile(
    r"^(?:cuando|si)\s+(?:alguien\s+)?(?:te\s+)?(?:digan?|escriban?)\s+[\"']?(.+?)[\"']?\s+"
    r"(?:responde|di|contesta)(?:le|les)?\s+[\"']?(.+?)[\"']?$",
    re.IGNORECASE,
)
_CHANNEL_SUMMARY_RE = re.compile(
    r"^(?:resumen\s+(?:del\s+|de\s+este\s+)?canal|resume(?:me)?\s+este\s+canal|que\s+sabes\s+de\s+este\s+canal)\b"
)
_BOT_THOUGHTS_RE = re.compile(
    r"^(?:que\s+has\s+pensado|tus\s+pensamientos|cual\s+es\s+tu\s+personalidad|como\s+has\s+evolucionado)\b"
)
_BOT_STATUS_RE = re.compile(
    r"^(?:tu\s+estado|estado\s+del\s+bot|cuantos\s+mensajes\s+tienes|estadisticas\s+de\s+memoria)\b"
)
_WEB_KNOWLEDGE_LIST_RE = re.compile(
    r"\b(?:que\s+(?:sabes|aprendiste|has\s+aprendido)\s+(?:de\s+|en\s+)?(?:la\s+)?(?:internet|web)"
    r"|que\s+(?:investigaste|buscaste)"
    r"|conocimiento\s+(?:de\s+la\s+|en\s+la\s+)?web"
    r"|tus\s+fuentes\s+de\s+internet)\b"
)
_SELF_CREATE_TABLE_RE = re.compile(
    r"^(?:crea(?:te)?|haz(?:te)?|arma(?:te)?|integra(?:te)?|agrega(?:te)?|dise[nñ]a(?:te)?)\s+"
    r"(?:una\s+)?(?:nueva\s+)?tabla(?:\s+(?:propia|nueva|dinamica|en\s+(?:tu\s+)?(?:bd|base\s+de\s+datos)))?\s+"
    r"(?:para|de|sobre|que\s+guarde)\s+(.+)$",
    re.IGNORECASE,
)
_SELF_CREATE_SKILL_RE = re.compile(
    r"^(?:crea(?:te)?|haz(?:te)?|arma(?:te)?|programa(?:te)?|agrega(?:te)?|aumenta(?:te)?|desarrolla(?:te)?)\s+"
    r"(?:una\s+)?(?:nueva\s+)?(?:funcion|habilidad|funcionalidad|skill|modulo|herramienta)(?:\s+(?:propia|nueva|dinamica))?\s+"
    r"(?:para|que|de)\s+(.+)$",
    re.IGNORECASE,
)
_SELF_AUTO_UPGRADE_RE = re.compile(
    r"\b(?:piensa\s+que\s+te\s+falta|revisa\s+que\s+te\s+falta|mejorate\s+solo|"
    r"automejora(?:te)?|evoluciona\s+tus\s+(?:funciones|tablas|habilidades)|"
    r"aumenta(?:te)?\s+(?:tus\s+)?funciones(?:\s+por\s+tu\s+cuenta)?|"
    r"crea\s+algo\s+nuevo\s+por\s+tu\s+cuenta|revisa\s+tu\s+base\s+de\s+datos\s+y\s+mejora)\b"
)
_SELF_LIST_EXT_RE = re.compile(
    r"\b(?:que\s+(?:tablas|funciones|habilidades|skills|modulos)\s+(?:te\s+has\s+creado|creaste|tienes\s+propi[ao]s|has\s+creado)"
    r"|lista\s+(?:de\s+)?tus\s+(?:tablas|funciones|habilidades|skills)"
    r"|tus\s+(?:tablas|funciones|habilidades|skills)\s+(?:propi[ao]s|cread[ao]s|dinamic[ao]s))\b"
)
_SELF_TOGGLE_SKILL_RE = re.compile(
    r"^(?:(desactiva|apaga|deshabilita)|(activa|enciende|habilita))\s+"
    r"(?:la\s+)?(?:funcion|habilidad|skill|modulo)\s+([a-z0-9_ -]{2,48})[!.\s]*$",
    re.IGNORECASE,
)
_REACTIONS_TOGGLE_RE = re.compile(
    r"^(?:(desactiva|apaga|deshabilita|deja\s+de\s+poner|no\s+pongas|quita)|(activa|enciende|habilita|pon))\s+"
    r"(?:las?\s+|tus?\s+)?reacciones?(?:\s+(?:automaticas?|contextuales?|con\s+emojis?))?[!.\s]*$"
    r"|^(no\s+reacciones(?:\s+a\s+mensajes)?)[!.\s]*$",
    re.IGNORECASE,
)
_IMAGE_GEN_TOGGLE_RE = re.compile(
    r"^(?:(desactiva|apaga|deshabilita)|(activa|enciende|habilita))\s+"
    r"(?:las?\s+)?(?:generacion\s+de\s+imagenes?|imagenes?)[!.\s]*$",
    re.IGNORECASE,
)


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", (text or "").lower())
    without_accents = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", without_accents).strip()


def _strip_vocatives(text: str) -> str:
    cleaned = (text or "").strip()
    cleaned = _LEADING_VOCATIVE_RE.sub("", cleaned, count=1).strip()
    cleaned = _LEADING_POLITE_RE.sub("", cleaned, count=1).strip()
    cleaned = _TRAILING_VOCATIVE_RE.sub("", cleaned).strip()
    return cleaned


def _clean_target_name(raw: str) -> str | None:
    txt = re.sub(r"[?.!,]+$", "", (raw or "").strip())
    txt = re.sub(
        r"\s+(?:para\s+(?:que\s+)?(?:puedas\s+)?hablar|cuando\s+hables|por\s+favor|porfa|ahora|ya|en\s+voz|por\s+voz)$",
        "",
        txt,
        flags=re.IGNORECASE,
    ).strip()
    if not txt:
        return None
    norm = normalize_text(txt)
    if norm in ("alguien", "una persona", "un amigo", "cualquiera", "otro"):
        return None
    return txt


def detect_natural_intent(
    cleaned_content: str,
    *,
    pending_voice_training_for_speaker: bool = False,
) -> dict[str, Any] | None:
    """Detecta intenciones en lenguaje natural (sin `!`) para voz, clonación, juegos y admin."""
    raw_stripped = (cleaned_content or "").strip()
    if not raw_stripped:
        return None

    norm_full = normalize_text(raw_stripped)

    if pending_voice_training_for_speaker:
        if _YES_CONFIRM_RE.match(norm_full):
            return {"intent": "voice_train_confirm"}
        if _NO_CANCEL_RE.match(norm_full):
            return {"intent": "voice_train_cancel"}

    cmd_raw = _strip_vocatives(raw_stripped)
    cmd_norm = normalize_text(cmd_raw)
    if not cmd_norm:
        return None

    if _VOICE_CANCEL_RE.search(cmd_norm):
        return {"intent": "voice_train_cancel"}

    if _VOICE_DELETE_SELF_RE.search(cmd_norm):
        return {"intent": "voice_delete_self"}

    if _VOICE_USE_DEFAULT_RE.search(cmd_norm):
        return {"intent": "voice_use_default"}

    if _VOICE_LIST_RE.search(cmd_norm):
        return {"intent": "voice_list"}

    if _VOICE_MODE_LISTEN_RE.search(cmd_norm):
        return {"intent": "voice_mode", "mode": "listen"}
    if _VOICE_MODE_ALWAYS_RE.search(cmd_norm):
        return {"intent": "voice_mode", "mode": "always"}
    if _VOICE_MODE_WAKE_RE.search(cmd_norm):
        return {"intent": "voice_mode", "mode": "wake"}

    if _VOICE_TRAIN_SELF_RE.search(cmd_norm):
        return {"intent": "voice_train_start", "target_self": True, "target_query": None}

    m_train_target = _VOICE_TRAIN_TARGET_RE.search(cmd_raw)
    if m_train_target:
        target_q = _clean_target_name(m_train_target.group(1))
        return {
            "intent": "voice_train_start",
            "target_self": False,
            "target_query": target_q,
        }

    if _VOICE_TRAIN_GENERIC_RE.search(cmd_norm):
        return {"intent": "voice_train_start", "target_self": False, "target_query": None}

    if _VOICE_USE_SELF_RE.search(cmd_norm):
        return {"intent": "voice_use_profile", "target_self": True, "target_query": None}

    m_use_target = _VOICE_USE_TARGET_RE.search(cmd_raw)
    if m_use_target:
        target_q = _clean_target_name(m_use_target.group(1))
        return {
            "intent": "voice_use_profile",
            "target_self": False,
            "target_query": target_q,
        }

    if _VOICE_LEAVE_RE.search(cmd_norm):
        return {"intent": "voice_leave"}

    if _VOICE_STATUS_RE.search(cmd_norm):
        return {"intent": "voice_status"}

    m_join = _VOICE_JOIN_RE.search(cmd_norm)
    if m_join:
        has_voice_kw = bool(
            re.search(r"\b(?:voz|canal|llama?da|call|voice|vc)\b", cmd_norm)
        )
        if has_voice_kw:
            raw_chan = (m_join.group(1) or "").strip(" ?.!,")
            if raw_chan in ("conmigo", "aqui", "aca", "ahora", "ya", "porfa", "por favor"):
                raw_chan = ""
            return {"intent": "voice_join", "channel_query": raw_chan or None}

    if _ACTIVITY_STATUS_RE.search(cmd_norm):
        target_q = None
        m_who = re.search(
            r"(?:que\s+(?:juega|esta\s+jugando)|cada\s+cuanto\s+juega|horas?\s+juega|estado\s+de)\s+([a-z0-9_@.\s-]{2,32})$",
            cmd_norm,
        )
        if m_who:
            cand = _clean_target_name(m_who.group(1))
            if cand and cand not in ("los usuarios", "usuarios", "la gente", "todos", "el server", "servidor"):
                target_q = cand
        return {"intent": "activity_status", "target_query": target_q}

    if _STOP_LEARNING_RE.search(cmd_norm):
        return {"intent": "stop_learning"}
    if _LEARN_CHANNEL_RE.search(cmd_norm):
        return {"intent": "learn_channel"}
    if _LEARN_SERVER_RE.search(cmd_norm):
        return {"intent": "learn_server"}
    if _LISTEN_SERVER_ON_RE.search(cmd_norm):
        return {"intent": "listen_server_on"}
    if _LISTEN_SERVER_OFF_RE.search(cmd_norm):
        return {"intent": "listen_server_off"}
    if _GAMING_MODE_OFF_RE.search(cmd_norm):
        return {"intent": "gaming_mode_off"}
    if _GAMING_MODE_STATUS_RE.search(cmd_norm):
        return {"intent": "gaming_mode_status"}
    if _GAMING_MODE_ON_RE.search(cmd_norm):
        return {"intent": "gaming_mode_on"}
    if _AUTONOMOUS_OFF_RE.search(cmd_norm):
        return {"intent": "autonomous_off"}
    if _AUTONOMOUS_ON_RE.search(cmd_norm):
        return {"intent": "autonomous_on"}

    m_react_tog = _REACTIONS_TOGGLE_RE.match(cmd_norm)
    if m_react_tog:
        enable_flag = bool(m_react_tog.group(2))
        return {"intent": "toggle_reactions", "enable": enable_flag}

    m_img_tog = _IMAGE_GEN_TOGGLE_RE.match(cmd_norm)
    if m_img_tog:
        enable_flag = bool(m_img_tog.group(2))
        return {"intent": "toggle_image_gen", "enable": enable_flag}

    m_toggle_sk = _SELF_TOGGLE_SKILL_RE.match(cmd_norm)
    if m_toggle_sk:
        enable_flag = bool(m_toggle_sk.group(2))
        sk_name = m_toggle_sk.group(3).strip(" .")
        if len(sk_name) >= 2:
            return {"intent": "self_toggle_skill", "skill_name": sk_name, "enable": enable_flag}

    m_mk_table = _SELF_CREATE_TABLE_RE.match(cmd_norm)
    if m_mk_table:
        m_mk_raw = _SELF_CREATE_TABLE_RE.match(cmd_raw)
        need = (m_mk_raw.group(1) if m_mk_raw else m_mk_table.group(1)).strip(" .?!")
        if len(need) >= 4:
            return {"intent": "self_create_table", "need": need}

    m_mk_skill = _SELF_CREATE_SKILL_RE.match(cmd_norm)
    if m_mk_skill:
        m_sk_raw = _SELF_CREATE_SKILL_RE.match(cmd_raw)
        goal = (m_sk_raw.group(1) if m_sk_raw else m_mk_skill.group(1)).strip(" .?!")
        if len(goal) >= 4:
            return {"intent": "self_create_skill", "goal": goal}

    if _SELF_AUTO_UPGRADE_RE.search(cmd_norm):
        return {"intent": "self_auto_upgrade"}

    if _SELF_LIST_EXT_RE.search(cmd_norm):
        return {"intent": "self_list_extensions"}

    m_teach = _TEACH_EXAMPLE_RE.search(cmd_raw)
    if m_teach:
        inp = m_teach.group(1).strip()
        out = m_teach.group(2).strip()
        if len(inp) >= 2 and len(out) >= 2:
            return {"intent": "teach_example", "input_text": inp, "ideal_response": out}

    m_same_p = _LINK_SAME_PERSON_RE.match(cmd_raw)
    if m_same_p:
        name_a = m_same_p.group(1).strip(" .@")
        name_b = m_same_p.group(2).strip(" .@")
        if len(name_a) >= 2 and len(name_b) >= 2 and name_a.lower() != name_b.lower():
            return {"intent": "link_same_person", "name_a": name_a, "name_b": name_b}

    m_link_self = _LINK_SELF_ALIAS_RE.match(cmd_raw)
    if m_link_self:
        alias = m_link_self.group(1).strip(" .")
        if len(alias) >= 2:
            return {"intent": "link_identity", "target_self": True, "target_query": None, "alias": alias, "alias_type": "real_name"}

    m_link_mention = _LINK_MENTION_IS_RE.match(cmd_raw)
    if m_link_mention:
        alias = m_link_mention.group(1).strip(" .")
        target = m_link_mention.group(2).strip(" .")
        return {"intent": "link_identity", "target_self": False, "target_query": target, "alias": alias, "alias_type": "nickname"}

    m_link_nick = _LINK_ALIAS_NICK_RE.match(cmd_raw)
    if m_link_nick:
        target = _clean_target_name(m_link_nick.group(1))
        alias = m_link_nick.group(2).strip(" .")
        if target and len(alias) >= 2:
            return {"intent": "link_identity", "target_self": False, "target_query": target, "alias": alias, "alias_type": "nickname"}

    m_link_role = _LINK_ALIAS_ROLE_RE.match(cmd_raw)
    if m_link_role:
        target = _clean_target_name(m_link_role.group(1))
        alias = m_link_role.group(2).strip(" .")
        if target and len(alias) >= 2:
            return {"intent": "link_identity", "target_self": False, "target_query": target, "alias": alias, "alias_type": "real_name"}

    m_rem = _REMEMBER_FACT_RE.match(cmd_norm)
    if m_rem and not cmd_norm.endswith("?"):
        fact = m_rem.group(1).strip(" .")
        # Recupera la versión original sin perder tildes si solo difiere en longitud mínima
        m_rem_raw = re.match(
            r"^(?:recuerda|acu[eé]rdate|anota|guarda|gr[aá]bate|aprende|no\s+(?:te\s+)?olvides)\s+(?:bien\s+)?(?:de\s+)?(?:que\s+)?(.+)$",
            cmd_raw,
            re.IGNORECASE,
        )
        raw_fact = (m_rem_raw.group(1).strip(" .") if m_rem_raw else fact)
        if len(raw_fact) >= 4:
            return {"intent": "remember_fact", "fact": raw_fact}

    m_rem_trail = _REMEMBER_TRAILING_RE.match(cmd_raw)
    if m_rem_trail and not cmd_norm.endswith("?"):
        raw_fact = m_rem_trail.group(1).strip(" .")
        if len(raw_fact) >= 4:
            return {"intent": "remember_fact", "fact": raw_fact}

    if _KG_OVERVIEW_RE.search(cmd_norm):
        return {"intent": "kg_overview"}

    m_who_is = _WHO_IS_RE.match(cmd_norm)
    if m_who_is:
        t_q = m_who_is.group(1).strip(" ?.!,")
        if len(t_q) >= 2 and len(t_q) <= 45:
            return {"intent": "who_is", "target_query": t_q}

    if _CHANNEL_SUMMARY_RE.search(cmd_norm):
        return {"intent": "channel_summary"}
    if _BOT_THOUGHTS_RE.search(cmd_norm):
        return {"intent": "bot_thoughts"}
    if _BOT_STATUS_RE.search(cmd_norm):
        return {"intent": "bot_status"}
    if _WEB_KNOWLEDGE_LIST_RE.search(cmd_norm):
        return {"intent": "web_knowledge_list"}

    return None
