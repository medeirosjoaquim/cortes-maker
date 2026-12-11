#!/usr/bin/env python3
"""Print the parts of a saved HTML page that matter for a keyword list (read-only helper)."""
import html
import re
import sys


def text(path):
    t = open(path, errors="ignore").read()
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", t, flags=re.S)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"\s+", " ", t)


def title(path):
    m = re.search(r"<title>(.*?)</title>", open(path, errors="ignore").read(), flags=re.S)
    return html.unescape(m.group(1)).strip() if m else None


def around(s, kw, before=150, after=450, n=2):
    out, start = [], 0
    for _ in range(n):
        i = s.find(kw, start)
        if i < 0:
            break
        out.append("   …" + s[max(0, i - before):i + after] + "…")
        start = i + after
    return out


if __name__ == "__main__":
    path = sys.argv[1]
    print("###", title(path))
    s = text(path)
    for spec in sys.argv[2:]:
        kw, _, rest = spec.partition("@")
        before, _, after = rest.partition("+")
        for line in around(s, kw, int(before or 150), int(after or 450), 2):
            print(f"[{kw}]", line)
