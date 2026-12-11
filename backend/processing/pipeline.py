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


def _temporary_marker_sequence(text: str) -> list[str]:
    return re.findall(r"\[\[(?:LATEXCOMMAND|LATEXBRACE|MATHWRAP|EXERCISELABEL|WORDGUARDOPEN|WORDGUARDCLOSE)[A-Z]+\]\]", text)


def _is_usable_review(source: str, reviewed: object) -> bool:
    """Accept a review only when all structural and temporary markers survive."""
    if not isinstance(reviewed, str) or not reviewed.strip():
        return False
    return (
        validate_markers(source, reviewed)["passed"]
        and _temporary_marker_sequence(source) == _temporary_marker_sequence(reviewed)
    )


def _prepare_latex_text_commands(text: str) -> tuple[str, str, dict[str, str]]:
    """Expose words inside LaTeX text commands while protecting surrounding math.

    Math wrappers containing \\text{...} are split into opaque math-chunk
    markers around the visible text command. This is local to pasted-text
    translation and does not change the shared document protector.
    """
    temporary_elements: dict[str, str] = {}

    def add_marker(kind: str, original: str) -> str:
        marker = f"[[{kind}{_alpha_index(len(temporary_elements) + 1)}]]"
        temporary_elements[marker] = original
        return marker

    def matching_text_command_end(source: str, match: re.Match[str]) -> int | None:
        opening = match.end()
        if opening >= len(source) or source[opening] != "{":
            return None
        depth = 0
        for index in range(opening, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    return index + 1
        return None

    def expose_text_inside_math(match: re.Match[str]) -> str:
        wrapper = match.group(0)
        spans: list[tuple[int, int]] = []
        for command_match in _TEXT_COMMAND_RE.finditer(wrapper):
            closing = matching_text_command_end(wrapper, command_match)
            if closing is not None:
                spans.append((command_match.start(), closing))
        if not spans:
            return wrapper

        pieces: list[str] = []
        cursor = 0
        for span_start, span_end in spans:
            if span_start < cursor:
                continue
            math_chunk = wrapper[cursor:span_start]
            if math_chunk:
                pieces.append(add_marker("MATHWRAP", math_chunk))
            pieces.append(wrapper[span_start:span_end])
            cursor = span_end
        math_chunk = wrapper[cursor:]
        if math_chunk:
            pieces.append(add_marker("MATHWRAP", math_chunk))
        return "".join(pieces)

    def protect_exercise_labels(source: str) -> str:
        label_re = re.compile(r"(?m)^([ \t]*\d+\.[A-Z]\.)[ \t]+")
        return label_re.sub(
            lambda match: add_marker("EXERCISELABEL", match.group(0)),
            source,
        )

    text = protect_exercise_labels(text)

    # The shared code detector uses programming keywords as heuristics.
    # In exercise prose, words such as "If" and "function" are ordinary text.
    exercise_line_re = re.compile(r"(?m)^(\[\[EXERCISELABEL[A-Z]+\]\][^\n]*)")
    code_keyword_re = re.compile(
        r"\b(def|class|function|if|for|while|try|switch|namespace)\b",
        re.IGNORECASE,
    )

    def guard_exercise_keywords(match: re.Match[str]) -> str:
        line = match.group(1)
        if re.search(r";|==|=>|->|\bdef\s+\w+\s*\(|\bfunction\s+\w+\s*\(", line):
            return line
        return code_keyword_re.sub(
            lambda keyword: (
                add_marker("WORDGUARDOPEN", "")
                + keyword.group(0)
                + add_marker("WORDGUARDCLOSE", "")
            ),
            line,
        )

    text = exercise_line_re.sub(guard_exercise_keywords, text)

    math_wrapper_re = re.compile(
        r"\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\\\([\s\S]*?\\\)|\\\{[\s\S]*?\\\}|\$[^$\n]*\$"
    )
    llm_source = math_wrapper_re.sub(expose_text_inside_math, text)

    def expose_text_command(source: str) -> str:
        pieces: list[str] = []
        cursor = 0
        for command_match in _TEXT_COMMAND_RE.finditer(source):
            closing = matching_text_command_end(source, command_match)
            if closing is None or command_match.start() < cursor:
                continue
            pieces.append(source[cursor:command_match.start()])
            pieces.append(add_marker("LATEXCOMMAND", command_match.group(0)))
            body = source[command_match.end():closing]
            for character in body:
                if character in "{}":
                    pieces.append(add_marker("LATEXBRACE", character))
                else:
                    pieces.append(character)
            cursor = closing
        pieces.append(source[cursor:])
        return "".join(pieces)

    llm_source = expose_text_command(llm_source)

    validation_text = llm_source
    for index, marker in enumerate(temporary_elements, start=1):
        sentinel = f"{_SENTINEL_OPEN}{_alpha_index(index)}{_SENTINEL_CLOSE}"
        validation_text = validation_text.replace(marker, sentinel)

    return llm_source, validation_text, temporary_elements


def _commands_as_sentinels(text: str, commands: dict[str, str]) -> str:
    """Replace temporary LaTeX command markers before final structural checks."""
    result = text
    for index, marker in enumerate(commands, start=1):
        sentinel = f"{_SENTINEL_OPEN}{_alpha_index(index)}{_SENTINEL_CLOSE}"
        result = result.replace(marker, sentinel)
    return result


def _restore_latex_commands(text: str, commands: dict[str, str]) -> str:
    """Restore original LaTeX formatting commands after validation."""
    result = text
    for index, (marker, command) in enumerate(commands.items(), start=1):
        sentinel = f"{_SENTINEL_OPEN}{_alpha_index(index)}{_SENTINEL_CLOSE}"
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
2. Every marker such as [[MATH_001]], [[NUMBER_002]], [[TABLE_003]], [[CODE_004]], [[URL_005]], [[CITE_006]] or [[LATEXCOMMANDA]], [[LATEXBRACEA]], [[MATHWRAPA]] and [[EXERCISELABELA]], [[WORDGUARDOPENA]] and [[WORDGUARDCLOSEA]] MUST be copied exactly.
3. Markers are structural tokens. The complete marker sequence MUST remain identical: no marker may be removed, duplicated, renamed or reordered.
4. Never modify protected numbers, mathematical notation, formulas, code, URLs, citations or table delimiters.
5. LaTeX formatting commands, brace markers and math-chunk markers are structural. Copy them exactly and translate only the natural-language text between the brace markers.
6. Do NOT add notes, explanations, prefaces, or commentary. Output ONLY the translated text.
7. Preserve line breaks and paragraph boundaries whenever possible.
8. Translate every natural-language heading, label, sentence, clause and explanatory phrase between markers. Do not leave any source-language words or sentences untranslated merely because they appear beside formulas or LaTeX.
9. Translate the words inside LaTeX formatting commands such as \\textbf{EXERCISES}; the command is structural, but its human-readable content is not.
10. If a phrase is already in the target language, keep it as written; do not translate it again or paraphrase it.
11. Examples for English to Spanish: EXERCISES -> EJERCICIOS; If -> Si; Let -> Sea/Sean according to context; Also let -> Asimismo, sea; Show that -> Demuestre que.
12. Never return a mixed-language exercise when the requested target is Spanish. Translate all ordinary prose, including text before and after displayed equations.
10. Exercise-label markers may contain the original exercise number and spacing; copy them exactly and translate the text immediately after them.
11. Text between WORDGUARDOPEN and WORDGUARDCLOSE markers is ordinary language and must be translated normally; copy both markers exactly.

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
- Translate every natural-language heading and every clause, including words inside LaTeX formatting commands such as \\textbf{EXERCISES}.
- Do not leave source-language residue in a sentence that is otherwise translated. In English-to-Spanish work, explicitly check words and phrases such as EXERCISES, If, Let, Also let and Show that.
- Translate any natural-language text that was omitted or left in the source language, including text immediately before or after displayed equations.
- Preserve passages already written in the target language; do not paraphrase or unnecessarily edit them.
- Exercise-label markers include the exact original label and spacing; preserve them exactly.
- Translate the ordinary-language word enclosed by WORDGUARD markers; preserve those markers.
- Translate natural-language content inside LaTeX text-formatting braces; preserve the command, brace and math-chunk markers exactly.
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
        marker_list.append({"marker": marker, "type": ("math_wrapper" if marker.startswith("[[MATHWRAP") else ("latex_brace" if marker.startswith("[[LATEXBRACE") else ("exercise_label" if marker.startswith("[[EXERCISELABEL") else ("word_guard" if marker.startswith("[[WORDGUARD") else "latex_command")))), "original": command})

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
    temporary_markers_valid = (
        _temporary_marker_sequence(protected_text) == _temporary_marker_sequence(llm_result)
    )
    if not marker_validation["passed"] or not temporary_markers_valid:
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
                    [] if temporary_markers_valid else [{"type": "temporary_marker_sequence_changed"}]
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
