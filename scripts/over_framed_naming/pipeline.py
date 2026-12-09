"""The P0-A wording score of one name, shared by the packaged grader.

Trailing source references are set aside first, and numeric outline prefixes are removed only
where the document corroborates them. The browser port is score in pipeline.ts.
"""
import numeric_prefix
import source_reference


class Checker:
    """Scores one name with self.scorer, the calibrated P0-A Pipeline that hybrid.Checker sets."""

    def score(self, text, document=None, start=None, context=None):
        if context is None:
            context = numeric_prefix.evidence(document, start) if document is not None and start is not None else {}
        reference = source_reference.separate(text)
        result = self.scorer.evaluate(reference['wording'], context)
        return dict(original=text, input=result['prepared']['wording'], reference=reference,
                    numeric=result['prepared'], core=result['core'], tags=result['tags'],
                    features=result['features'], **result['score'])
