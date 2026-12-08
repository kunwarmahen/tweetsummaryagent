"""Small shared helpers."""
import json
import re

_ENTITY_LINE = re.compile(r"^[$@#]\w[\w']*$")     # a lone cashtag / mention / hashtag on its own line
_URL_LINE = re.compile(r"^https?://\S+$")          # a lone URL on its own line
_CONT_START = ",.);:!?%"                            # a line starting with these continues the previous


def tidy_tweet_text(text: str) -> str:
    """Repair scraping artifacts where X's `innerText` puts inline entities on their own lines.

    A tweet like "SpaceX,\\n$SPCX\\n, announced ..." is stored with newlines around each cashtag /
    mention / hashtag / link, so rendering newlines as <br> breaks the sentence apart. We rejoin
    lone-entity lines and sentence-continuation lines while preserving genuine paragraph breaks
    (blank lines) and intentional list-style breaks (lines starting with a digit or capital).
    """
    if not text:
        return ""

    def is_entity(line: str) -> bool:
        return bool(_ENTITY_LINE.match(line) or _URL_LINE.match(line))

    out: list[str] = []
    pending_blank = False
    for raw in text.replace("\r\n", "\n").split("\n"):
        s = raw.strip()
        if s == "":
            if out:
                pending_blank = True                 # remember a paragraph gap, resolve at next line
            continue
        if not out:
            out.append(s)
            continue
        prev = out[-1]
        first = s[0]
        prev_tail_entity = is_entity(prev.rsplit(" ", 1)[-1]) if prev else False
        if not pending_blank and (is_entity(s) or first in _CONT_START or first.islower()):
            joiner = "" if first in _CONT_START else " "
            out[-1] = f"{prev}{joiner}{s}"           # rejoin a fragment onto the same line
        elif pending_blank and is_entity(s) and prev_tail_entity:
            out[-1] = f"{prev} {s}"                   # collapse a ticker run ($MU\n\n$SKHY) into one line
        else:
            if pending_blank:
                out.append("")                       # a genuine paragraph break
            out.append(s)
        pending_blank = False
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def extract_json(text: str):
    """Best-effort parse of a JSON object/array from an LLM response."""
    text = (text or "").strip()
    # Strip ```json fences if present.
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Fall back to the first balanced {...} or [...] blob.
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError("No JSON found in model response")


def full_text(t, limit: int | None = None) -> str:
    """A tweet as the model should read it: the author's words, plus the post it quotes and
    the title of any link preview — the substance often lives there ("This is good signal")."""
    parts = [(t.text or "").strip()]
    if getattr(t, "quote_text", None):
        who = f"@{t.quote_author}" if getattr(t, "quote_author", None) else "a post"
        parts.append(f"[quoting {who}: {t.quote_text.strip()}]")
    if getattr(t, "card", None):
        parts.append(f"[link: {t.card.strip()}]")
    out = " ".join(p for p in parts if p).replace("\n", " ")
    return out[:limit] if limit else out
