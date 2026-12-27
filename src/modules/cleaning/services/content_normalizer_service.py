"""Phase 3a deterministic content, date, and funding normalization."""

from __future__ import annotations

import html
import re
import unicodedata
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from bs4 import BeautifulSoup, FeatureNotFound

from src.modules.cleaning.models import (
    DateNormalizationResult,
    FieldDiagnostic,
    FundingNormalizationResult,
    NormalizedOpportunityDraft,
    ParsedLanguageRequirement,
    ParsedTestRequirement,
    Phase2Assessment,
    TextNormalizationResult,
)

_HTML_TAG_HINT_RE = re.compile(r"<[a-zA-Z!/][^>]*>")
_HORIZONTAL_WS_RE = re.compile(r"[ \t\f\v]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")
_AMOUNT_WITH_PREFIX_RE = re.compile(
    r"^(?P<cur>US\$|\$|€|£|﷼|[A-Za-z]{3})\s*(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)$"
)
_AMOUNT_WITH_SUFFIX_RE = re.compile(
    r"^(?P<num>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?P<cur>US\$|\$|€|£|﷼|[A-Za-z]{3})$"
)

_ISO_4217_CODES = frozenset(
    {
        "AED",
        "AUD",
        "BHD",
        "CAD",
        "CHF",
        "CNY",
        "DKK",
        "EGP",
        "EUR",
        "GBP",
        "HKD",
        "INR",
        "JOD",
        "JPY",
        "KRW",
        "KWD",
        "MAD",
        "MYR",
        "NOK",
        "NZD",
        "OMR",
        "QAR",
        "SAR",
        "SEK",
        "SGD",
        "TRY",
        "USD",
    }
)

_SYMBOL_TO_ISO = {
    "$": "USD",
    "US$": "USD",
    "€": "EUR",
    "£": "GBP",
    "﷼": "SAR",
}

_MIN_GREGORIAN_YEAR = 1900

_DIGIT_TRANS = str.maketrans(
    "٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬٪",
    "01234567890123456789.,%",
)
_ARABIC_DIACRITICS_RE = re.compile(r"[\u0640\u064B-\u065F\u0670]")
_ALEF_RE = re.compile(r"[أإآ]")

_GPA_SCALE_MAX: dict[str, Decimal] = {
    "OUT_OF_4": Decimal("4"),
    "OUT_OF_5": Decimal("5"),
    "OUT_OF_100": Decimal("100"),
}
_GPA_SOFT_RE = re.compile(
    r"\b(?:preferred|recommended|competitive|desirable|ideal|advantageous)\b"
    r"|يفضل|مستحسن|مرغوب|تنافسي|الافضل",
    re.IGNORECASE,
)
_GPA_EXPLICIT_SCALE_RE = re.compile(
    r"(?P<val>[+-]?\d+(?:\.\d+)?)\s*(?:/|out\s+of|من)\s*(?P<scale>4(?:\.0+)?|5(?:\.0+)?|100(?:\.0+)?)(?![\d.])",
    re.IGNORECASE,
)
_GPA_ON_SCALE_RE = re.compile(
    r"(?P<val>[+-]?\d+(?:\.\d+)?)\s+on\s+(?:a\s+)?(?P<scale>4(?:\.0+)?|5(?:\.0+)?|100(?:\.0+)?)(?:[- ]point)?\s+scale\b",
    re.IGNORECASE,
)
_GPA_UNSUPPORTED_SCALE_RE = re.compile(
    r"(?P<val>[+-]?\d+(?:\.\d+)?)\s*(?:/|out\s+of|من)\s*(?P<scale>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_GPA_PERCENT_RE = re.compile(
    r"(?P<val>[+-]?\d+(?:\.\d+)?)\s*(?:%|percent\b|بالمئ[هة]|بالمي[هة]|في\s+المئ[هة]|في\s+المي[هة])",
    re.IGNORECASE,
)

_TEST_OR_SPLIT_RE = re.compile(r"\s+(?:or|او|أو)\s+", re.IGNORECASE)
_TEST_WAIVED_RE = re.compile(
    r"\b(?:no\s+tests?\s+required|not\s+required|waived|none)\b|غير\s+مطلوب|لا\s+يشترط",
    re.IGNORECASE,
)
_TEST_OPTIONAL_RE = re.compile(
    r"\b(?:optional|preferred|recommended|if\s+available)\b|اختياري|يفضل|مستحسن",
    re.IGNORECASE,
)
_TEST_PREFIX_BOILERPLATE_RE = re.compile(
    r"^(?:(?:minimum|min\.?|at\s+least|required|optional|preferred|recommended|score\s+of|score|overall|band|لا\s+يقل\s+عن|على\s+الاقل|مطلوب|اختياري|يفضل|درجه|بدرجه|معدل|بمعدل)\s+)+",
    re.IGNORECASE,
)
_TEST_SUFFIX_BOILERPLATE_RE = re.compile(
    r"(?:\s+(?:minimum|min\.?|at\s+least|required|optional|preferred|recommended|or\s+higher|or\s+above|and\s+above|points?|score|overall|band|على\s+الاقل|فاكثر|فأعلى|اعلى|او\s+اعلى|مطلوب|اختياري|يفضل))+$",
    re.IGNORECASE,
)
_TEST_INLINE_QUALIFIER_RE = re.compile(
    r"\b(?:minimum|min\.?|score\s+of|score|overall|band|at\s+least)\b|لا\s+يقل\s+عن|بدرجه|درجه|بمعدل|معدل",
    re.IGNORECASE,
)
_TEST_PAREN_TAG_RE = re.compile(
    r"\(\s*(?:optional|preferred|recommended|required|mandatory|اختياري|يفضل|مستحسن|مطلوب|الزامي)\s*\)",
    re.IGNORECASE,
)
_TEST_NAME_SCORE_RE = re.compile(
    r"^(?P<name>[^\d:=(]+?)(?:[\s:=(]+)(?P<score>[+-]?\d+(?:\.\d+)?)\+?\s*\)?$"
)
_TEST_SCORE_NAME_RE = re.compile(
    r"^\(?\s*(?P<score>[+-]?\d+(?:\.\d+)?)\+?\s*\)?\s+(?P<name>.+)$"
)

_LANG_WAIVED_RE = re.compile(
    r"\b(?:no\s+language\s+required|not\s+required|none)\b|غير\s+مطلوب|لا\s+يشترط",
    re.IGNORECASE,
)
_LANG_OPTIONAL_RE = re.compile(
    r"\b(?:optional|preferred|recommended|advantage|plus|nice\s+to\s+have)\b|اختياري|يفضل|مستحسن|ميزه\s+اضافيه|اضافي",
    re.IGNORECASE,
)
_LANG_BOILERPLATE_RE = re.compile(
    r"\b(?:optional|preferred|recommended|advantage|plus|nice\s+to\s+have|required|mandatory|minimum|min\.?|at\s+least|level|proficiency|or\s+higher|or\s+above|or\s+equivalent)\b"
    r"|اختياري|يفضل|مستحسن|ميزه\s+اضافيه|اضافي|مطلوب|الزامي|على\s+الاقل|لا\s+يقل\s+عن|بمستوى|مستوى|فاعلى|او\s+اعلى",
    re.IGNORECASE,
)
_LANG_PAREN_RE = re.compile(r"^(?P<lang>[^(]+?)\s*\((?P<level>[^)]+)\)\s*$")
_LANG_DELIM_RE = re.compile(r"^(?P<lang>[^:\-–—]+?)\s*[:\-–—]\s*(?P<level>.+?)\s*$")
_KNOWN_PROFICIENCY_TOKENS = (
    "upper intermediate",
    "upper-intermediate",
    "pre-intermediate",
    "native speaker",
    "mother tongue",
    "اللغه الام",
    "لغه ام",
    "intermediate",
    "elementary",
    "proficient",
    "beginner",
    "advanced",
    "fluent",
    "native",
    "basic",
    "متقدم",
    "متوسط",
    "مبتدئ",
    "طليق",
    "بطلاقه",
    "اساسي",
    "c2",
    "c1",
    "b2",
    "b1",
    "a2",
    "a1",
)
_TRAILING_PROFICIENCY_RE = re.compile(
    r"^(?P<lang>.+?)\s+(?P<level>"
    + "|".join(re.escape(tok) for tok in _KNOWN_PROFICIENCY_TOKENS)
    + r")$",
    re.IGNORECASE,
)

_AGE_NO_LIMIT_RE = re.compile(
    r"\b(?:no\s+age\s+(?:limit|restriction)|all\s+ages|any\s+age)\b"
    r"|لا\s+يوجد\s+(?:حد\s+للعمر|شرط\s+عمر)|جميع\s+الاعمار|كل\s+الاعمار",
    re.IGNORECASE,
)
_AGE_RANGE_RE = re.compile(
    r"(?:between|from|من|بين)?\s*(?P<min>-?\d+)\s*(?:\s+(?:and|to|الى|حتى)\s+|\s+و\s*|\s*(?:[-–—]|\.\.)\s*)(?P<max>-?\d+)",
    re.IGNORECASE,
)
_AGE_MAX_RE = re.compile(
    r"(?:(?:under|below|less\s+than|younger\s+than|up\s+to|at\s+most|maximum|max(?:\s+age)?|not\s+older\s+than|no\s+older\s+than|not\s+exceed(?:ing)?|<=|<|اقل\s+من|دون|تحت|لا\s+يزيد\s+عن|لا\s+يتجاوز|بحد\s+اقصى|حتى)\s*:?\s*(?P<max_pre>-?\d+))"
    r"|(?:(?P<max_post>-?\d+)\s*(?:عاما?|سنه|سنوات|years?)?\s*(?:or\s+younger|and\s+under|or\s+under|فاقل|او\s+اقل))",
    re.IGNORECASE,
)
_AGE_MIN_RE = re.compile(
    r"(?:(?:over|above|older\s+than|at\s+least|minimum|min(?:\s+age)?|>=|>|اكثر\s+من|فوق|لا\s+يقل\s+عن|بحد\s+ادنى|على\s+الاقل)\s*:?\s*(?P<min_pre>-?\d+))"
    r"|(?:(?P<min_post>-?\d+)\s*(?:\+|(?:عاما?|سنه|سنوات|years?)?\s*(?:or\s+older|and\s+above|and\s+older|فاكثر|او\s+اكثر)))",
    re.IGNORECASE,
)

_GENDER_INCLUSIVE_RE = re.compile(
    r"\b(?:all\s+genders|any\s+gender|both\s+genders|either\s+gender|no\s+gender\s+restriction|"
    r"regardless\s+of\s+gender|irrespective\s+of\s+gender|open\s+to\s+all|"
    r"men\s+and\s+women|women\s+and\s+men|males?\s+and\s+females?|females?\s+and\s+males?|"
    r"male\s+or\s+female|female\s+or\s+male|male\s*/\s*female|female\s*/\s*male|co-?ed)\b"
    r"|للجنسين|كلا\s+الجنسين|جميع\s+الاجناس|كل\s+الاجناس|"
    r"الذكور\s+والاناث|الاناث\s+والذكور|ذكور\s+واناث|اناث\s+وذكور|"
    r"بغض\s+النظر\s+عن\s+الجنس|لا\s+يشترط\s+جنس|غير\s+مقتصر\s+على|"
    r"\bnot\s+(?:female|male|women|men)\s+only\b|"
    r"\bnot\s+(?:restricted|limited)\s+to\s+(?:female|females|male|males|women|men)\b|"
    r"ليس\s+(?:للاناث|للذكور)\s+فقط",
    re.IGNORECASE,
)
_GENDER_FEMALE_ONLY_RE = re.compile(
    r"\b(?:female(?:s)?\s+only|women\s+only|woman\s+only|girls?\s+only|"
    r"exclusively\s+for\s+(?:women|females?)|"
    r"(?:restricted|limited)\s+to\s+(?:women|females?)|"
    r"open\s+only\s+to\s+(?:women|females?)|"
    r"(?:for|open\s+to)\s+(?:women|females?|female\s+applicants)\s+only|"
    r"female\s+applicants\s+only)\b"
    r"|(?:للاناث|للنساء|للسيدات|للطالبات|اناث|نساء|سيدات|طالبات)\s+فقط"
    r"|(?:مخصص[هة]?|حصر[اًا]?)\s+(?:للاناث|للنساء|للسيدات)",
    re.IGNORECASE,
)
_GENDER_MALE_ONLY_RE = re.compile(
    r"\b(?:male(?:s)?\s+only|men\s+only|man\s+only|boys?\s+only|"
    r"exclusively\s+for\s+(?:men|males?)|"
    r"(?:restricted|limited)\s+to\s+(?:men|males?)|"
    r"open\s+only\s+to\s+(?:men|males?)|"
    r"(?:for|open\s+to)\s+(?:men|males?|male\s+applicants)\s+only|"
    r"male\s+applicants\s+only)\b"
    r"|(?:للذكور|للرجال|للطلاب\s+الذكور|ذكور|رجال)\s+فقط"
    r"|(?:مخصص[هة]?|حصر[اًا]?)\s+(?:للذكور|للرجال)",
    re.IGNORECASE,
)

_SCOPE_EITHER_RE = re.compile(
    r"\b(?:either|both|any\s+nationality|not\s+restricted\s+by\s+nationality|"
    r"citizens?\s+or\s+residents?|residents?\s+or\s+citizens?|"
    r"nationality\s+or\s+residence|residence\s+or\s+nationality|"
    r"nationals?\s+or\s+residents?|citizens?\s+and\s+residents?)\b"
    r"|المواطنين\s+او\s+المقيمين|الجنسيه\s+او\s+الاقامه|ايهما",
    re.IGNORECASE,
)
_SCOPE_NATIONALITY_RE = re.compile(
    r"\b(?:nationality\s+only|citizens?\s+only|citizenship\s+only|nationals?\s+only|"
    r"by\s+nationality|passport\s+holders?\s+only|citizenship\s+required|"
    r"must\s+be\s+a\s+citizen|must\s+hold\s+citizenship|citizenship|nationality|citizens?)\b"
    r"|للجنسيه\s+فقط|جنسيه\s+فقط|الجنسيه\s+فقط|حسب\s+الجنسيه|"
    r"للمواطنين\s+فقط|مواطنين\s+فقط|للمواطنين|حاملي\s+جنسيه\s+فقط",
    re.IGNORECASE,
)
_SCOPE_RESIDENCE_RE = re.compile(
    r"\b(?:residence\s+only|residents?\s+only|residency\s+only|by\s+residence|"
    r"living\s+in|residing\s+in|must\s+reside|currently\s+residing|"
    r"legal\s+residents?|permanent\s+residents?)\b"
    r"|للاقامه\s+فقط|اقامه\s+فقط|الاقامه\s+فقط|حسب\s+الاقامه|"
    r"للمقيمين\s+فقط|مقيمين\s+فقط|للمقيمين",
    re.IGNORECASE,
)

_DEGREE_FALSE_RE = re.compile(
    r"^(?:no|false|لا)$"
    r"|\b(?:not\s+required|no\s+completed\s+degree|final[- ]year|graduating|"
    r"expected\s+to\s+graduate|before\s+graduation|prior\s+to\s+graduation|"
    r"currently\s+enrolled|in\s+progress|not\s+yet\s+graduated|"
    r"can\s+apply\s+before|without\s+completed\s+degree)\b"
    r"|لا\s+يشترط|غير\s+مطلوب|غير\s+مشترط|لا\s+يلزم|السنه\s+الاخيره|"
    r"متوقع\s+تخرج|قيد\s+الدراسه|قبل\s+التخرج",
    re.IGNORECASE,
)
_DEGREE_TRUE_RE = re.compile(
    r"^(?:yes|true|نعم)$"
    r"|\b(?:must\s+have\s+completed|must\s+hold|must\s+possess|completed\s+degree|"
    r"degree\s+completed|already\s+graduated|graduated|degree\s+required|"
    r"must\s+be\s+completed|holding\s+a|required)\b"
    r"|بدرجه\s+مكتمله|درجه\s+مكتمله|شهاده\s+مكتمله|مؤهل\s+مكتمل|"
    r"حاصل\s+على|متخرج|مطلوب|يشترط",
    re.IGNORECASE,
)

_EXP_NONE_RE = re.compile(
    r"\b(?:no\s+experience|none|fresh\s+graduate|no\s+prior\s+experience)\b"
    r"|لا\s+يشترط\s+خبره|بدون\s+خبره|حديث\s+التخرج",
    re.IGNORECASE,
)
_EXP_NEGATIVE_RE = re.compile(
    r"(?<![a-zA-Z0-9])-\d+(?:\.\d+)?\s*(?:years?|yrs?|months?|mos?|سن|عام|شهر|اشهر|شهور)",
    re.IGNORECASE,
)
_EXP_RANGE_RE = re.compile(
    r"(?P<min>\d+(?:\.\d+)?)\s*(?:\s+(?:to|الى|حتى)\s+|\s*[-–—]\s*)(?P<max>\d+(?:\.\d+)?)\s*(?P<unit>years?|yrs?|months?|mos?|سنوات|سنه|عاما|عام|اشهر|شهور|شهر)",
    re.IGNORECASE,
)
_EXP_YEARS_NUM_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*(?:years?|yrs?|سنوات|سنه|عاما|عامين?|عام|اعوام)",
    re.IGNORECASE,
)
_EXP_MONTHS_NUM_RE = re.compile(
    r"(?P<num>\d+(?:\.\d+)?)\s*(?:months?|mos?|شهور|اشهر|شهرا|شهرين?|شهر)",
    re.IGNORECASE,
)
_EXP_YEAR_DUAL_RE = re.compile(
    r"\b(?:سنتين|سنتان|عامين|عامان|two\s+years)\b", re.IGNORECASE
)
_EXP_YEAR_SINGLE_RE = re.compile(
    r"\b(?:سنه\s+واحده|عام\s+واحد|one\s+year|a\s+year)\b", re.IGNORECASE
)
_EXP_MONTH_DUAL_RE = re.compile(r"\b(?:شهرين|شهران|two\s+months)\b", re.IGNORECASE)
_EXP_MONTH_SINGLE_RE = re.compile(
    r"\b(?:شهر\s+واحد|one\s+month|a\s+month)\b", re.IGNORECASE
)
_EXP_YEAR_WORDS = {"three": 3, "four": 4, "five": 5}
_EXP_YEAR_WORD_RE = re.compile(r"\b(?P<word>three|four|five)\s+years?\b", re.IGNORECASE)
_EXP_MONTH_WORDS = {"three": 3, "six": 6, "nine": 9}
_EXP_MONTH_WORD_RE = re.compile(
    r"\b(?P<word>three|six|nine)\s+months?\b", re.IGNORECASE
)

_FUNDING_NEGATED_FULL_RE = re.compile(
    r"\bnot\s+fully\s+funded\b|ليس\s+ممول[ا]?\s+بالكامل|غير\s+ممول[هة]?\s+بالكامل",
    re.IGNORECASE,
)
_FUNDING_TYPE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "SELF_FUNDED",
        re.compile(
            r"\b(?:self[- ]?funded|self[- ]?financing|unfunded|no\s+funding|student\s+pays|own\s+expense)\b"
            r"|تمويل\s+ذاتي|نفقه\s+خاصه|على\s+حساب\s+الطالب|غير\s+ممول[هة]?|بدون\s+تمويل",
            re.IGNORECASE,
        ),
    ),
    (
        "TUITION_ONLY",
        re.compile(
            r"\b(?:tuition[- ]?only|tuition\s+(?:fee\s+)?waiver\s+only|fees?\s+only)\b"
            r"|رسوم\s+دراسيه\s+فقط|اعفاء\s+من\s+الرسوم\s+فقط|تغطيه\s+الرسوم\s+فقط|الرسوم\s+فقط",
            re.IGNORECASE,
        ),
    ),
    (
        "PARTIAL",
        re.compile(
            r"\b(?:partial(?:ly)?(?:\s+funded|\s+funding|\s+scholarship)?)\b"
            r"|تمويل\s+جزئي|منحه\s+جزئيه|ممول[هة]?\s+جزئي[ا]?|جزئي",
            re.IGNORECASE,
        ),
    ),
    (
        "FULL",
        re.compile(
            r"\b(?:fully\s+funded|full\s+funding|full\s+scholarship|all\s+expenses|100%\s+funded|full)\b"
            r"|تمويل\s+كامل|منحه\s+كامله|ممول[هة]?\s+بالكامل|كامل[هة]?",
            re.IGNORECASE,
        ),
    ),
)

_BENEFIT_NEGATION_SPLIT_KEEP_RE = re.compile(
    r"[.;,\n،؛()]+|\s+(?:but|however|ولكن|لكن)\s+|\s+(?=(?:except|excluding|without|باستثناء|عدا|بدون)\b)",
    re.IGNORECASE,
)
_BENEFIT_NEGATION_RE = re.compile(
    r"\b(?:not|no|never|without|except|excluding|excluded|excludes|"
    r"does\s+not|doesn't|do\s+not|don't|will\s+not|won't|"
    r"non[- ]covered|not\s+covered|not\s+included|not\s+provided)\b"
    r"|لا\s+يشمل|لا\s+تشمل|لا\s+يغطي|لا\s+تغطي|لا\s+يتضمن|لا\s+تتضمن|"
    r"غير\s+مشمول|غير\s+شامل|غير\s+مغطى|بدون|باستثناء|عدا|ليس\s+مشمول[ا]?|ليست\s+مشمول[هة]?",
    re.IGNORECASE,
)
_BENEFIT_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "TUITION",
        re.compile(
            r"\b(?:tuition|study\s+fees?|academic\s+fees?|course\s+fees?|university\s+fees?|registration\s+fees?)\b"
            r"|رسوم\s+دراسيه|الرسوم\s+الدراسيه|الاقساط\s+الدراسيه|اعفاء\s+من\s+الرسوم|الرسوم\s+الجامعيه|الرسوم",
            re.IGNORECASE,
        ),
    ),
    (
        "HOUSING",
        re.compile(
            r"\b(?:housing|accommodation|dormitor(?:y|ies)|dorm|lodging|residence\s+halls?)\b"
            r"|سكن\s+جامعي|بدل\s+سكن|السكن|سكن|مبيت",
            re.IGNORECASE,
        ),
    ),
    (
        "TRAVEL",
        re.compile(
            r"\b(?:travel|flights?|airfare|air\s+tickets?|round[- ]trip|tickets?|transportation|relocation)\b"
            r"|تذاكر\s+سفر|تذكره\s+طيران|تذاكر|تذكره|بدل\s+سفر|طيران|سفر|مواصلات",
            re.IGNORECASE,
        ),
    ),
    (
        "STIPEND",
        re.compile(
            r"\b(?:stipend|allowance|living\s+expenses?|living\s+costs?|monthly\s+salary|monthly\s+grant|monthly\s+allowance|pocket\s+money|subsistence)\b"
            r"|منحه\s+شهريه|بدل\s+معيشه|معيشه|راتب|مكافاه|مخصص|مصروف",
            re.IGNORECASE,
        ),
    ),
    (
        "HEALTH_INSURANCE",
        re.compile(
            r"\b(?:health\s+insurance|medical\s+insurance|healthcare|health\s+coverage|medical\s+coverage)\b"
            r"|تامين\s+صحي|التامين\s+الصحي|تامين\s+طبي|التامين\s+الطبي|رعايه\s+صحيه",
            re.IGNORECASE,
        ),
    ),
)
_MAX_AGE = 120
_MAX_EXPERIENCE_MONTHS = 32767


class ContentNormalizerService:
    """Pure in-memory Phase 3a normalizer for text, dates, and funding."""

    def normalize(self, assessment: Phase2Assessment) -> NormalizedOpportunityDraft:
        """Normalize validated Phase 2 payload fields into a canonical draft."""
        parsed: dict[str, Any] = assessment.parsed_payload or {}
        diagnostics: list[FieldDiagnostic] = []

        title = self._norm_text_field("title", parsed.get("title"), diagnostics)
        description = self._norm_text_field(
            "description", parsed.get("description"), diagnostics
        )
        eligibility_text = self._norm_text_field(
            "eligibility_text", parsed.get("eligibility_text"), diagnostics
        )
        provider_name = self._norm_text_field(
            "provider_institution_name",
            parsed.get("provider_institution_name"),
            diagnostics,
        )
        opportunity_type = self._norm_text_field(
            "opportunity_type", parsed.get("opportunity_type_raw"), diagnostics
        )

        date_res = self.parse_iso_deadline(parsed.get("deadline_raw"))
        if date_res.status == "unchanged_ambiguous":
            diagnostics.append(
                FieldDiagnostic(
                    field_name="deadline",
                    status="unchanged_ambiguous",
                    message="Deadline could not be parsed as an unambiguous timezone-aware ISO date",
                )
            )

        funding_res = self.parse_funding(
            raw_amount=parsed.get("funding_amount_raw"),
            raw_currency=parsed.get("funding_currency_raw"),
            raw_desc=parsed.get("funding_description"),
        )
        if funding_res.status == "unchanged_ambiguous":
            diagnostics.append(
                FieldDiagnostic(
                    field_name="funding",
                    status="unchanged_ambiguous",
                    message="Funding amount or currency is ambiguous; structured fields left empty",
                )
            )

        app_url: str | None = None
        if (
            assessment.application_url_decision is not None
            and assessment.application_url_decision.is_valid
        ):
            app_url = assessment.application_url_decision.application_url

        raw_source_url = parsed.get("source_url") or assessment.metadata.source_url
        source_url = unicodedata.normalize("NFKC", str(raw_source_url)).strip()

        body_lang = (assessment.metadata.body_language or "").strip().lower()
        title_lang = (assessment.metadata.title_language or "").strip().lower()
        raw_lang = body_lang if body_lang and body_lang != "und" else title_lang
        language_code = raw_lang if raw_lang and raw_lang != "und" else None

        min_gpa_raw, min_gpa_scale, min_gpa_normalized, gpa_is_strict = self.parse_gpa(
            parsed.get("min_gpa_raw"), diagnostics
        )
        parsed_tests = self.parse_tests(parsed.get("required_tests_raw"), diagnostics)
        parsed_languages = self.parse_languages(
            parsed.get("required_languages_raw"), diagnostics
        )
        min_age, max_age = self.parse_age_bounds(
            parsed.get("age_requirement_raw"), diagnostics
        )
        allowed_gender = self.parse_gender(parsed.get("gender_requirement_raw"))
        country_scope_type = self.parse_country_scope(parsed.get("country_scope_raw"))
        requires_completed_degree = self.parse_requires_completed_degree(
            parsed.get("requires_completed_degree_raw")
        )
        min_experience_months = self.parse_experience_months(
            parsed.get("experience_requirement_raw"), diagnostics
        )
        funding_type, benefits = self.parse_funding_type_and_benefits(
            funding_type_raw=parsed.get("funding_type_raw"),
            benefits_raw=parsed.get("benefits_raw"),
            diagnostics=diagnostics,
        )

        return NormalizedOpportunityDraft(
            title=title,
            description=description,
            eligibility_text=eligibility_text,
            application_url=app_url,
            source_url=source_url,
            funding_amount=funding_res.amount,
            funding_currency_code=funding_res.currency_code,
            funding_description=funding_res.description,
            deadline=date_res.normalized_date,
            is_remote=parsed.get("is_remote"),
            provider_institution_name=provider_name,
            opportunity_type=opportunity_type,
            eligible_countries=self._norm_list(parsed.get("eligible_countries")),
            study_locations=self._norm_list(parsed.get("study_locations")),
            education_levels=self._norm_list(parsed.get("education_levels")),
            majors=self._norm_list(parsed.get("majors")),
            special_statuses=self._norm_list(parsed.get("special_statuses")),
            language_code=language_code,
            min_gpa_raw=min_gpa_raw,
            min_gpa_scale=min_gpa_scale,
            min_gpa_normalized=min_gpa_normalized,
            gpa_is_strict=gpa_is_strict,
            min_age=min_age,
            max_age=max_age,
            allowed_gender=allowed_gender,
            country_scope_type=country_scope_type,
            requires_completed_degree=requires_completed_degree,
            min_experience_months=min_experience_months,
            parsed_languages=parsed_languages,
            parsed_tests=parsed_tests,
            funding_type=funding_type,
            benefits=benefits,
            diagnostics=diagnostics,
        )

    def normalize_plain_text(self, value: str | None) -> TextNormalizationResult:
        """Strip HTML/CSS/scripts, unescape entities, apply NFKC, and clean whitespace."""
        if value is None:
            return TextNormalizationResult(
                normalized_text=None, was_modified=False, diagnostics=[]
            )

        diagnostics: list[str] = []
        text = value

        unescaped = html.unescape(text)
        if unescaped != text:
            diagnostics.append("unescaped_entities")
            text = unescaped

        if _HTML_TAG_HINT_RE.search(text):
            text = self._strip_html(text)
            diagnostics.append("stripped_html")

        normalized = unicodedata.normalize("NFKC", text)
        cleaned = self._clean_control_and_whitespace(normalized)
        result_text = cleaned if cleaned else None
        was_modified = result_text != value

        return TextNormalizationResult(
            normalized_text=result_text,
            was_modified=was_modified,
            diagnostics=diagnostics,
        )

    def parse_iso_deadline(self, raw_value: str | None) -> DateNormalizationResult:
        """Parse timezone-aware ISO 8601 date to UTC; reject naive or ambiguous dates."""
        if raw_value is None or not raw_value.strip():
            return DateNormalizationResult(
                normalized_date=None, status="missing", raw_value=raw_value
            )

        cleaned = unicodedata.normalize("NFKC", raw_value).strip()
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            return DateNormalizationResult(
                normalized_date=None,
                status="unchanged_ambiguous",
                raw_value=raw_value,
            )

        if (
            parsed.tzinfo is None
            or parsed.utcoffset() is None
            or parsed.year < _MIN_GREGORIAN_YEAR
        ):
            return DateNormalizationResult(
                normalized_date=None,
                status="unchanged_ambiguous",
                raw_value=raw_value,
            )

        return DateNormalizationResult(
            normalized_date=parsed.astimezone(UTC),
            status="normalized",
            raw_value=raw_value,
        )

    def parse_funding(
        self,
        raw_amount: Decimal | str | None,
        raw_currency: str | None,
        raw_desc: str | None,
    ) -> FundingNormalizationResult:
        """Extract non-negative Decimal amount and ISO 4217 currency when unambiguous."""
        desc_text = self.normalize_plain_text(raw_desc).normalized_text
        has_amount_input = self._has_non_blank(raw_amount)
        has_currency_input = self._has_non_blank(raw_currency)

        if not has_amount_input and not has_currency_input:
            status = "unchanged_ambiguous" if desc_text else "missing"
            return FundingNormalizationResult(
                amount=None,
                currency_code=None,
                description=desc_text,
                status=status,
            )

        amount, inline_currency = self._extract_amount_and_currency(raw_amount)
        currency_code = self._resolve_currency_code(
            raw_currency=raw_currency,
            inline_currency=inline_currency,
            has_valid_amount=amount is not None,
        )

        if amount is None or (has_currency_input and currency_code is None):
            return FundingNormalizationResult(
                amount=None,
                currency_code=None,
                description=desc_text,
                status="unchanged_ambiguous",
            )

        return FundingNormalizationResult(
            amount=amount,
            currency_code=currency_code,
            description=desc_text,
            status="normalized",
        )

    def parse_gpa(
        self,
        raw_value: str | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> tuple[Decimal | None, str | None, Decimal | None, bool]:
        """Parse min_gpa_raw into (raw, scale, normalized_0_100, is_strict)."""
        text = self._normalize_numeric_text(raw_value)
        if not text:
            return None, None, None, True

        match_text = self._fold_arabic_text(text)
        explicit_matches = list(_GPA_EXPLICIT_SCALE_RE.finditer(match_text))
        on_scale_matches = list(_GPA_ON_SCALE_RE.finditer(match_text))
        percent_matches = list(_GPA_PERCENT_RE.finditer(match_text))

        all_candidates: list[tuple[str, str | None]] = []
        for m in explicit_matches:
            all_candidates.append(
                (m.group("val"), self._scale_token_to_enum(m.group("scale")))
            )
        for m in on_scale_matches:
            all_candidates.append(
                (m.group("val"), self._scale_token_to_enum(m.group("scale")))
            )
        for m in percent_matches:
            all_candidates.append((m.group("val"), "OUT_OF_100"))

        if not all_candidates:
            self._append_ambiguous(
                diagnostics,
                "min_gpa",
                "GPA requirement lacks an explicit supported scale (4, 5, or 100%)",
            )
            return None, None, None, True

        if len(all_candidates) > 1:
            self._append_ambiguous(
                diagnostics,
                "min_gpa",
                "Multiple GPA expressions found in min_gpa_raw; left empty",
            )
            return None, None, None, True

        # Reject unsupported slash denominators (e.g. 3.5/7) even if percent didn't match.
        for other in _GPA_UNSUPPORTED_SCALE_RE.finditer(match_text):
            if self._scale_token_to_enum(other.group("scale")) is None:
                self._append_ambiguous(
                    diagnostics,
                    "min_gpa",
                    "GPA requirement uses an unsupported scale",
                )
                return None, None, None, True

        raw_num, scale = all_candidates[0]
        if scale is None:
            self._append_ambiguous(
                diagnostics,
                "min_gpa",
                "GPA requirement uses an unsupported scale",
            )
            return None, None, None, True
        try:
            value = Decimal(raw_num)
        except InvalidOperation:
            self._append_ambiguous(
                diagnostics,
                "min_gpa",
                "GPA numeric value could not be parsed",
            )
            return None, None, None, True

        scale_max = _GPA_SCALE_MAX[scale]
        if not value.is_finite() or value < Decimal("0") or value > scale_max:
            self._append_ambiguous(
                diagnostics,
                "min_gpa",
                f"GPA value is out of bounds for scale {scale}",
            )
            return None, None, None, True

        quantized_raw = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        normalized = ((value / scale_max) * Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        is_strict = not bool(_GPA_SOFT_RE.search(match_text))
        return quantized_raw, scale, normalized, is_strict

    def parse_tests(
        self,
        raw_items: list[str] | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> list[ParsedTestRequirement]:
        """Parse required_tests_raw items into intermediate requirements with OR groups."""
        if not raw_items:
            return []

        results: list[ParsedTestRequirement] = []
        next_alt_group = 1

        for raw_item in raw_items:
            text = self._normalize_numeric_text(raw_item)
            if not text:
                continue

            folded = self._fold_arabic_text(text)
            if _TEST_WAIVED_RE.search(folded):
                continue

            is_mandatory = not bool(_TEST_OPTIONAL_RE.search(folded))
            parts = self._split_test_alternatives(text)
            is_or_group = len(parts) > 1
            group_id = next_alt_group if is_or_group else 0
            parsed_in_entry = 0

            for part in parts:
                parsed = self._parse_single_test_clause(part, group_id, is_mandatory)
                if parsed is not None:
                    results.append(parsed)
                    parsed_in_entry += 1
                else:
                    self._append_ambiguous(
                        diagnostics,
                        "required_tests",
                        f"Could not parse test name and score from '{part}'",
                    )

            if is_or_group and parsed_in_entry > 0:
                next_alt_group += 1

        return results

    def parse_languages(
        self,
        raw_items: list[str] | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> list[ParsedLanguageRequirement]:
        """Parse required_languages_raw items into (raw_language, raw_proficiency_level, is_mandatory)."""
        if not raw_items:
            return []

        results: list[ParsedLanguageRequirement] = []
        for raw_item in raw_items:
            cleaned = self.normalize_plain_text(raw_item).normalized_text
            if not cleaned:
                continue

            folded = self._fold_arabic_text(cleaned)
            if _LANG_WAIVED_RE.search(folded):
                continue

            is_mandatory = not bool(_LANG_OPTIONAL_RE.search(folded))
            parsed = self._parse_single_language_item(cleaned, is_mandatory)
            if parsed is not None:
                results.append(parsed)
            else:
                self._append_ambiguous(
                    diagnostics,
                    "required_languages",
                    f"Could not parse language requirement from '{cleaned}'",
                )

        return results

    def parse_age_bounds(
        self,
        raw_value: str | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> tuple[int | None, int | None]:
        """Parse age_requirement_raw into validated (min_age, max_age) within [0, 120]."""
        text = self._normalize_numeric_text(raw_value)
        if not text:
            return None, None

        folded = self._fold_arabic_text(text)
        if _AGE_NO_LIMIT_RE.search(folded):
            return None, None

        min_age: int | None = None
        max_age: int | None = None

        range_match = _AGE_RANGE_RE.search(folded)
        if range_match is not None:
            min_age = int(range_match.group("min"))
            max_age = int(range_match.group("max"))
        else:
            min_match = _AGE_MIN_RE.search(folded)
            max_match = _AGE_MAX_RE.search(folded)
            if min_match is not None:
                min_age = int(min_match.group("min_pre") or min_match.group("min_post"))
            if max_match is not None:
                max_age = int(max_match.group("max_pre") or max_match.group("max_post"))

        if min_age is None and max_age is None:
            self._append_ambiguous(
                diagnostics,
                "age_bounds",
                "Age requirement could not be parsed into explicit bounds",
            )
            return None, None

        if (min_age is not None and not (0 <= min_age <= _MAX_AGE)) or (
            max_age is not None and not (0 <= max_age <= _MAX_AGE)
        ):
            self._append_ambiguous(
                diagnostics,
                "age_bounds",
                "Age requirement bound is outside valid [0, 120] range",
            )
            return None, None

        if min_age is not None and max_age is not None and max_age < min_age:
            self._append_ambiguous(
                diagnostics,
                "age_bounds",
                "Age requirement max_age is less than min_age",
            )
            return None, None

        return min_age, max_age

    def parse_gender(self, raw_value: str | None) -> str | None:
        """Return 'MALE' or 'FEMALE' only on explicit single-gender restrictions."""
        cleaned = self.normalize_plain_text(raw_value).normalized_text
        if not cleaned:
            return None

        folded = self._fold_arabic_text(cleaned)
        if _GENDER_INCLUSIVE_RE.search(folded):
            return None

        is_female = bool(_GENDER_FEMALE_ONLY_RE.search(folded))
        is_male = bool(_GENDER_MALE_ONLY_RE.search(folded))
        if is_female and not is_male:
            return "FEMALE"
        if is_male and not is_female:
            return "MALE"
        return None

    def parse_country_scope(self, raw_value: str | None) -> str:
        """Map country_scope_raw to NATIONALITY_ONLY, RESIDENCE_ONLY, or EITHER."""
        cleaned = self.normalize_plain_text(raw_value).normalized_text
        if not cleaned:
            return "EITHER"

        folded = self._fold_arabic_text(cleaned)
        if _SCOPE_EITHER_RE.search(folded):
            return "EITHER"

        is_nationality = bool(_SCOPE_NATIONALITY_RE.search(folded))
        is_residence = bool(_SCOPE_RESIDENCE_RE.search(folded))
        if is_nationality and not is_residence:
            return "NATIONALITY_ONLY"
        if is_residence and not is_nationality:
            return "RESIDENCE_ONLY"
        return "EITHER"

    def parse_requires_completed_degree(self, raw_value: str | None) -> bool | None:
        """Map requires_completed_degree_raw to True, False, or None."""
        cleaned = self.normalize_plain_text(raw_value).normalized_text
        if not cleaned:
            return None

        folded = self._fold_arabic_text(cleaned)
        if _DEGREE_FALSE_RE.search(folded):
            return False
        if _DEGREE_TRUE_RE.search(folded):
            return True
        return None

    def parse_experience_months(
        self,
        raw_value: str | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> int | None:
        """Convert experience_requirement_raw into non-negative months."""
        text = self._normalize_numeric_text(raw_value)
        if not text:
            return None

        folded = self._fold_arabic_text(text)
        if _EXP_NEGATIVE_RE.search(folded):
            self._append_ambiguous(
                diagnostics,
                "min_experience_months",
                "Experience requirement contains a negative duration",
            )
            return None

        if _EXP_NONE_RE.search(folded):
            return 0

        range_match = _EXP_RANGE_RE.search(folded)
        total_dec: Decimal | None
        if range_match is not None:
            low = Decimal(range_match.group("min"))
            high = Decimal(range_match.group("max"))
            if low > high:
                self._append_ambiguous(
                    diagnostics,
                    "min_experience_months",
                    "Experience range minimum exceeds maximum",
                )
                return None
            unit = range_match.group("unit").lower()
            is_year = unit.startswith(("year", "yr", "سن", "عام"))
            total_dec = low * Decimal("12") if is_year else low
        else:
            total_dec = self._sum_experience_components(folded)
            if total_dec is None:
                self._append_ambiguous(
                    diagnostics,
                    "min_experience_months",
                    "Experience requirement could not be parsed into months",
                )
                return None

        months = int(total_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if months < 0 or months > _MAX_EXPERIENCE_MONTHS:
            self._append_ambiguous(
                diagnostics,
                "min_experience_months",
                "Experience duration is outside valid SMALLINT range",
            )
            return None
        return months

    def parse_funding_type_and_benefits(
        self,
        funding_type_raw: str | None,
        benefits_raw: list[str] | None,
        diagnostics: list[FieldDiagnostic] | None = None,
    ) -> tuple[str | None, list[str]]:
        """Map funding_type_raw to FundingType enum and benefits_raw to sorted canonical tokens."""
        funding_type = self._parse_funding_type(funding_type_raw, diagnostics)
        benefits = self._parse_benefits(benefits_raw)
        return funding_type, benefits

    def _parse_funding_type(
        self,
        funding_type_raw: str | None,
        diagnostics: list[FieldDiagnostic] | None,
    ) -> str | None:
        cleaned = self.normalize_plain_text(funding_type_raw).normalized_text
        if not cleaned:
            return None

        folded = self._fold_arabic_text(cleaned)
        if _FUNDING_NEGATED_FULL_RE.search(folded):
            self._append_ambiguous(
                diagnostics,
                "funding_type",
                "Negated full-funding phrase is ambiguous",
            )
            return None

        for enum_value, pattern in _FUNDING_TYPE_PATTERNS:
            if pattern.search(folded):
                return enum_value

        self._append_ambiguous(
            diagnostics,
            "funding_type",
            "Funding type could not be mapped to a canonical FundingType value",
        )
        return None

    def _parse_benefits(self, benefits_raw: list[str] | None) -> list[str]:
        if not benefits_raw:
            return []

        tokens: set[str] = set()
        for raw_item in benefits_raw:
            cleaned = self.normalize_plain_text(raw_item).normalized_text
            if not cleaned:
                continue
            folded = self._fold_arabic_text(cleaned)
            for clause in _BENEFIT_NEGATION_SPLIT_KEEP_RE.split(folded):
                clause = clause.strip()
                if not clause:
                    continue
                if _BENEFIT_NEGATION_RE.search(clause):
                    continue
                for token, pattern in _BENEFIT_TOKEN_PATTERNS:
                    if pattern.search(clause):
                        tokens.add(token)

        return sorted(tokens)

    @staticmethod
    def _sum_experience_components(folded: str) -> Decimal | None:
        total = Decimal("0")
        matched_any = False

        for m in _EXP_YEARS_NUM_RE.finditer(folded):
            total += Decimal(m.group("num")) * Decimal("12")
            matched_any = True
        for m in _EXP_MONTHS_NUM_RE.finditer(folded):
            total += Decimal(m.group("num"))
            matched_any = True
        if _EXP_YEAR_DUAL_RE.search(folded):
            total += Decimal("24")
            matched_any = True
        if _EXP_YEAR_SINGLE_RE.search(folded):
            total += Decimal("12")
            matched_any = True
        if _EXP_MONTH_DUAL_RE.search(folded):
            total += Decimal("2")
            matched_any = True
        if _EXP_MONTH_SINGLE_RE.search(folded):
            total += Decimal("1")
            matched_any = True
        for m in _EXP_YEAR_WORD_RE.finditer(folded):
            total += Decimal(_EXP_YEAR_WORDS[m.group("word").lower()] * 12)
            matched_any = True
        for m in _EXP_MONTH_WORD_RE.finditer(folded):
            total += Decimal(_EXP_MONTH_WORDS[m.group("word").lower()])
            matched_any = True

        return total if matched_any else None

    @staticmethod
    def _split_test_alternatives(text: str) -> list[str]:
        parts: list[str] = []
        for chunk in _TEST_OR_SPLIT_RE.split(text):
            chunk = chunk.strip()
            if not chunk:
                continue
            slash_pieces = [
                piece.strip() for piece in chunk.split("/") if piece.strip()
            ]
            if len(slash_pieces) > 1 and all(
                any(ch.isalpha() for ch in piece) for piece in slash_pieces
            ):
                parts.extend(slash_pieces)
            else:
                parts.append(chunk)
        return parts

    def _parse_single_test_clause(
        self,
        clause: str,
        alternative_group: int,
        is_mandatory: bool,
    ) -> ParsedTestRequirement | None:
        cleaned = _TEST_PAREN_TAG_RE.sub(" ", clause)
        cleaned = _HORIZONTAL_WS_RE.sub(" ", cleaned).strip(" ,;.")
        cleaned = _TEST_PREFIX_BOILERPLATE_RE.sub("", cleaned).strip()
        cleaned = _TEST_SUFFIX_BOILERPLATE_RE.sub("", cleaned).strip()

        match = _TEST_NAME_SCORE_RE.match(cleaned)
        if match is None:
            match = _TEST_SCORE_NAME_RE.match(cleaned)
        if match is None:
            return None

        raw_name = _TEST_INLINE_QUALIFIER_RE.sub(" ", match.group("name"))
        raw_name = _HORIZONTAL_WS_RE.sub(" ", raw_name).strip(" :-–—(),;.")
        if not raw_name or not any(ch.isalpha() for ch in raw_name):
            return None

        try:
            score = Decimal(match.group("score"))
        except InvalidOperation:
            return None
        if not score.is_finite():
            return None

        return ParsedTestRequirement(
            raw_test_name=raw_name,
            min_score=score,
            alternative_group=alternative_group,
            is_mandatory=is_mandatory,
        )

    def _parse_single_language_item(
        self,
        cleaned: str,
        is_mandatory: bool,
    ) -> ParsedLanguageRequirement | None:
        lang_part: str
        level_part: str | None = None

        paren_match = _LANG_PAREN_RE.match(cleaned)
        delim_match = _LANG_DELIM_RE.match(cleaned) if paren_match is None else None
        if paren_match is not None:
            lang_part = paren_match.group("lang")
            level_part = paren_match.group("level")
        elif delim_match is not None:
            lang_part = delim_match.group("lang")
            level_part = delim_match.group("level")
        else:
            stripped = _HORIZONTAL_WS_RE.sub(
                " ", _LANG_BOILERPLATE_RE.sub(" ", cleaned)
            ).strip(" ,;.-–—()")
            folded_stripped = self._fold_arabic_text(stripped)
            trailing_match = _TRAILING_PROFICIENCY_RE.match(folded_stripped)
            if trailing_match is not None:
                split_idx = trailing_match.start("level")
                lang_part = stripped[:split_idx]
                level_part = stripped[split_idx:]
            else:
                lang_part = stripped
                level_part = None

        raw_lang = self._clean_language_token(lang_part)
        if raw_lang.startswith("اللغة "):
            raw_lang = raw_lang.removeprefix("اللغة ").strip()
        if not raw_lang:
            return None

        raw_level = self._clean_language_token(level_part) if level_part else None
        return ParsedLanguageRequirement(
            raw_language=raw_lang,
            raw_proficiency_level=raw_level or None,
            is_mandatory=is_mandatory,
        )

    @staticmethod
    def _clean_language_token(value: str) -> str:
        cleaned = _LANG_BOILERPLATE_RE.sub(" ", value)
        return _HORIZONTAL_WS_RE.sub(" ", cleaned).strip(" ,;.-–—()")

    def _normalize_numeric_text(self, value: str | None) -> str | None:
        plain = self.normalize_plain_text(value).normalized_text
        if not plain:
            return None
        return plain.translate(_DIGIT_TRANS).strip()

    @staticmethod
    def _fold_arabic_text(text: str) -> str:
        lowered = text.lower()
        lowered = _ARABIC_DIACRITICS_RE.sub("", lowered)
        lowered = _ALEF_RE.sub("ا", lowered)
        return lowered.replace("ة", "ه")

    @staticmethod
    def _scale_token_to_enum(token: str) -> str | None:
        try:
            scale_val = Decimal(token)
        except InvalidOperation:
            return None
        if scale_val == Decimal("4"):
            return "OUT_OF_4"
        if scale_val == Decimal("5"):
            return "OUT_OF_5"
        if scale_val == Decimal("100"):
            return "OUT_OF_100"
        return None

    @staticmethod
    def _append_ambiguous(
        diagnostics: list[FieldDiagnostic] | None,
        field_name: str,
        message: str,
    ) -> None:
        if diagnostics is not None:
            diagnostics.append(
                FieldDiagnostic(
                    field_name=field_name,
                    status="unchanged_ambiguous",
                    message=message,
                )
            )

    def _norm_text_field(
        self,
        field_name: str,
        raw_value: str | None,
        diagnostics: list[FieldDiagnostic],
    ) -> str | None:
        result = self.normalize_plain_text(raw_value)
        if result.was_modified and result.diagnostics:
            diagnostics.append(
                FieldDiagnostic(
                    field_name=field_name,
                    status="normalized",
                    message=", ".join(result.diagnostics),
                )
            )
        return result.normalized_text

    def _norm_list(self, items: list[str] | None) -> list[str]:
        if not items:
            return []
        cleaned_items: list[str] = []
        for item in items:
            norm = self.normalize_plain_text(item).normalized_text
            if norm:
                cleaned_items.append(norm)
        return cleaned_items

    @staticmethod
    def _strip_html(raw_html: str) -> str:
        # Strip NUL bytes before lxml parsing so lxml does not replace them with U+FFFD.
        sanitized = raw_html.replace("\x00", "")
        try:
            soup = BeautifulSoup(sanitized, "lxml")
        except FeatureNotFound:
            soup = BeautifulSoup(sanitized, "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        return soup.get_text(separator=" ")

    @staticmethod
    def _clean_control_and_whitespace(text: str) -> str:
        unified = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
        filtered = "".join(
            ch for ch in unified if ch == "\n" or unicodedata.category(ch) != "Cc"
        )
        lines = [
            _HORIZONTAL_WS_RE.sub(" ", line).strip() for line in filtered.split("\n")
        ]
        joined = "\n".join(line for line in lines if line)
        return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()

    @staticmethod
    def _has_non_blank(value: Decimal | str | None) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        return True

    def _extract_amount_and_currency(
        self, raw_amount: Decimal | str | None
    ) -> tuple[Decimal | None, str | None]:
        if raw_amount is None:
            return None, None
        if isinstance(raw_amount, Decimal):
            return self._quantize_non_negative(raw_amount), None

        cleaned = (
            unicodedata.normalize("NFKC", raw_amount).translate(_DIGIT_TRANS).strip()
        )
        if not cleaned:
            return None, None

        if _NUMERIC_TOKEN_RE.match(cleaned):
            return self._parse_decimal_str(cleaned), None

        match = _AMOUNT_WITH_PREFIX_RE.match(cleaned) or _AMOUNT_WITH_SUFFIX_RE.match(
            cleaned
        )
        if not match:
            return None, None

        amount = self._parse_decimal_str(match.group("num"))
        if amount is None:
            return None, None
        inline_cur = self._normalize_currency_token(
            match.group("cur"), allow_symbol=True
        )
        return amount, inline_cur

    @staticmethod
    def _parse_decimal_str(raw_num: str) -> Decimal | None:
        try:
            value = Decimal(raw_num.replace(",", ""))
        except InvalidOperation:
            return None
        return ContentNormalizerService._quantize_non_negative(value)

    @staticmethod
    def _quantize_non_negative(value: Decimal) -> Decimal | None:
        max_funding = Decimal("9999999999999999.99")
        if not value.is_finite() or value < Decimal("0") or value > max_funding:
            return None
        try:
            return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None

    def _resolve_currency_code(
        self,
        raw_currency: str | None,
        inline_currency: str | None,
        has_valid_amount: bool,
    ) -> str | None:
        if raw_currency is not None and raw_currency.strip():
            explicit = self._normalize_currency_token(
                raw_currency, allow_symbol=has_valid_amount
            )
            if explicit is None:
                return None
            if inline_currency is not None and explicit != inline_currency:
                return None
            return explicit
        return inline_currency

    @staticmethod
    def _normalize_currency_token(token: str, allow_symbol: bool) -> str | None:
        cleaned = unicodedata.normalize("NFKC", token).strip()
        if allow_symbol and cleaned in _SYMBOL_TO_ISO:
            return _SYMBOL_TO_ISO[cleaned]
        upper = cleaned.upper()
        if len(upper) == 3 and upper in _ISO_4217_CODES:
            return upper
        return None
