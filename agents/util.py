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
    out: list[str] = []
    for raw in text.replace("\r\n", "\n").split("\n"):
        s = raw.strip()
        if not out:
            out.append(s)
            continue
        if s == "":
            if out[-1] != "":
                out.append("")                       # collapse blank runs into one paragraph break
            continue
        prev = out[-1]
        if prev == "":
            out.append(s)                            # first line of a new paragraph
            continue
        first = s[0]
        if _ENTITY_LINE.match(s) or _URL_LINE.match(s) or first in _CONT_START or first.islower():
            joiner = "" if first in _CONT_START else " "
            out[-1] = f"{prev}{joiner}{s}"
        else:
            out.append(s)                            # a genuine break (list item, new sentence)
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
