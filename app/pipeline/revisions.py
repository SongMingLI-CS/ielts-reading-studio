"""Local editorial correction. No provider request or automatic approval."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, ValidationError

from app.grading import marking_key
from app.models import (
    QualityReport,
    QuestionGroup,
    QuestionType,
    ReadingPackage,
    ReadingPassage,
    SourceBrief,
    UnitStatus,
)
from app.planning.units import question_total
from app.storage.repositories import PackageUnavailable, package_digest
from app.validators.passage import validate_passage
from app.validators.questions import validate_questions

if TYPE_CHECKING:
    from app.pipeline.service import ReadingStudioService


class RevisionContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_brief: SourceBrief
    passage: ReadingPassage
    question_groups: list[QuestionGroup]


class RevisionInvalid(ValueError):
    pass


def _editable(service: ReadingStudioService, unit_id: str):
    unit = service.repository.get_unit(unit_id)
    if unit is None:
        raise KeyError("单元不存在")
    if any(row["status"] == "in_progress" and row["payload"].get("mode") == "exam"
           for row in service.repository.list_practice_attempts(unit_id)):
        raise PackageUnavailable("请先结束正在进行的考试")
    if unit.status == UnitStatus.NEEDS_REVIEW:
        return unit, None
    sample = service.repository.get_review_sample(unit_id)
    if unit.status == UnitStatus.COMPLETED and sample and sample["status"] == "failed":
        return unit, service.load_package(unit_id)
    raise PackageUnavailable("仅允许修改自动质检退回或人工标记需返工的篇目")


def revision_form(service: ReadingStudioService, unit_id: str) -> dict:
    unit, previous = _editable(service, unit_id)
    if previous:
        fields = previous.model_dump(mode="json", include=set(RevisionContent.model_fields))
    else:
        fields = service.repository.revision_material(unit_id)
    return {"unit": unit, "base_version": package_digest(previous or unit), "fields": fields}


def _check_questions(revision: RevisionContent, expected: int) -> None:
    groups = revision.question_groups
    if sum(len(group.questions) for group in groups) != expected:
        raise RevisionInvalid(f"修订题组必须有 {expected} 道题")
    judgements = {
        QuestionType.TRUE_FALSE_NOT_GIVEN: {"true", "false", "not given"},
        QuestionType.YES_NO_NOT_GIVEN: {"yes", "no", "not given"},
    }
    for group in groups:
        if not group.questions or not group.instructions.strip():
            raise RevisionInvalid("修订题组必须有说明和题目")
        for question in group.questions:
            if not question.prompt.strip() or not question.answer.strip():
                raise RevisionInvalid(f"修订题组第 {question.number} 题缺少题干或答案")
            key = marking_key(group, question)
            allowed = judgements.get(group.type)
            if group.type == QuestionType.MATCHING_HEADINGS:
                allowed = set(key["aliases"].values())
            if group.type == QuestionType.MATCHING_INFORMATION:
                allowed = {row.label.strip().casefold() for row in revision.passage.paragraphs}
            if allowed is not None and (
                len(key["sets"]) != len(question.acceptable_answers) + 1
                or any(value not in allowed for answer in key["sets"] for value in answer)
            ):
                raise RevisionInvalid(f"修订题组第 {question.number} 题的答案不在有效选项中")


def revise(service: ReadingStudioService, unit_id: str, base_version: str, content: str, note: str) -> str:
    note = note.strip()
    if not note or len(note) > 500 or len(content.encode("utf-8")) > 512_000:
        raise RevisionInvalid("请填写 1 至 500 字修订说明，内容不得超过 512 KB")
    try:
        revision = RevisionContent.model_validate_json(content)
    except ValidationError as exc:
        raise RevisionInvalid("请检查 JSON 格式及字段，只能填写来源摘要、文章和题组") from exc
    unit, previous = _editable(service, unit_id)
    if package_digest(previous or unit) != base_version:
        raise PackageUnavailable("题包已变化，请重新载入")
    if previous and revision.model_dump(mode="json") == previous.model_dump(
        mode="json", include=set(RevisionContent.model_fields)
    ):
        raise RevisionInvalid("未发现内容变化。原稿无误时可直接复审")
    if revision.passage.difficulty != unit.difficulty or [g.type for g in revision.question_groups] != unit.question_types:
        raise RevisionInvalid("难度、题型及顺序必须和原任务一致")
    _check_questions(revision, question_total(unit.difficulty))
    passage = validate_passage(service.source_text_for_unit(unit), revision.source_brief, revision.passage)
    if not passage.passed:
        raise RevisionInvalid("文章质检未通过 " + "、".join(sorted(set(passage.codes))))
    with service.store.question_gate():
        current, existing = _editable(service, unit_id)
        if unit != current or package_digest(existing or current) != base_version:
            raise PackageUnavailable("版本冲突，请刷新后重试")
        index = service._question_index
        service._sync_index(index)
        questions = validate_questions(
            revision.passage, revision.question_groups, question_total(unit.difficulty),
            index.stems_excluding(unit_id), unit_id=unit_id,
            duplicate_threshold=service.config.question_duplicate_threshold,
        )
        if not questions.passed:
            raise RevisionInvalid("题组质检未通过 " + "、".join(sorted(set(questions.codes))))
        quality = QualityReport(
            passed=True, source_coverage=passage.source_coverage,
            passage_word_count=passage.passage_word_count, paragraph_count=passage.paragraph_count,
            metrics={**passage.metrics, **questions.metrics},
            revision_count=(previous.quality_report.revision_count if previous else 0) + 1,
        )
        candidate = ReadingPackage(
            unit=unit.model_copy(update={"status": UnitStatus.COMPLETED}),
            source_brief=revision.source_brief, passage=revision.passage,
            question_groups=revision.question_groups, quality_report=quality,
            usage_records=previous.usage_records if previous else service.repository.list_usage_records(unit_id),
        )
        return service.repository.save_revision(unit, previous, candidate, note)
