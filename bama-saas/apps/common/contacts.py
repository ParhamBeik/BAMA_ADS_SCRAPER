"""Hide a seller's contact details written into free text. No Django.

Bama shows a phone number only on its own page. Some sellers type theirs into
the description as well (77 of 33,624 live ads on 2026-12-23), and an answer
open to anyone must not hand those out in bulk.
"""

import re

HIDDEN = "[شماره پنهان است]"

_SEP = r"[ \t._\-()]*"
_D = r"[0-9۰-۹٠-٩]"
# An Iranian number, in any digits and with any spacing: 0 or +98/0098/98, then
# ten more. The bare form needs a leading 9, so a date (1404.05.12) or a price
# never matches.
_PHONE = re.compile(
    rf"(?<!{_D})"
    rf"(?:(?:\+|[0۰٠]{{2}})?{_SEP}[9۹٩]{_SEP}[8۸٨]{_SEP}[0۰٠]?(?:{_SEP}{_D}){{10}}"
    rf"|(?:\+|[0۰٠]{{2}}){_SEP}[1-9۱-۹١-٩](?:{_SEP}{_D}){{9,13}}"  # another country's code
    rf"|[0۰٠](?:{_SEP}{_D}){{10}}"
    rf"|[9۹٩](?:{_SEP}{_D}){{9}})"
    rf"(?!{_D})"
)
_HANDLE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|wa\.me|telegram\.me|instagram\.com)/\S+"
    r"|(?<![\w.])@[A-Za-z][\w.]{3,}",
    re.IGNORECASE,
)


def hide_contacts(text: str) -> str:
    # Links first: a wa.me address carries the number inside it.
    return _PHONE.sub(HIDDEN, _HANDLE.sub(HIDDEN, text or ""))
