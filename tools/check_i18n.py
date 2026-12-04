"""Prüft die Sprachdateien: findet alle zu übersetzenden Texte im Code und meldet fehlende, überzählige und
fehlerhafte Übersetzungen.

    python tools/check_i18n.py [sprache]      (Standard: de)

Erfasst werden t("…") / i18n.t("…") in Python, {{ _("…") }} in den Vorlagen und tr("…") in JavaScript
(Schlüssel in der Sprachdatei mit Präfix "js:").
"""
from __future__ import annotations

import ast
import json
import re
import string
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
_TPL = re.compile(r"""\b_\(\s*(["'])((?:\\.|(?!\1).)*)\1""", re.S)
_JS = re.compile(r"""\btr\(\s*(["'`])((?:\\.|(?!\1).)*)\1""", re.S)


def _unescape(s: str) -> str:
    return s.encode("utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8") if "\\" in s else s


def python_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for f in APP.rglob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.args:
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
                if name == "t":
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        keys.setdefault(arg.value, f"{f.relative_to(ROOT)}:{node.lineno}")
                    else:
                        print(f"WARNUNG {f.relative_to(ROOT)}:{node.lineno}: t() ohne festen Text (f-String?)")
    return keys


def regex_keys(pattern: re.Pattern, files, prefix: str = "") -> dict[str, str]:
    keys: dict[str, str] = {}
    for f in files:
        text = f.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            keys.setdefault(prefix + _unescape(m.group(2)), f"{f.relative_to(ROOT)}:{line}")
    return keys


def fields(s: str) -> set[str]:
    try:
        return {f for _, f, _, _ in string.Formatter().parse(s) if f}
    except ValueError:
        return {"<ungültig>"}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows-Konsole (cp1252)
    lang = sys.argv[1] if len(sys.argv) > 1 else "de"
    cat: dict[str, str] = {}
    for f in sorted((APP / "locales" / lang).glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except ValueError as exc:
            print(f"FEHLER {f.relative_to(ROOT)}: kein gültiges JSON – {exc}")
            return 1
        for k in data:
            if k in cat and cat[k] != data[k]:
                print(f"DOPPELT mit anderem Text: {k!r} ({f.name})")
        cat.update(data)
    templates = list((APP / "templates").glob("*.html"))
    used = {**python_keys(), **regex_keys(_TPL, templates),
            **regex_keys(_JS, list((APP / "static").glob("*.js")) + templates, "js:")}
    missing = {k: w for k, w in used.items() if k not in cat}
    unused = [k for k in cat if k not in used and not k.startswith("_")]
    bad = [k for k in cat if k in used and fields(k.removeprefix("js:")) != fields(cat[k])]
    for k, where in sorted(missing.items(), key=lambda x: x[1]):
        print(f"FEHLT  {where}: {k!r}")
    for k in bad:
        print(f"PLATZHALTER passen nicht: {k!r} -> {cat[k]!r}")
    for k in unused:
        print(f"UNBENUTZT: {k!r}")
    print(f"{len(used)} Texte im Code, {len(cat)} Übersetzungen ({lang}), {len(missing)} fehlen, "
          f"{len(bad)} mit falschen Platzhaltern, {len(unused)} unbenutzt")
    return 1 if missing or bad else 0


if __name__ == "__main__":
    sys.exit(main())
