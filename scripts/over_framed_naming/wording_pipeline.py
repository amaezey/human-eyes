"""G14 repaired wording input; frozen P0-A coefficients with separate calibration."""
import re
from pathlib import Path
from p1b import Detector
from tagger.perceptron import PerceptronTagger
from _decomp import P, W, feats
import _fixed
from naming import strip
from numeric_prefix import prepare
BASE=Path(__file__).resolve().parent
UNITS,SMALL,TENS=W['UNITS'],W['SMALL'],W['TENS']   # written in text_rules.py
DROPPED_TAGS=W['DROPPED_TAGS']
NUMBER_HYPHEN=re.compile(P['NUMBER_HYPHEN'])
def cardinal_word(word):
    low=word.lower();parts=NUMBER_HYPHEN.split(low)
    return low in SMALL or low in TENS or (len(parts)==2 and parts[0] in TENS and parts[1] in UNITS)
class NumberTagger(PerceptronTagger):
    """Correct cardinal-token outputs after the actual baseline sequential pass.

    Feeding unseen forced tags back into the frozen sequence model introduced wrong
    neighbor tags in the feedback trial. Keep that model state unchanged; do not
    assert that its non-number tags have been repaired.
    """
    def tag(self,tokens):
        return [(word,'CD' if cardinal_word(word) else tag) for word,tag in super().tag(tokens)]
NONNUM=re.compile(P['NONNUM'])   # written in text_rules.py
def safe_core(text):
    s=NONNUM.sub('',text)
    s=_fixed.BRACKET.sub(lambda m:'' if _fixed.is_reference(m.group(1)) else m.group(0),s)
    return strip(_fixed.NUMCOMMA.sub('',s))
class Pipeline(Detector):
    """P0-A on a name's wording: a corroborated numeric prefix comes off first, and number words are tagged CD."""
    def __init__(self):
        super().__init__(BASE/'p0a_calibrated_model.json',NumberTagger())
    def mechanical(self,text):
        core=safe_core(text)
        tags=[(w,p) for w,p in self.tag.tag_text(core) if p not in DROPPED_TAGS]
        return feats(dict(text=text,core_after_stripping=core,pos_tags=' '.join(w+'/'+p for w,p in tags)))
    def evaluate(self,text,context=None):
        prepared=prepare(text,context)
        wording=prepared['wording'];core=safe_core(wording)
        return dict(prepared=prepared,core=core,tags=self.tag.tag_text(core),features=sorted(set(self.features(wording))&set(self.w)),score=self.score(wording))
