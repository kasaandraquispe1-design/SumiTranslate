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


    def test_full_mixed_language_exercise_sample_translates_all_prose(self):
        source = r"""\textbf{EXERCISES}
\vspace{1em}

4.A. If the simple function $\varphi$ in $M^+(X, \mathbf{X})$ has the (not necessarily standard) representation
\[
\varphi = \sum_{k=1}^m b_k \chi_{F_k},
\]
donde $b_k \in \mathbf{R}$ y $F_k \in \mathbf{X}$, demuestre que
\[
\int \varphi \, d\mu = \sum_{k=1}^m b_k \mu(F_k).
\]

4.B. La suma, el múltiplo escalar y el producto de funciones simples son funciones simples. [En otras palabras, las funciones simples en $M(X, \mathbf{X})$ forman un subespacio vectorial de $M(X, \mathbf{X})$, cerrado bajo productos.]

4.C. Si $\varphi_1$ y $\varphi_2$ son funciones simples en $M(X, \mathbf{X})$, entonces
\[
\psi = \sup \{\varphi_1, \varphi_2\}, \qquad \omega = \inf \{\varphi_1, \varphi_2\}
\]
son también funciones simples en $M(X, \mathbf{X}).

4.D. Si $f \in M^+$ y $c > 0$, entonces la aplicación $\varphi \to \psi = c\varphi$ es una aplicación biunívoca entre funciones simples $\varphi \in M^+$ con $\varphi \leqslant f$ y funciones simples $\psi$ en $M^+$ con $\psi \leqslant cf$. Use esta observación para dar una demostración diferente del Corolario 4.7(a).

4.E. Let $f, g \in M^+$, let $\omega \in M^+$ be a simple function such that $\omega \leqslant f + g$ and let $\varphi_n(x) = \sup \{ (m/n)\omega(x) : \text{for } 0 \leqslant m \leqslant n \text{ with } (m/n)\omega(x) \leqslant f(x) \}$. Also let $\psi_n(x) = \sup \{ (1 - 1/n)\omega(x) - \varphi_n(x), 0 \}$. Show that $(1 - 1/n)\omega \leqslant \varphi_n + \psi_n$ and $\varphi_n \leqslant f$, $\psi_n \leqslant g$."""

        def fake_translate(prompt):
            if "PREVIOUS TRANSLATION TO REVIEW" in prompt:
                block = prompt.split("<<<SUMIRE_SOURCE>>>", 1)[1].split("<<<END_SUMIRE_SOURCE>>>", 1)[0]
            else:
                block = prompt.split("<<<SUMIRE_TEXT>>>", 1)[1].split("<<<END_SUMIRE_TEXT>>>", 1)[0]
            translated = block.strip("\\n")
            replacements = [
                ("EXERCISES", "EJERCICIOS"),
                ("If", "Si"),
                ("the simple function", "la función simple"),
                ("has the", "tiene la"),
                ("not necessarily standard", "no necesariamente estándar"),
                ("representation", "representación"),
                ("Let f, g", "Sean f, g"),
                ("let \\\\omega", "sea \\\\omega"),
                ("be a simple function such that", "una función simple tal que"),
                ("and let \\\\varphi_n", "y sea \\\\varphi_n"),
                ("Also let", "Asimismo, sea"),
                ("Show that", "Demuestre que"),
                ("and \\\\varphi_n", "y que \\\\varphi_n"),
            ]
            for before, after in replacements:
                translated = translated.replace(before, after)
            return translated

        result = run_pipeline(
            text=source,
            source_lang="en",
            target_lang="es",
            translate_fn=fake_translate,
        )

        self.assertIsNotNone(result["translated"], msg=repr(result))
        translated = result["translated"]
        self.assertIn(r"\\textbf{EJERCICIOS}", translated)
        self.assertIn(r"\\vspace{1em}", translated)
        self.assertIn("4.A. Si la función simple", translated)
        self.assertIn("no necesariamente estándar", translated)
        self.assertIn("4.E. Sean f, g", translated)
        self.assertIn("Asimismo, sea", translated)
        self.assertIn("Demuestre que", translated)
        self.assertIn(r"\\varphi = \\sum_{k=1}^m b_k \\chi_{F_k}", translated)
        self.assertIn(r"\\psi_n(x) = \\sup", translated)
        self.assertNotIn("EXERCISES", translated)
        self.assertNotIn("Show that", translated)
        self.assertTrue(result["validation"]["passed"], msg=repr(result))


if __name__ == "__main__":
    unittest.main()
