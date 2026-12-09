"""The P0-A scorer: local deterministic features, stored coefficients, score, flag.

No teacher prompt, no semantic-dimension lookup, no agent, no network. Pure Python plus the
vendored averaged-perceptron tagger. wording_pipeline.Pipeline subclasses Detector with the
calibrated model and the repaired mechanical features.
"""
import json, re

from _decomp import P
from pathlib import Path

FIRST = re.compile(P["FIRST_PERSON"], re.I)   # written in text_rules.py
SECOND = re.compile(P["SECOND_PERSON"], re.I)


class Detector:
    """A subclass supplies mechanical(text), the block of mechanical features."""

    def __init__(self, model_path, tagger):
        self.m = json.loads(Path(model_path).read_text())
        self.w = self.m["weights"]                      # feature string -> coefficient
        self.b = self.m["intercept"]
        self.cut = self.m["threshold"]["probability"]
        self.tag = tagger

    def features(self, text):
        """The mechanical features and whether the name speaks in the first or second person: the only
        features the calibrated model weights (p0a_calibrated_model.json's weights are all "m=")."""
        d = self.mechanical(text)
        out = ["m=" + k for k in self.m["mechanical_order"] if d.get(k)]
        if FIRST.search(text) or SECOND.search(text):
            out.append("m=either_person")
        return out

    # -- scoring --------------------------------------------------------------------
    def raw_score(self, text):
        """Presence/absence features, so a repeated term counts once, exactly as fitted."""
        # sorted, so the summation order does not depend on the interpreter's string
        # hash seed: the score is bit-identical across processes and machines.
        z = self.b
        for f in sorted(set(self.features(text))):
            v = self.w.get(f)
            if v is not None:
                z += v
        return z

    def score(self, text):
        z = self.raw_score(text)
        p = 1.0 / (1.0 + pow(2.718281828459045, -max(-30.0, min(30.0, z))))
        return {"score": z, "probability": p, "flag": p >= self.cut}

