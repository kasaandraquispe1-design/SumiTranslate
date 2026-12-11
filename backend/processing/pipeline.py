"""Core Sumire translation pipeline.

Protect -> count -> translate -> validate markers -> restore -> validate final.
The LLM never receives original protected content.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from backend.core.languages import language_name
from backend.protection.math_protector import list_markers, protect_text, restore_markers
from backend.processing.word_counter import count_words
from backend.validation.validator import validate, validate_markers

TranslateFn = Callable[[str], str]

# These LaTeX commands format natural-language text. Protect the command,
# but leave its braced content visible to the translator.
_TEXT_COMMAND_RE = re.compile(
    r"\\(textbf|textit|textnormal|textrm|textsf|emph|underline|text|mbox)\*?(?![A-Za-z])"
)
_SENTINEL_OPEN = "\ue000"
_SENTINEL_CLOSE = "\ue001"


def _alpha_index(value: int) -> str:
    """Return a letters-only marker suffix (A..Z, AA..) that cannot be parsed as math."""
    result = ""
    while value:
        value, remainder = divmod(value - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _latex_marker_sequence(text: str) -> list[str]:
    return re.findall(r"\[\[LATEXCOMMAND[A-Z]+\]\]", text)


def _is_usable_review(source: str, reviewed: object) -> bool:
    """Accept a review only when all structural and LaTeX markers survive."""
    if not isinstance(reviewed, str) or not reviewed.strip():
        return False
    return (
        validate_markers(source, reviewed)["passed"]
        and _latex_marker_sequence(source) == _latex_marker_sequence(reviewed)
    )


def _prepare_latex_text_commands(text: str) -> tuple[str, str, dict[str, str]]:
    """Expose text inside selected LaTeX formatting commands for translation.

    Returns:
      - text sent through the protector/LLM, with command markers;
      - equivalent validation source, with non-linguistic private-use sentinels;
      - marker -> original LaTeX command mapping.
    """
    commands: dict[str, str] = {}
    validation_text = text

    def replace_command(match: re.Match[str]) -> str:
        marker = f"[[LATEXCOMMAND{_alpha_index(len(commands) + 1)}]]"
        commands[marker] = match.group(0)
        return marker

    llm_source = _TEXT_COMMAND_RE.sub(replace_command, text)

    for index, (marker, command) in enumerate(commands.items(), start=1):
        sentinel = f"{_SENTINEL_OPEN}{index:03d}{_SENTINEL_CLOSE}"
        validation_text = validation_text.replace(command, sentinel, 1)

    return llm_source, validation_text, commands


def _commands_as_sentinels(text: str, commands: dict[str, str]) -> str:
    """Replace temporary LaTeX command markers before final structural checks."""
    result = text
    for index, marker in enumerate(commands, start=1):
        sentinel = f"{_SENTINEL_OPEN}{index:03d}{_SENTINEL_CLOSE}"
        result = result.replace(marker, sentinel)
    return result


def _restore_latex_commands(text: str, commands: dict[str, str]) -> str:
    """Restore original LaTeX formatting commands after validation."""
    result = text
    for index, (marker, command) in enumerate(commands.items(), start=1):
        sentinel = f"{_SENTINEL_OPEN}{index:03d}{_SENTINEL_CLOSE}"
        result = result.replace(sentinel, command)
    return result


def build_translator_prompt(
    source_lang: str,
    target_lang: str,
    protected_text: str,
    marker_list: list[dict[str, str]],
) -> str:
    marker_doc = (
        "\n".join(f"{item['marker']} (tipo: {item['type']})" for item in marker_list)
        if marker_list
        else "(ninguno)"
    )
    return f"""You are a professional academic and scientific translator. Translate the following text from {language_name(source_lang)} to {language_name(target_lang)}.

STRICT RULES:
1. Translate ONLY natural language. Do NOT translate, rephrase, reorder, or explain any protected marker.
2. Every marker such as [[MATH_001]], [[NUMBER_002]], [[TABLE_003]], [[CODE_004]], [[URL_005]], [[CITE_006]] or [[LATEXCOMMANDA]] MUST be copied exactly.
3. Markers are structural tokens. The complete marker sequence MUST remain identical: no marker may be removed, duplicated, renamed or reordered.
4. Never modify protected numbers, mathematical notation, formulas, code, URLs, citations or table delimiters.
5. LaTeX formatting commands may appear as markers immediately before braces. Translate the natural-language content inside those braces, while preserving the braces and command markers.
6. Do NOT add notes, explanations, prefaces, or commentary. Output ONLY the translated text.
7. Preserve line breaks and paragraph boundaries whenever possible.
8. Translate every natural-language heading, label, sentence, clause and explanatory phrase between markers.
9. If a phrase is already in the target language, keep it as written; do not translate it again or paraphrase it.

Protected markers present in the text:
{marker_doc}

TEXT TO TRANSLATE:
<<<SUMIRE_TEXT>>>
{protected_text}
<<<END_SUMIRE_TEXT>>>

Output ONLY the complete translated text, nothing else."""


def build_translation_review_prompt(
    source_lang: str,
    target_lang: str,
    protected_source: str,
    first_translation: str,
    marker_list: list[dict[str, str]],
) -> str:
    """Ask Gemini to review completeness and repair omissions in a draft."""
    marker_doc = (
        "\n".join(f"{item['marker']} (type: {item['type']})" for item in marker_list)
        if marker_list
        else "(none)"
    )
    return f"""You are a meticulous academic translation editor.
The source language is {language_name(source_lang)} and the target language is {language_name(target_lang)}.

Review the draft translation against the complete source text. The previous draft may be incomplete:
- Compare the source and draft from beginning to end, in order.
- Check every sentence, clause, paragraph, heading, exercise label and explanatory phrase.
- Translate any natural-language text that was omitted or left in the source language.
- Preserve passages already written in the target language; do not paraphrase or unnecessarily edit them.
- Translate natural-language content inside LaTeX text-formatting braces; preserve the command marker and braces.
- Preserve the full meaning and do not summarize, shorten, skip or add content.
- Keep the same paragraph and line structure whenever possible.
- Copy every protected marker exactly, in the same order and number.
- Never translate or alter markers, formulas, variables, numbers, code, URLs, citations or table delimiters.
- Do not add notes or explain your changes.
- Return the COMPLETE corrected translation only.

Protected markers:
{marker_doc}

COMPLETE SOURCE (protected content is represented only by markers):
<<<SUMIRE_SOURCE>>>
{protected_source}
<<<END_SUMIRE_SOURCE>>>

PREVIOUS TRANSLATION TO REVIEW:
<<<SUMIRE_DRAFT>>>
{first_translation}
<<<END_SUMIRE_DRAFT>>>

Return the complete corrected translation only."""


def _translation_segments(text: str, max_chars: int = 1800) -> list[str]:
    """Keep blank-line-separated paragraphs/exercises in independent requests.

    Long paragraphs are split at sentence boundaries. Whitespace separators
    are retained as standalone segments so reconstruction is byte-for-byte
    faithful apart from translated natural-language text.
    """
    if not text:
        return []

    blocks = re.split(r"(\n[ \t]*\n+)", text)
    segments: list[str] = []
    for block in blocks:
        if not block:
            continue
        if not block.strip():
            segments.append(block)
            continue
        if len(block) <= max_chars:
            segments.append(block)
            continue

        parts = re.split(r"(?<=[.!?])(\s+)", block)
        units: list[str] = []
        for index in range(0, len(parts), 2):
            unit = parts[index]
            if index + 1 < len(parts):
                unit += parts[index + 1]
            if unit:
                units.append(unit)

        current = ""
        for unit in units:
            if current and len(current) + len(unit) > max_chars:
                segments.append(current)
                current = ""
            if len(unit) <= max_chars:
                current += unit
                continue
            # An unusually long sentence: split at whitespace, never inside
            # a protected marker.
            words = re.split(r"(\s+)", unit)
            for word in words:
                if current and len(current) + len(word) > max_chars:
                    segments.append(current)
                    current = ""
                current += word
        if current:
            segments.append(current)

    return segments


def _translate_and_review_segment(
    *,
    segment: str,
    source_lang: str,
    target_lang: str,
    marker_list: list[dict[str, str]],
    translate_fn: TranslateFn,
) -> str:
    """Translate one independent block, then repair omissions if review works."""
    segment_markers = [
        item for item in marker_list if item["marker"] in segment
    ]
    prompt = build_translator_prompt(
        source_lang, target_lang, segment, segment_markers
    )
    first_draft = translate_fn(prompt)
    if not isinstance(first_draft, str) or not first_draft.strip():
        # Preserve the existing no-empty-output behavior; do not silently
        # concatenate a missing exercise or paragraph.
        raise RuntimeError("Gemini devolvió un segmento vacío.")

    try:
        review_prompt = build_translation_review_prompt(
            source_lang,
            target_lang,
            segment,
            first_draft,
            segment_markers,
        )
        reviewed = translate_fn(review_prompt)
        if _is_usable_review(segment, reviewed):
            return reviewed
    except Exception:
        # A failed review must never discard a usable first draft.
        pass
    return first_draft


def run_pipeline(
    *,
    text: str,
    source_lang: str,
    target_lang: str,
    translate_fn: TranslateFn,
) -> dict:
    """Protect -> translate -> validate markers -> restore -> validate final."""
    llm_source, validation_source, latex_commands = _prepare_latex_text_commands(text)
    protected_text, store, protected_count = protect_text(llm_source)
    counts = count_words(text)
    marker_list = list_markers(store)

    # LaTeX formatting commands are structural markers, but their braced
    # natural-language content remains translatable.
    for marker, command in latex_commands.items():
        marker_list.append({"marker": marker, "type": "latex_command", "original": command})

    # Keep the marker inventory in source order, including temporary LaTeX markers.
    marker_list.sort(key=lambda item: protected_text.find(item["marker"]))

    # Translate each paragraph/exercise independently. This prevents a long
    # mixed-format input from silently losing its final exercises. Blank-line
    # separators are copied directly to preserve the source layout.
    translated_segments: list[str] = []
    for segment in _translation_segments(protected_text):
        if not segment.strip():
            translated_segments.append(segment)
            continue
        translated_segments.append(
            _translate_and_review_segment(
                segment=segment,
                source_lang=source_lang,
                target_lang=target_lang,
                marker_list=marker_list,
                translate_fn=translate_fn,
            )
        )
    llm_result = "".join(translated_segments)

    # Fail closed only for structural marker damage, never for language
    # completeness. This prevents restoration from silently corrupting math.
    marker_validation = validate_markers(protected_text, llm_result)
    latex_markers_valid = (
        _latex_marker_sequence(protected_text) == _latex_marker_sequence(llm_result)
    )
    if not marker_validation["passed"] or not latex_markers_valid:
        return {
            "translated": None,
            "counts": counts,
            "protectedCount": protected_count + len(latex_commands),
            "protectedElements": marker_list,
            "validation": {
                "passed": False,
                "checked": protected_count + len(latex_commands),
                "markerValidation": marker_validation,
                "issues": marker_validation["issues"] + (
                    [] if latex_markers_valid else [{"type": "latex_marker_sequence_changed"}]
                ),
            },
            "error": "Translation blocked: protected markers were modified.",
        }

    restored = restore_markers(llm_result, store)
    restored_for_validation = _commands_as_sentinels(restored, latex_commands)
    protected_for_validation = _commands_as_sentinels(protected_text, latex_commands)
    translated_for_validation = _commands_as_sentinels(llm_result, latex_commands)

    validation = validate(
        validation_source,
        restored_for_validation,
        store,
        protected_source=protected_for_validation,
        translated_protected=translated_for_validation,
    )

    # The original LaTeX command is restored only after structural validation.
    final_translation = _restore_latex_commands(restored_for_validation, latex_commands)

    return {
        "translated": final_translation if validation["passed"] else None,
        "counts": counts,
        "protectedCount": protected_count + len(latex_commands),
        "protectedElements": marker_list,
        "validation": validation,
    }
