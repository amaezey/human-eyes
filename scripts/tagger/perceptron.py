"""The averaged perceptron part-of-speech tagger, with NLTK's pretrained English weights.

Vendored from nltk/tag/perceptron.py, a port of the TextBlob Averaged Perceptron Tagger.
Author: Matthew Honnibal <honnibal+gh@gmail.com>; Long Duong (NLTK port).
Copyright 2013 Matthew Honnibal. NLTK modifications Copyright 2015 The NLTK Project.
The module is provided under the terms of the MIT License; NLTK as a whole is
distributed under the Apache License 2.0 (https://www.nltk.org/). The weights in
`weights.json` are NLTK's `averaged_perceptron_tagger_eng` model, converted to one file.

Only the tagging half is kept: no training, no numpy, no nltk. Plain Python 3.
The tags are the Penn Treebank set (NN, NNS, VBZ, VBP, JJ, ...).
"""

import json
import re
from pathlib import Path

START = ["-START-", "-START2-"]
END = ["-END-", "-END2-"]

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


class PerceptronTagger:
    def __init__(self, path=None):
        model = json.loads(Path(path or Path(__file__).with_name("weights.json")).read_text())
        self.weights = model["weights"]
        self.tagdict = model["tagdict"]
        self.classes = list(model["classes"])

    def tag(self, tokens):
        """Tag one sentence's tokens: a list of (token, tag) pairs."""
        prev, prev2 = START
        output = []
        context = START + [normalize(w) for w in tokens] + END
        for i, word in enumerate(tokens):
            tag = self.tagdict.get(word)
            if not tag:
                tag = self.predict(features(i, word, context, prev, prev2))
            output.append((word, tag))
            prev2 = prev
            prev = tag
        return output

    def tag_text(self, text):
        """Split text into sentences, tokenize each, and tag: one flat list of pairs."""
        from .tokenize import tokenize

        text = re.sub(r"\n+", " ", text)
        output = []
        for sentence in _SENTENCE_END.split(text):
            if sentence.strip():
                output.extend(self.tag(tokenize(sentence.strip())))
        return output

    def predict(self, feats):
        """Dot-product the features and weights; the best label, ties broken alphabetically."""
        scores = {}
        for feat in feats:
            if feat not in self.weights:
                continue
            for label, weight in self.weights[feat].items():
                scores[label] = scores.get(label, 0.0) + weight
        return max(self.classes, key=lambda label: (scores.get(label, 0.0), label))


def normalize(word):
    """Lower-case the word; a hyphenated word, a four-digit year and a number are classes."""
    if "-" in word and word[0] != "-":
        return "!HYPHEN"
    if word.isdigit() and len(word) == 4:
        return "!YEAR"
    if word and word[0].isdigit():
        return "!DIGITS"
    return word.lower()


def features(i, word, context, prev, prev2):
    """The feature names for one token, in the order the model was trained with.

    Every feature counts once, so the list of names is the feature vector.
    """
    i += len(START)
    return [
        "bias",
        "i suffix " + word[-3:],
        "i pref1 " + (word[0] if word else ""),
        "i-1 tag " + prev,
        "i-2 tag " + prev2,
        "i tag+i-2 tag " + prev + " " + prev2,
        "i word " + context[i],
        "i-1 tag+i word " + prev + " " + context[i],
        "i-1 word " + context[i - 1],
        "i-1 suffix " + context[i - 1][-3:],
        "i-2 word " + context[i - 2],
        "i+1 word " + context[i + 1],
        "i+1 suffix " + context[i + 1][-3:],
        "i+2 word " + context[i + 2],
    ]
