"""Phase 3b conservative strategy-based reference data matching."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID
from weakref import ref as weakref_ref

from src.modules.cleaning.exceptions import ERR_CLEANING_ALIAS_CONFLICT
from src.modules.cleaning.models import (
    EntityMatcherStrategy,
    EntityMatchResult,
    FieldDiagnostic,
    MatchedOpportunityDraft,
    NormalizedOpportunityDraft,
    ReferenceDataSnapshot,
)

_ARABIC_DIACRITICS_RE = re.compile(r"[\u0640\u064B-\u065F\u0670]")
_ALEF_RE = re.compile(r"[أإآ]")
_WHITESPACE_RE = re.compile(r"\s+")

_GENERIC_LOCATION_PLACEHOLDERS = frozenset(
    {
        "worldwide",
        "global",
        "remote",
        "all",
        "any",
        "عالمي",
        "عن بعد",
    }
)

_DEFAULT_FUZZY_THRESHOLD = 0.88
_DEFAULT_FUZZY_MARGIN = 0.05


def normalize_lookup_key(value: str) -> str:
    """Normalize text for conservative bilingual (EN/AR) reference matching."""
    text = unicodedata.normalize("NFKC", value).lower()
    text = _ARABIC_DIACRITICS_RE.sub("", text)
    text = _ALEF_RE.sub("ا", text)
    text = text.replace("ة", "ه")
    return _WHITESPACE_RE.sub(" ", text).strip()


@dataclass(frozen=True)
class _ReferenceEntry:
    entity_id: UUID
    canonical_name: str
    keys: frozenset[str]


class _BaseReferenceMatcher:
    """Shared conservative exact-then-fuzzy matcher for reference table rows."""

    entity_type: str = ""
    snapshot_attr: str = ""
    alias_fields: tuple[str, ...] = ()
    exclude_generic_locations: bool = False

    def __init__(
        self,
        fuzzy_threshold: float = _DEFAULT_FUZZY_THRESHOLD,
        fuzzy_margin: float = _DEFAULT_FUZZY_MARGIN,
    ) -> None:
        self._fuzzy_threshold = fuzzy_threshold
        self._fuzzy_margin = fuzzy_margin
        self._cached_snapshot_id: int | None = None
        self._cached_snapshot_ref: weakref_ref[ReferenceDataSnapshot] | None = None
        self._cached_entries: list[_ReferenceEntry] = []

    def match(
        self,
        raw_value: str,
        snapshot: ReferenceDataSnapshot,
    ) -> EntityMatchResult:
        """Match a single raw string conservatively against snapshot rows."""
        search_key = normalize_lookup_key(raw_value)
        if not search_key or (
            self.exclude_generic_locations
            and search_key in _GENERIC_LOCATION_PLACEHOLDERS
        ):
            return EntityMatchResult(
                entity_type=self.entity_type,
                raw_value=raw_value,
                matched_id=None,
                matched_name=None,
                confidence=0.0,
                status="unmatched",
            )

        entries = self._get_entries(snapshot)
        exact_hits = [entry for entry in entries if search_key in entry.keys]
        if len(exact_hits) == 1:
            hit = exact_hits[0]
            return EntityMatchResult(
                entity_type=self.entity_type,
                raw_value=raw_value,
                matched_id=hit.entity_id,
                matched_name=hit.canonical_name,
                confidence=1.0,
                status="matched",
            )
        if len(exact_hits) > 1:
            return EntityMatchResult(
                entity_type=self.entity_type,
                raw_value=raw_value,
                matched_id=None,
                matched_name=None,
                confidence=0.0,
                status="ambiguous",
            )

        return self._fuzzy_match(raw_value, search_key, entries)

    def _get_entries(self, snapshot: ReferenceDataSnapshot) -> list[_ReferenceEntry]:
        snap_id = id(snapshot)
        if (
            self._cached_snapshot_id == snap_id
            and self._cached_snapshot_ref is not None
            and self._cached_snapshot_ref() is snapshot
        ):
            return self._cached_entries
        entries = self._build_entries(snapshot)
        self._cached_snapshot_id = snap_id
        self._cached_snapshot_ref = weakref_ref(snapshot)
        self._cached_entries = entries
        return entries

    def _build_entries(self, snapshot: ReferenceDataSnapshot) -> list[_ReferenceEntry]:
        rows: list[dict[str, Any]] = getattr(snapshot, self.snapshot_attr, [])
        entries: list[_ReferenceEntry] = []
        for row in rows:
            entry = self._row_to_entry(row)
            if entry is not None:
                entries.append(entry)
        return entries

    def _row_to_entry(self, row: dict[str, Any]) -> _ReferenceEntry | None:
        raw_id = row.get("id")
        if raw_id is None:
            return None
        entity_id = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
        keys = {
            normalize_lookup_key(str(row[field]))
            for field in self.alias_fields
            if row.get(field) is not None and str(row[field]).strip()
        }
        keys.discard("")
        if not keys:
            return None
        canonical = str(
            row.get("name_en")
            or row.get("name_ar")
            or row.get("code")
            or row.get("iso_code")
            or ""
        )
        return _ReferenceEntry(
            entity_id=entity_id,
            canonical_name=canonical,
            keys=frozenset(keys),
        )

    def _fuzzy_match(
        self,
        raw_value: str,
        search_key: str,
        entries: list[_ReferenceEntry],
    ) -> EntityMatchResult:
        scored: list[tuple[float, _ReferenceEntry]] = []
        for entry in entries:
            best_score = max(
                SequenceMatcher(None, search_key, candidate_key).ratio()
                for candidate_key in entry.keys
            )
            if best_score >= self._fuzzy_threshold:
                scored.append((best_score, entry))

        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            return self._unmatched(raw_value)

        top_score, top_entry = scored[0]
        if len(scored) > 1 and (top_score - scored[1][0]) < self._fuzzy_margin:
            return EntityMatchResult(
                entity_type=self.entity_type,
                raw_value=raw_value,
                matched_id=None,
                matched_name=None,
                confidence=round(top_score, 4),
                status="ambiguous",
            )

        return EntityMatchResult(
            entity_type=self.entity_type,
            raw_value=raw_value,
            matched_id=top_entry.entity_id,
            matched_name=top_entry.canonical_name,
            confidence=round(top_score, 4),
            status="matched",
        )

    def _unmatched(self, raw_value: str) -> EntityMatchResult:
        return EntityMatchResult(
            entity_type=self.entity_type,
            raw_value=raw_value,
            matched_id=None,
            matched_name=None,
            confidence=0.0,
            status="unmatched",
        )


class CountryMatcher(_BaseReferenceMatcher):
    entity_type = "country"
    snapshot_attr = "countries"
    alias_fields = (
        "name_en",
        "name_ar",
        "nationality_name_en",
        "nationality_name_ar",
        "iso_code",
        "iso_code2",
    )
    exclude_generic_locations = True


class CityMatcher(_BaseReferenceMatcher):
    entity_type = "city"
    snapshot_attr = "cities"
    alias_fields = ("name_en", "name_ar")
    exclude_generic_locations = True


class InstitutionMatcher(_BaseReferenceMatcher):
    entity_type = "institution"
    snapshot_attr = "institutions"
    alias_fields = ("name_en", "name_ar", "short_name_en", "short_name_ar")


class MajorMatcher(_BaseReferenceMatcher):
    entity_type = "major"
    snapshot_attr = "majors"
    alias_fields = ("name_en", "name_ar")


class EducationLevelMatcher(_BaseReferenceMatcher):
    entity_type = "education_level"
    snapshot_attr = "education_levels"
    alias_fields = ("code", "name_en", "name_ar")


class OpportunityTypeMatcher(_BaseReferenceMatcher):
    entity_type = "opportunity_type"
    snapshot_attr = "opportunity_types"
    alias_fields = ("name_en", "name_ar", "code")


class SpecialStatusMatcher(_BaseReferenceMatcher):
    entity_type = "special_status"
    snapshot_attr = "special_statuses"
    alias_fields = ("name_en", "name_ar", "code")


class LanguageMatcher(_BaseReferenceMatcher):
    entity_type = "language"
    snapshot_attr = "languages_master"
    alias_fields = ("iso_code", "name_en", "name_ar")


class ReferenceMatcherService:
    """Pure in-memory Phase 3b coordinator composing entity matcher strategies."""

    def __init__(
        self,
        strategies: dict[str, EntityMatcherStrategy] | None = None,
    ) -> None:
        default_strategies: list[EntityMatcherStrategy] = [
            CountryMatcher(),
            CityMatcher(),
            InstitutionMatcher(),
            MajorMatcher(),
            EducationLevelMatcher(),
            OpportunityTypeMatcher(),
            SpecialStatusMatcher(),
            LanguageMatcher(),
        ]
        self._strategies: dict[str, EntityMatcherStrategy] = (
            dict(strategies)
            if strategies is not None
            else {strategy.entity_type: strategy for strategy in default_strategies}
        )

    def match_all(
        self,
        draft: NormalizedOpportunityDraft,
        snapshot: ReferenceDataSnapshot,
    ) -> MatchedOpportunityDraft:
        """Resolve all scalar and list entity references against snapshot."""
        match_results: list[EntityMatchResult] = []
        diagnostics = list(draft.diagnostics)

        language_id = self._match_single(
            "language", draft.language_code, snapshot, match_results, diagnostics
        )
        institution_id = self._match_single(
            "institution",
            draft.provider_institution_name,
            snapshot,
            match_results,
            diagnostics,
        )
        opportunity_type_id = self._match_single(
            "opportunity_type",
            draft.opportunity_type,
            snapshot,
            match_results,
            diagnostics,
        )

        eligible_country_ids = self._match_many(
            "country", draft.eligible_countries, snapshot, match_results, diagnostics
        )
        study_location_ids = self._match_many(
            "city", draft.study_locations, snapshot, match_results, diagnostics
        )
        education_level_ids = self._match_many(
            "education_level",
            draft.education_levels,
            snapshot,
            match_results,
            diagnostics,
        )
        major_ids = self._match_many(
            "major", draft.majors, snapshot, match_results, diagnostics
        )
        special_status_ids = self._match_many(
            "special_status",
            draft.special_statuses,
            snapshot,
            match_results,
            diagnostics,
        )

        return MatchedOpportunityDraft(
            title=draft.title,
            description=draft.description,
            eligibility_text=draft.eligibility_text,
            application_url=draft.application_url,
            source_url=draft.source_url,
            funding_amount=draft.funding_amount,
            funding_currency_code=draft.funding_currency_code,
            funding_description=draft.funding_description,
            deadline=draft.deadline,
            is_remote=draft.is_remote,
            provider_institution_name=draft.provider_institution_name,
            opportunity_type=draft.opportunity_type,
            eligible_countries=draft.eligible_countries,
            study_locations=draft.study_locations,
            education_levels=draft.education_levels,
            majors=draft.majors,
            special_statuses=draft.special_statuses,
            language_code=draft.language_code,
            language_id=language_id,
            provider_institution_id=institution_id,
            opportunity_type_id=opportunity_type_id,
            eligible_country_ids=eligible_country_ids,
            study_location_ids=study_location_ids,
            education_level_ids=education_level_ids,
            major_ids=major_ids,
            special_status_ids=special_status_ids,
            match_results=match_results,
            diagnostics=diagnostics,
        )

    def _match_single(
        self,
        entity_type: str,
        raw_value: str | None,
        snapshot: ReferenceDataSnapshot,
        match_results: list[EntityMatchResult],
        diagnostics: list[FieldDiagnostic],
    ) -> UUID | None:
        if raw_value is None or not raw_value.strip():
            return None
        strategy = self._strategies[entity_type]
        result = strategy.match(raw_value, snapshot)
        match_results.append(result)
        self._record_ambiguous_diagnostic(result, diagnostics)
        return result.matched_id

    def _match_many(
        self,
        entity_type: str,
        raw_values: list[str],
        snapshot: ReferenceDataSnapshot,
        match_results: list[EntityMatchResult],
        diagnostics: list[FieldDiagnostic],
    ) -> list[UUID]:
        strategy = self._strategies[entity_type]
        matched_ids: list[UUID] = []
        seen_ids: set[UUID] = set()
        seen_keys: set[str] = set()
        for raw_value in raw_values:
            key = normalize_lookup_key(raw_value)
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            result = strategy.match(raw_value, snapshot)
            match_results.append(result)
            self._record_ambiguous_diagnostic(result, diagnostics)
            if result.matched_id is not None and result.matched_id not in seen_ids:
                seen_ids.add(result.matched_id)
                matched_ids.append(result.matched_id)
        return matched_ids

    @staticmethod
    def _record_ambiguous_diagnostic(
        result: EntityMatchResult,
        diagnostics: list[FieldDiagnostic],
    ) -> None:
        if result.status == "ambiguous":
            diagnostics.append(
                FieldDiagnostic(
                    field_name=result.entity_type,
                    status="ambiguous",
                    message=f"Ambiguous reference match for '{result.raw_value}'",
                    error_code=ERR_CLEANING_ALIAS_CONFLICT,
                )
            )
