# Third-party notices

## Averaged perceptron part-of-speech tagger

`scripts/tagger/perceptron.py`, which this check shares with the rest of the skill, is vendored from `nltk/tag/perceptron.py`, itself a port of the
TextBlob Averaged Perceptron Tagger.

- Author: Matthew Honnibal. NLTK port: Long Duong.
- Copyright 2013 Matthew Honnibal. NLTK modifications copyright 2015 The NLTK Project.
- Licence: MIT. NLTK as a whole is distributed under the Apache License 2.0, https://www.nltk.org/

`scripts/tagger/weights.json` holds NLTK's `averaged_perceptron_tagger_eng` model, converted to a
single file. Only the tagging half of the module is kept: no training, no numpy, no nltk.

## Feature modules

`_decomp.py` and the parts of `_fixed.py` the scorer reads are copied from the over-framed naming
study so that the shipped features cannot drift from the fitted ones; their patterns are written once
in `scripts/text_rules.py`, which the app reads too.

## Models

`p0a_calibrated_model.json` and `name_selector_model.json` are fitted in this repository's own
study. No third-party data.
