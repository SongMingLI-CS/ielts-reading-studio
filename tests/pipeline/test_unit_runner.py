from __future__ import annotations

from app.agents.base import AgentSchemaError
from app.models import UnitStatus
from app.pipeline.unit_runner import UnitRunner

from .conftest import (
    FailOnceQuestionValidator,
    PassValidator,
    review_failed,
    review_passed,
)


def make_runner(pipeline_app, fakes, **changes):
    config, repository, store, _unit = pipeline_app
    values = {
        "config": config,
        "repository": repository,
        "store": store,
        "author": fakes.author,
        "examiner": fakes.examiner,
        "source_text_loader": lambda unit: "原始中文材料",
        "passage_validator": PassValidator(),
        "question_validator": PassValidator(),
    }
    values.update(changes)
    return UnitRunner(**values)


def test_one_unit_happy_path_persists_package_and_stages(pipeline_app, fakes):
    _config, repository, store, unit = pipeline_app
    result = make_runner(pipeline_app, fakes).run(unit.id)

    assert result.status == UnitStatus.COMPLETED
    assert repository.get_unit(unit.id).status == UnitStatus.COMPLETED
    assert store._destination(f"packages/{unit.id}.json").is_file()
    assert fakes.author.brief_calls == 1
    assert fakes.author.write_calls == 1
    assert fakes.examiner.review_calls == 1
    assert fakes.examiner.assessment_calls == 1


def test_passage_issue_returns_only_to_author(pipeline_app, fakes):
    fakes.examiner.review_results = [
        review_failed("unsupported_specific_fact"),
        review_passed(),
    ]

    result = make_runner(pipeline_app, fakes).run("u1")

    assert fakes.author.revise_calls == 1
    assert fakes.examiner.repair_calls == 0
    assert result.status == UnitStatus.COMPLETED


def test_question_issue_repairs_only_failed_group(pipeline_app, fakes):
    validator = FailOnceQuestionValidator(group_id="true_false_not_given")

    result = make_runner(pipeline_app, fakes, question_validator=validator).run("u1")

    assert fakes.examiner.repaired_group_ids == [["true_false_not_given"]]
    assert fakes.author.revise_calls == 0
    assert result.status == UnitStatus.COMPLETED


def test_revision_limit_moves_unit_to_needs_review(pipeline_app, fakes):
    fakes.examiner.review_results = [review_failed("unsupported_specific_fact")]
    runner = make_runner(pipeline_app, fakes)

    result = runner.run("u1")

    assert fakes.author.revise_calls == 2
    assert result.status == UnitStatus.NEEDS_REVIEW


def test_restart_reuses_frozen_passage_without_recalling_author(pipeline_app, fakes):
    _config, repository, _store, _unit = pipeline_app

    def crash(stage):
        if stage == "author_passage":
            raise RuntimeError("simulated crash")

    first = make_runner(pipeline_app, fakes, after_stage=crash)
    try:
        first.run("u1")
    except RuntimeError as exc:
        assert "simulated" in str(exc)
    repository.recover_interrupted_units()

    second = make_runner(pipeline_app, fakes)
    result = second.run("u1")

    assert result.status == UnitStatus.COMPLETED
    assert fakes.author.write_calls == 1
    assert fakes.examiner.assessment_calls == 1


def test_invalid_agent_schema_is_saved_as_failed_unit(pipeline_app, fakes):
    def malformed(*args, **kwargs):
        raise AgentSchemaError("invalid Passage schema")

    fakes.author.write_passage = malformed
    _config, repository, store, unit = pipeline_app

    result = make_runner(pipeline_app, fakes).run(unit.id)

    assert result.status == UnitStatus.FAILED
    assert result.error_code == "agent_schema_error"
    assert repository.get_unit(unit.id).status == UnitStatus.FAILED
    assert store._destination(f"failed/{unit.id}.json").is_file()


def test_concurrent_units_recheck_other_worker_results_before_delivery(pipeline_app, fakes):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.models import QualityReport
    from app.pipeline.service import ReadingStudioService

    config, repo, _store, unit = pipeline_app
    repo.add_unit(unit.model_copy(update={"id": "u2", "ordinal": 2, "source_text_hash": "hash-2"}))
    ready = Barrier(2)
    seen = []
    services = [ReadingStudioService(config, provider=object()) for _ in range(2)]
    runners = [service.unit_runner(service.build_question_index()) for service in services]

    def validate(_passage, _groups, *, existing_questions, **_options):
        seen.append(len(existing_questions))
        time.sleep(0.05)
        return QualityReport(passed=not existing_questions)

    def run(index):
        runner = runners[index]
        runner.author = fakes.author
        runner.examiner = fakes.examiner
        runner.source_text_loader = lambda _: "本地材料"
        runner.after_stage = lambda stage: ready.wait(10) if stage == "examiner_assessment" else None
        runner.passage_validator = PassValidator()
        runner.question_validator = validate
        return runner.run(f"u{index+1}").status

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, index) for index in range(2)]
        errors = [f.exception() for f in futures if f.exception() is not None]
        if errors:
            raise ExceptionGroup("competing runners", errors)
        states = [future.result() for future in futures]
    assert set(states) == {UnitStatus.COMPLETED, UnitStatus.NEEDS_REVIEW}
    assert seen.count(0) == 1
    assert all(n > 0 for n in seen[1:])


def test_failed_completion_is_not_published_to_the_index(pipeline_app, fakes, monkeypatch):
    import pytest

    from app.validators.similarity import QuestionIndex

    _, repo, _, unit = pipeline_app
    index = QuestionIndex()
    transition = repo.transition

    def reject(uid, current, target):
        return False if target == UnitStatus.COMPLETED else transition(uid, current, target)

    monkeypatch.setattr(repo, "transition", reject)
    with pytest.raises(RuntimeError, match="Concurrent"):
        make_runner(pipeline_app, fakes, question_index=index).run(unit.id)
    assert len(index) == 0
