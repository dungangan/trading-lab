"""Bundle the spec, source and tests into one text file for an outside reviewer.

    uv run python scripts/make_review_bundle.py   ->  review_bundle.txt

Data, the virtual environment and git internals are not included.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ["docs/SPEC.md", "pyproject.toml", *sorted(str(p.relative_to(ROOT)).replace("\\", "/")
         for d in ("src", "tests", "scripts") for p in (ROOT / d).rglob("*")
         if p.suffix in {".py", ".ps1"} and "__pycache__" not in p.parts)]

out = ROOT / "review_bundle.txt"
with out.open("w", encoding="utf-8") as f:
    f.write("AI Trading Lab - full source bundle for review\n")
    f.write("Files: " + ", ".join(PARTS) + "\n")
    for rel in PARTS:
        f.write(f"\n\n===== FILE: {rel} =====\n\n")
        f.write((ROOT / rel).read_text(encoding="utf-8"))
print(f"wrote {out} ({out.stat().st_size // 1024} KB, {len(PARTS)} files)")
