"""Chapter restart boundaries with real local storage and a deterministic provider."""

import json
import sqlite3
from contextlib import closing

import pytest
from ielts_novel import orchestrator as runner
from ielts_novel.config import AppConfig
from ielts_novel.models import (
    Chapter,
    ConvertedChapter,
    ConvertedParagraph,
    InsertedTerm,
    Paragraph,
    VocabularyItem,
)
from ielts_novel.providers.base import ProviderResult
from ielts_novel.storage.glossary_store import GlossaryStore
from ielts_novel.storage.progress_store import ProgressStore


class Interrupted(BaseException):
    """Stop at a durable boundary, leaving a running chapter eligible for recovery."""


class Offline:
    def __init__(self, stem="river"):
        self.calls = 0
        self.words = [stem + chr(97 + i // 26) + chr(97 + i % 26) for i in range(28)]

    def catalog(self):
        return [VocabularyItem(word=w, lemma=w, meaning="含义", part_of_speech="noun") for w in self.words]

    def generate_chapter(self, chapter, target, review, **kwargs):
        self.calls += 1
        words = self.words
        text = "".join("小舟缓慢驶过河边渔村" + (f" {words[i]}（含义）" if i < len(words) else "") + "。" for i in range(50))
        terms = [InsertedTerm(word=w, lemma=w, meaning="含义", part_of_speech="noun") for w in words]
        value = ConvertedChapter(
            chapter_id=chapter.chapter_id, chapter_title=chapter.chapter_title,
            paragraphs=[ConvertedParagraph(id=chapter.paragraphs[0].id, converted_text=text, inserted_terms=terms)],
        )
        return ProviderResult(value, value.model_dump_json(), "offline", 100, 200, 0, 0.01)

    def retry_chapter(self, *args, **kwargs):
        raise AssertionError("unexpected retry")


def run(folder, provider, *, overlap=True, cid=1, model="offline"):
    source = Chapter(chapter_id=cid, chapter_title=f"合成第{cid}章", paragraphs=[
        Paragraph(id=f"{cid}-001", text="小舟缓慢驶过河边渔村。" * 50)
    ])
    catalog = provider.catalog() if overlap else Offline("other").catalog()
    config = AppConfig(output_dir=folder, deepseek_model=model)
    return runner.process_single_chapter(source, catalog, provider, config)


def get_json(path):
    return json.loads(path.read_text("utf8"))


@pytest.mark.parametrize("boundary", ["glossary", "completion"])
def test_restart_preserves_counts_without_new_calls_or_usage(tmp_path, monkeypatch, boundary):
    provider = Offline()
    usage_path = tmp_path / "reports" / "usage.json"
    usage_path.parent.mkdir()
    legacy = {"model": "legacy", "input_tokens": 11, "output_tokens": 22, "chapter_id": 9}
    prior = {"input_tokens": 11, "output_tokens": 22, "requests": [legacy], "unrelated": True}
    usage_path.write_text(json.dumps(prior), encoding="utf8")
    record = GlossaryStore.record_chapter

    def after_glossary(self, cid, items):
        record(self, cid, items)
        raise Interrupted

    def before_progress(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        if boundary == "glossary":
            patch.setattr(GlossaryStore, "record_chapter", after_glossary)
        else:
            patch.setattr(ProgressStore, "complete", before_progress)
        with pytest.raises(Interrupted):
            run(tmp_path, provider, overlap=boundary == "glossary")
    checkpoint = tmp_path / "chunk_checkpoints" / "chapter_0001_chunk_01.json"
    saved = get_json(checkpoint)
    assert get_json(tmp_path / "progress.json")["running"] == [1]
    assert run(tmp_path, provider, overlap=boundary == "glossary").passed
    usage = get_json(usage_path)
    assert provider.calls == 1
    assert len(usage["requests"]) == 2
    assert usage["requests"][0] == legacy and usage["unrelated"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (111, 222)
    assert get_json(checkpoint) == saved
    assert get_json(tmp_path / "progress.json")["completed"] == [1]
    with closing(sqlite3.connect(tmp_path / "state.sqlite3")) as db:
        assert db.execute("SELECT SUM(n) FROM chapter_terms").fetchone() == (28,)
    with pytest.raises(runner.RunLimitError):
        run(tmp_path, provider)
    assert provider.calls == 1 and get_json(usage_path) == usage


def test_same_chapter_number_isolated_by_book_and_other_chapters_count_separately(tmp_path):
    for name in ("river", "forest"):
        folder = tmp_path / name
        provider = Offline(name)
        for cid in (1, 2):
            assert run(folder, provider, cid=cid).passed
        assert provider.calls == 2
        usage = get_json(folder / "reports" / "usage.json")
        assert [r["chapter_id"] for r in usage["requests"]] == [1, 2]
        assert usage["input_tokens"] == 200
        assert {r["lemma"]: r["occurrence_count"] for r in get_json(folder / "glossary.json")} == {
            w: 2 for w in provider.words
        }


def test_model_change_does_not_reuse_a_previous_response(tmp_path, monkeypatch):
    provider = Offline()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(runner, "commit_chapter", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    assert run(tmp_path, provider, model="changed").passed
    assert provider.calls == 2
    assert len(get_json(tmp_path / "reports" / "usage.json")["requests"]) == 2


def test_crash_between_raw_response_and_usage_recovers_exact_receipt(tmp_path, monkeypatch):
    from ielts_novel.processors import chapter_converter

    provider = Offline()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(chapter_converter, "write_usage", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    raw, = (tmp_path / "raw_responses").glob("*.json")
    saved = get_json(raw)
    assert saved["request_id"] and saved["usage_known"]
    assert not (tmp_path / "reports/usage.json").exists()
    assert not list((tmp_path / "chunk_checkpoints").glob("*_chunk_*.json"))
    assert run(tmp_path, provider).passed
    assert provider.calls == 1
    receipt, = get_json(tmp_path / "reports/usage.json")["requests"]
    assert all(saved[k] == v for k, v in receipt.items())
    assert get_json(tmp_path / "chunk_checkpoints/chapter_0001_chunk_01.json")["usage"] == [receipt]


def test_recover_unmetered_raw_without_inventing_usage(tmp_path, monkeypatch):
    from ielts_novel.processors import chapter_converter

    provider = Offline()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(chapter_converter, "write_usage", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    raw, = (tmp_path / "raw_responses").glob("*.json")
    saved = get_json(raw)
    for key in ("request_time", "request_id", "usage_known", "output_tokens"):
        saved.pop(key)
    raw.write_text(json.dumps(saved), encoding="utf8")
    with pytest.warns(RuntimeWarning, match="without verifiable usage"):
        assert run(tmp_path, provider).passed
    assert provider.calls == 1
    assert not get_json(tmp_path / "reports/usage.json")["requests"]


def test_previous_checkpoint_without_plan_preserves_prior_history(tmp_path, monkeypatch):
    provider = Offline()
    glossary = GlossaryStore(tmp_path / "state.sqlite3")
    try:
        glossary.record_occurrence(provider.catalog()[0], chapter_id=10)
        glossary.record_chapter(2, [provider.catalog()[1]])
    finally:
        glossary.connection.close()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(ProgressStore, "complete", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    # Simulate an older installation before selection snapshots and per-call IDs.
    (tmp_path / "chunk_checkpoints/chapter_0001_plan.json").unlink()
    raw, = (tmp_path / "raw_responses").glob("*.json")
    raw.unlink()
    checkpoint = tmp_path / "chunk_checkpoints/chapter_0001_chunk_01.json"
    usage = tmp_path / "reports/usage.json"
    for path, key in ((checkpoint, "usage"), (usage, "requests")):
        data = get_json(path)
        for row in data[key]:
            row.pop("request_id")
            row.pop("usage_known")
        path.write_text(json.dumps(data), encoding="utf8")
    original = usage.read_bytes()
    assert run(tmp_path, provider).passed
    assert provider.calls == 1
    assert usage.read_bytes() == original
    counts = {item["lemma"]: item["occurrence_count"] for item in get_json(tmp_path / "glossary.json")}
    assert counts[provider.words[0]] == counts[provider.words[1]] == 2
    assert sum(counts.values()) == 30


def test_another_chapter_finishing_does_not_invalidate_saved_selection(tmp_path, monkeypatch):
    provider = Offline()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(runner, "commit_chapter", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    checkpoint = tmp_path / "chunk_checkpoints/chapter_0001_chunk_01.json"
    original = checkpoint.read_bytes()
    assert run(tmp_path, provider, cid=2).passed
    assert run(tmp_path, provider).passed
    assert provider.calls == 2
    assert checkpoint.read_bytes() == original
    assert len(get_json(tmp_path / "reports/usage.json")["requests"]) == 2


def test_concurrent_receipts_preserve_distinct_calls_and_reject_conflicts(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from ielts_novel.models import UsageRecord
    from ielts_novel.storage.usage import write_usage

    path = tmp_path / "reports/usage.json"
    base = UsageRecord(chapter_id=1, model="offline", input_tokens=1, output_tokens=2, status="success")
    # Distinct requests can have identical timestamps, model, chapter and token counts.
    rows = [base.model_copy(update={"request_id": str(i)}) for i in range(12)]
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda row: write_usage(path, [row]), rows * 2))
    data = get_json(path)
    assert (len(data["requests"]), data["input_tokens"], data["output_tokens"]) == (12, 12, 24)
    with pytest.raises(ValueError, match="conflicting"):
        write_usage(path, [rows[0].model_copy(update={"input_tokens": 253})])
    assert get_json(path) == data


def test_retries_counted_and_unknown_tokens_not_confirmed(tmp_path):
    from dataclasses import replace

    from ielts_novel.processors.chapter_converter import ChapterConverter

    class Retried(Offline):
        def generate_chapter(self, *args, **kwargs):
            result = super().generate_chapter(*args, **kwargs)
            if self.calls > 1:
                return result
            empty = result.chapter.model_copy(update={"paragraphs": []})
            return replace(result, chapter=empty, raw_content=empty.model_dump_json(), input_tokens=0, output_tokens=0)

    provider = Retried()
    source = Chapter(chapter_id=1, chapter_title="合成第1章", paragraphs=[
        Paragraph(id="1-001", text="小舟缓慢驶过河边渔村。" * 50)
    ])
    _, report, rows = ChapterConverter(provider, tmp_path).convert(source, [], [])
    assert report.passed and provider.calls == 2
    assert [row.status for row in rows] == ["quality_failed", "success"]
    assert [row.usage_known for row in rows] == [False, True]
    assert len({row.request_id for row in rows}) == 2
    assert len(get_json(tmp_path / "reports/usage.json")["requests"]) == 2


def test_model_change_reconciles_legacy_checkpoint_before_overwrite(tmp_path, monkeypatch):
    provider = Offline()

    def stop(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(runner, "commit_chapter", stop)
        with pytest.raises(Interrupted):
            run(tmp_path, provider)
    (tmp_path / "reports/usage.json").unlink()
    raw, = (tmp_path / "raw_responses").glob("*.json")
    raw.unlink()
    checkpoint = tmp_path / "chunk_checkpoints/chapter_0001_chunk_01.json"
    saved = get_json(checkpoint)
    saved["usage"][0].pop("request_id")
    saved["usage"][0].pop("usage_known")
    checkpoint.write_text(json.dumps(saved), encoding="utf8")
    assert run(tmp_path, provider, model="changed").passed
    usage = get_json(tmp_path / "reports/usage.json")
    assert len(usage["requests"]) == provider.calls == 2
    assert usage["requests"][0]["request_time"] == saved["usage"][0]["request_time"]
    assert usage["input_tokens"] == 200
