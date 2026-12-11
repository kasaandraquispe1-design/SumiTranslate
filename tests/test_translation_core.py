import unittest

from backend.analyzer.document_analyzer import analyze_text
from backend.processing.pipeline import run_pipeline
from backend.protection.math_protector import protect_text, restore_markers
from backend.validation.validator import validate


class TranslationCoreTests(unittest.TestCase):
    def test_protect_and_restore_exact_math(self):
        text = r"Let f(x) be continuous and $x^2 + y^2 = 1$."
        protected, store, count = protect_text(text)
        self.assertEqual(count, len(store))
        self.assertNotIn("x^2 + y^2 = 1", protected)
        self.assertEqual(restore_markers(protected, store), text)

    def test_analyzer_exposes_counts_and_cost(self):
        result = analyze_text("This is a test with $x^2$." )
        self.assertIn("counts", result)
        self.assertIn("protectedElements", result)
        self.assertGreaterEqual(result["cost"], 0)

    def test_pipeline_restores_marker_after_translation(self):
        source = r"This is $x^2$ and it is important."

        def fake_translate(prompt):
            self.assertIn("[[MATH_", prompt)
            return "Esto es [[MATH_001]] y es importante."

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )
        self.assertIn("$x^2$", result["translated"])
        self.assertTrue(result["validation"]["passed"])

    def test_pipeline_uses_review_pass_to_repair_incomplete_text(self):
        source = "Let f be continuous. Then f is bounded."
        calls = []

        def fake_translate(prompt):
            calls.append(prompt)
            if len(calls) == 1:
                return "Sea f continua."
            self.assertIn("Let f be continuous. Then f is bounded.", prompt)
            self.assertIn("Sea f continua.", prompt)
            return "Sea f continua. Entonces f es acotada."

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["translated"], "Sea f continua. Entonces f es acotada.")
        self.assertTrue(result["validation"]["passed"])

    def test_latex_formatting_command_is_preserved_but_inner_text_translated(self):
        source = r"\textbf{EXERCISES}"
        calls = []

        def fake_translate(prompt):
            calls.append(prompt)
            self.assertIn("[[LATEXCOMMANDA]][[LATEXBRACEB]]EXERCISES[[LATEXBRACEC]]", prompt)
            return "[[LATEXCOMMANDA]][[LATEXBRACEB]]EJERCICIOS[[LATEXBRACEC]]"

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["translated"], r"\textbf{EJERCICIOS}")
        self.assertTrue(result["validation"]["passed"])


    def test_pipeline_translates_each_exercise_block_including_heading_and_last_exercise(self):
        source = "\n\n".join([
            r"\textbf{EXERCISES}",
            r"4.A. If the simple function is measurable on M^+(X, \mathbf{X}), prove the stated identity.",
            "4.E. Let f and g be nonnegative measurable functions. Show the inequality.",
        ])
        calls = []

        def translated_block(source_block):
            if "EXERCISES" in source_block:
                return source_block.replace("EXERCISES", "EJERCICIOS")
            if "If" in source_block and "simple" in source_block:
                return (
                    source_block.replace("If", "Si")
                    .replace("the simple ", "la ")
                    .replace("function", "función simple")
                    .replace("is measurable", "es medible")
                    .replace(" on ", " en ")
                    .replace("prove the stated identity", "demuestre la identidad indicada")
                )
            if "Let f and g" in source_block:
                return source_block.replace("Let f and g be nonnegative measurable functions. Show the inequality.", "Sean f y g funciones medibles no negativas. Demuestre la desigualdad.")
            return source_block

        def fake_translate(prompt):
            calls.append(prompt)
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                source_block = prompt.split("<<<SUMIRE_SOURCE>>>", 1)[1].split("<<<END_SUMIRE_SOURCE>>>", 1)[0]
            else:
                source_block = prompt.split("<<<SUMIRE_TEXT>>>", 1)[1].split("<<<END_SUMIRE_TEXT>>>", 1)[0]
            return translated_block(source_block.strip("\n"))

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(len(calls), 6, msg=repr(result))  # translate + review for each of 3 blocks
        self.assertEqual(
            result["translated"],
            r"\textbf{EJERCICIOS}"
            + "\n\n"
            + r"4.A. Si la función simple es medible en M^+(X, \mathbf{X}), demuestre la identidad indicada."
            + "\n\n"
            + "4.E. Sean f y g funciones medibles no negativas. Demuestre la desigualdad.",
            msg=repr(result),
        )
        self.assertTrue(result["validation"]["passed"])

    def test_text_heading_is_translated_while_latex_spacing_and_commands_survive(self):
        source = (
            r"\textbf{EXERCISES}"
            + "\n"
            + r"\vspace{1em}"
            + "\n\n"
            + "4.E. Let f and g be nonnegative measurable functions. Show the inequality."
        )

        def fake_translate(prompt):
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                block = prompt.split("<<<SUMIRE_SOURCE>>>", 1)[1].split("<<<END_SUMIRE_SOURCE>>>", 1)[0]
            else:
                block = prompt.split("<<<SUMIRE_TEXT>>>", 1)[1].split("<<<END_SUMIRE_TEXT>>>", 1)[0]
            block = block.strip("\n")
            return (
                block.replace("EXERCISES", "EJERCICIOS")
                .replace(
                    "Let f and g be nonnegative measurable functions. Show the inequality.",
                    "Sean f y g funciones medibles no negativas. Demuestre la desigualdad.",
                )
            )

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(
            result["translated"],
            r"\textbf{EJERCICIOS}" + "\n" + r"\vspace{1em}" + "\n\n"
            + "4.E. Sean f y g funciones medibles no negativas. Demuestre la desigualdad.",
            msg=repr(result),
        )
        self.assertTrue(result["validation"]["passed"])

    def test_text_inside_inline_math_is_translated_without_changing_formula(self):
        source = r"$\varphi_n(x) = \sup\{(m/n)\omega(x) : \text{for } 0 \leqslant m \leqslant n\}$"

        def fake_translate(prompt):
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                block = prompt.split("<<<SUMIRE_SOURCE>>>", 1)[1].split("<<<END_SUMIRE_SOURCE>>>", 1)[0]
            else:
                block = prompt.split("<<<SUMIRE_TEXT>>>", 1)[1].split("<<<END_SUMIRE_TEXT>>>", 1)[0]
            return block.strip("\n").replace("for ", "para ")

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(
            result["translated"],
            r"$\varphi_n(x) = \sup\{(m/n)\omega(x) : \text{para } 0 \leqslant m \leqslant n\}$",
        )
        self.assertTrue(result["validation"]["passed"])

    def test_text_inside_escaped_brace_math_is_translated_without_changing_formula(self):
        source = r"\varphi_n(x) = \sup \{ (m/n)\omega(x) : \text{for } 0 \leqslant m \leqslant n \}"

        def fake_translate(prompt):
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                block = prompt.split("<<<SUMIRE_SOURCE>>>", 1)[1].split("<<<END_SUMIRE_SOURCE>>>", 1)[0]
            else:
                block = prompt.split("<<<SUMIRE_TEXT>>>", 1)[1].split("<<<END_SUMIRE_TEXT>>>", 1)[0]
            return block.strip("\n").replace("for ", "para ")

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(
            result["translated"],
            r"\varphi_n(x) = \sup \{ (m/n)\omega(x) : \text{para } 0 \leqslant m \leqslant n \}",
            msg=repr(result),
        )
        self.assertTrue(result["validation"]["passed"])

    def test_review_failure_falls_back_without_blocking_translation(self):
        source = "Let f be continuous."

        def fake_translate(prompt):
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                raise RuntimeError("review unavailable")
            return "Sea f continua."

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertEqual(result["translated"], "Sea f continua.")
        self.assertTrue(result["validation"]["passed"])


if __name__ == "__main__":
    unittest.main()
