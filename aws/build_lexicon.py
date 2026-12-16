"""從完整詞庫挑出 AWS 版可以用的詞條：只留中正辭典、文化部語料庫、地名庫。

「我、你、今天」等常用詞在 2026-09 換成了來源未確認的影片，會被濾掉；
lexicon_restore.json 是這些詞更早的版本，來源都在允許清單內，用來補回。
"""
import json
from pathlib import Path

ALLOWED = {"twtsl", "moc", "placename"}
ROOT = Path(__file__).resolve().parent

full = json.loads((ROOT.parent / "recordings" / "lexicon.json").read_text("utf-8"))
kept = {}
for gloss, value in full.items():
    entries = value if isinstance(value, list) else [value]
    entries = [e for e in entries if str(e.get("source", "")).split(":")[0] in ALLOWED]
    if entries:
        kept[gloss] = entries if isinstance(value, list) else entries[0]
restored = json.loads((ROOT / "lexicon_restore.json").read_text("utf-8"))
for gloss, entry in restored.items():
    if entry["source"].split(":")[0] in ALLOWED:
        kept.setdefault(gloss, entry)
(ROOT / "lexicon_aws.json").write_text(json.dumps(kept, ensure_ascii=False, separators=(",", ":")), "utf-8")
print(f"{len(full)} -> {len(kept)} glosses")
