"""The toy pack's formatter: stdin -> stdout, upper-cases the keywords."""

import sys

text = sys.stdin.buffer.read().decode("utf-8")
for kw in ("let", "fn", "return"):
    text = text.replace(f"{kw} ", f"{kw.upper()} ")
sys.stdout.buffer.write(text.encode("utf-8"))
