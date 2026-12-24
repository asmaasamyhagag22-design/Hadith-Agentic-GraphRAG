"""Anchor ordered retrieval chunks in the pinned, unmodified Arabic source."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
import re
import unicodedata

from src.config import MUSLIM_JSON_PATH, PROCESSED_CHUNKS_PATH
from src.utils import split_isnad_matn

SOURCE_SHA = "63a99e46155dc6e9fcffeb69071a8a77d984ebc3fe5ed880075a78e5bd8299e5"
_LAYOUT = re.compile(r"[\s\u200e\u200f]")


class SourceError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Span:
    chunk_id: str
    hadith_id: int
    start: int
    end: int


def _word(c):
    return c.isalnum() or unicodedata.category(c).startswith("M")


def _bounds(original, parts):
    """Anchor the entire partition, never guess the first occurrence of a substring."""
    if len(parts) == 1 and original == parts[0]:
        return [(0, len(original))]
    positions = [i for i, c in enumerate(original) if not _LAYOUT.fullmatch(c)]
    compact = [_LAYOUT.sub("", text) for text in parts]
    if not all(compact) or "".join(compact) != _LAYOUT.sub("", original):
        raise SourceError("Chunk partition differs from its parent")
    cursor = 0
    bounds = []
    for part in compact:
        a, b = positions[cursor], positions[cursor + len(part) - 1] + 1
        cursor += len(part)
        # Exclude broken words at tokenizer cuts. Never extend outside the hit.
        if a and _word(original[a-1]):
            while a < b and _word(original[a]):
                a += 1
        if b < len(original) and _word(original[b]):
            while b > a and _word(original[b-1]):
                b -= 1
        bounds.append((a, b))
    return bounds


class Corpus:
    def __init__(self, records, chunks, fingerprint):
        self.fingerprint = fingerprint
        self.records = {r["id"]: r for r in records}
        self.spans = {}
        self._passages = {}
        self.chunks = {}
        self.excluded = {}
        groups = defaultdict(list)
        for chunk in chunks:
            cid = chunk["id"]
            meta = chunk["metadata"]
            hid = meta["parent_id"]
            if (cid in self.chunks or hid not in self.records or meta["hadith_number"] != hid
                    or meta["id_in_book"] != self.records[hid]["idInBook"]):
                raise SourceError("Inconsistent chunk provenance")
            self.chunks[cid] = chunk
            groups[hid].append(cid)
        if len(self.records) != len(records) or groups.keys() != self.records.keys():
            raise SourceError("Incomplete corpus")
        for hid, ids in groups.items():
            original = self.records[hid]["arabic"]
            order = [f"{hid}_{i}" for i in range(len(ids))]
            if set(order) != set(ids):
                raise SourceError("Missing chunk number")
            try:
                bounds = _bounds(original, [self.chunks[cid]["text"] for cid in order])
            except SourceError:
                self.excluded.update(dict.fromkeys(ids, "UNRESOLVED_PARTITION"))
                continue
            for cid, (a, b) in zip(order, bounds, strict=True):
                if a >= b or not any(c.isalpha() for c in original[a:b]):
                    self.excluded[cid] = "NO_COMPLETE_WORD"
                    continue
                if self.chunks[cid]["metadata"]["reference_only"]:
                    self.excluded[cid] = "REFERENCE_ONLY"
                    continue
                self.spans[cid] = Span(cid, hid, a, b)

    def _passage(self, cid):
        # Split only retrieved chunks. A quote is one contiguous suffix, never
        # a reconstruction of words across passages or tokenizer cuts.
        if cid not in self._passages:
            segment = self.spans[cid]
            original = self.records[segment.hadith_id]["arabic"]
            matn = split_isnad_matn(original[segment.start:segment.end])
            start = segment.end - len(matn)
            if start < segment.start or not matn.strip() or original[start:segment.end] != matn:
                raise SourceError("UNRESOLVED_MATN")
            self._passages[cid] = Span(cid, segment.hadith_id, start, segment.end)
        return self._passages[cid]

    def lookup(self, hit):
        cid = hit.get("chunk_id")
        if not isinstance(cid, str):
            raise SourceError("UNKNOWN_CHUNK")
        span = self.spans.get(cid)
        if not span:
            raise SourceError(self.excluded.get(cid, "UNKNOWN_CHUNK"))
        if hit.get("hadith_id") != span.hadith_id or hit.get("text") != self.chunks[cid]["text"]:
            raise SourceError("CHUNK_MISMATCH")
        return self._passage(cid)

    def quote(self, span):
        if span.chunk_id not in self.spans or self._passage(span.chunk_id) != span:
            raise SourceError("INVALID_SPAN")
        record = self.records[span.hadith_id]
        return {
            "type": "quote", "hadith_id": span.hadith_id, "id_in_book": record["idInBook"],
            "chunk_id": span.chunk_id, "start": span.start, "end": span.end,
            "source_sha256": self.fingerprint, "text": record["arabic"][span.start:span.end],
        }


@lru_cache(maxsize=1)
def _read(source_path, chunks_path, version):
    data = source_path.read_bytes().replace(b"\r\n", b"\n")
    digest = sha256(data).hexdigest()
    if digest != SOURCE_SHA:
        raise SourceError("Unexpected source version")
    return Corpus(json.loads(data)["hadiths"], json.loads(chunks_path.read_bytes()), digest)


def load_corpus():
    paths = MUSLIM_JSON_PATH, PROCESSED_CHUNKS_PATH
    try:
        version = tuple((s.st_ino, s.st_mtime_ns, s.st_size) for s in (p.stat() for p in paths))
        return _read(*paths, version)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SourceError("SOURCE_ERROR") from exc
