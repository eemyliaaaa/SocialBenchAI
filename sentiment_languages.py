"""Local language cues and conservative checks; not a multilingual accuracy claim.

Rules supplement the existing classifier. Thai coverage is phrase-based and
unvalidated on a representative holdout. Unknown scripts/text require review.
Original user text is never rewritten in storage or transmitted to a provider.
"""
import re
import unicodedata

VERSION = 'language-assist-1'
THAI = re.compile(r'[\u0e00-\u0e7f]')
LATIN = re.compile(r'[A-Za-z]')
DIALECT = re.compile(r'\b(?:sedak|sedaq|molek|sokmo|kawe|tok|dok|berapo|makane)\b', re.I)
CLAUSES = re.compile(r'[.!?;,\n]+|\b(?:but|however|although|tapi|tetapi|namun|and|dan)\b|แต่|และ',re.I)
POSITIVE = re.compile(r"\b(?:puas\s+hati|worth\s+it|recommend(?:ed)?|delicious|tasty|good|great|excellent|friendly|helpful|amazing|wonderful|love|kind|sedap|sedak|sedaq|molek|bagus|baik|mesra|bersih|selesa|berbaloi|best|cepat|fresh|segar|suka|enak|mantap)\b",re.I)
NEGATIVE = re.compile(r'\b(?:slow|bad|terrible|awful|horrible|rude|dirty|disappointed|disappointing|overpriced|poor|lambat|teruk|kecewa|kotor|kasar|basi|hangus|tawar|mahal|expensive)\b',re.I)
NEGATORS = re.compile(r"\b(?:tak|tidak|bukan|not|never|isn't|wasn't|aren't|weren't|don't|doesn't|didn't|isnt|wasnt|dont|doesnt|kurang|x|tk|tok|dok)\b(?:\s+(?:very|really|so|that|too|at\s+all|think|feel|taste|look|sound|smell|it|is|was|berapa|berapo|sangat|begitu|langsung)){0,4}\s*$",re.I)
# Longest expressions first prevents a negative phrase from also matching its
# positive suffix. These are explicit phrase matches, not Thai word segmentation.
THAI_CUES = {
    'ไม่ค่อยอร่อย':'negative', 'ไม่อร่อย':'negative', 'บริการแย่':'negative', 'บริการช้า':'negative',
    'รอนาน':'negative', 'ไม่คุ้ม':'negative', 'ไม่สะอาด':'negative',
    'ไม่ประทับใจ':'negative', 'ไม่ค่อยดี':'negative', 'ไม่ดี':'negative', 'ผิดหวัง':'negative',
    'แพงเกินไป':'negative', 'พนักงานหยาบคาย':'negative',
    'อร่อย':'positive', 'บริการดี':'positive', 'พนักงานเป็นมิตร':'positive',
    'คุ้มค่า':'positive', 'สะอาด':'positive', 'ประทับใจ':'positive',
    'ดีมาก':'positive', 'แนะนำ':'positive',
}
THAI_PATTERN = re.compile('|'.join(re.escape(v) for v in sorted(THAI_CUES,key=len,reverse=True)))
QUESTION = re.compile(r'\?|ไหม|หรือเปล่า|\b(?:sedap\s+(?:ke|tak)|is\s+(?:it|the\s+food)\s+good)\b',re.I)
AMBIGUOUS = re.compile(r'\b(?:not\s+only|bukan\s+main|tak\s+sabar|cannot\s+wait|can\W?t\s+wait|konon|yeah\s+right)\b|/s\b',re.I)
EMOJI_POS = re.compile('[😍🥰😊😋👍❤💖]')
EMOJI_NEG = re.compile('[😡🤬😠👎💔🤮]')
THAI_TOPICS = {
    'อาหาร':'food', 'อร่อย':'food', 'บริการ':'service', 'พนักงาน':'staff',
    'ราคา':'price', 'แพง':'price', 'สะอาด':'clean', 'บรรยากาศ':'atmosphere',
    'รอนาน':'waiting',
}


def language_hint(text):
    text=str(text or '')
    if any(c.isalpha() and not any(script in unicodedata.name(c,'') for script in ('LATIN','THAI')) for c in text):
        return 'Other script / review language'
    if THAI.search(text): return 'Thai + Malay/English cues' if LATIN.search(text) else 'Thai script'
    if DIALECT.search(text): return 'Malay regional/dialect cues'
    if any(c.isalpha() and 'LATIN' not in unicodedata.name(c,'') for c in text):return 'Other script / review language'
    return 'Malay/English text' if LATIN.search(text) else 'Emoji / non-word text'


def space_short_negation(text):
    text=re.sub(r'\b(x|tk|tak)(?=(?:sedap|sedak|best|bagus|suka|puashati)\b)',r'\1 ',text,flags=re.I)
    return re.sub(r'\bpuashati\b','puas hati',text,flags=re.I)


def sentiment_cues(text):
    """Return clause-level polarity cues without equating mixed with neutral."""
    matches=[]
    for clause in CLAUSES.split(space_short_negation(unicodedata.normalize('NFC',str(text or '')).replace('’',"'"))):
        if not clause.strip():continue
        for pattern,label in ((POSITIVE,'positive'),(NEGATIVE,'negative')):
            for cue in pattern.finditer(clause):
                prefix=clause[max(0,cue.start()-65):cue.start()]
                negated=bool(NEGATORS.search(prefix))
                polarity=('negative' if label=='positive' else 'positive') if negated else label
                if re.search(r'ไม่|มิได้',prefix[-14:]):polarity='unknown'
                matches.append(dict(clause=clause.strip(),cue=cue.group(),sentiment=polarity,negated=negated))
        for cue in THAI_PATTERN.finditer(clause):
            # A second immediately preceding negator can invert a matched phrase;
            # defer this uncertain composition instead of guessing its meaning.
            prefix=clause[max(0,cue.start()-14):cue.start()]
            if prefix.endswith(('ไม่','มิ')) or THAI_CUES[cue.group()]=='positive' and re.search(r'ไม่|มิได้',prefix):
                matches.append(dict(clause=clause.strip(),cue=cue.group(),sentiment='unknown',negated=True))
            else:
                matches.append(dict(clause=clause.strip(),cue=cue.group(),sentiment=THAI_CUES[cue.group()],negated=cue.group().startswith('ไม่')))
    return matches


def topic_text(text):
    """Add limited topic equivalents for existing theme rules; not translation."""
    original=str(text or '')
    equivalents=[value for term,value in THAI_TOPICS.items() if term in original]
    if re.search(r'\b(?:makane|sedak|sedaq)\b',original,re.I):equivalents.append('food')
    return original+' '+' '.join(dict.fromkeys(equivalents))


def assess(text,model_label=None,model_score=None):
    hint=language_hint(text)
    cues=sentiment_cues(text)
    labels={c['sentiment'] for c in cues if c['sentiment']!='unknown'}
    mixed=len(labels)>1
    thai=bool(THAI.search(str(text)))
    unsupported=hint=='Other script / review language'
    reasons=[]
    label=model_label;score=model_score;method='local_ml'
    if QUESTION.search(str(text)):reasons.append('Question wording may not express a customer opinion.')
    if AMBIGUOUS.search(str(text)):reasons.append('Idiomatic or potentially sarcastic wording needs context.')
    if mixed:reasons.append('Both positive and negative cues; review the whole comment and its aspects.')
    if any(c['sentiment']=='unknown' for c in cues):reasons.append('Ambiguous negation needs human review.')
    if thai and not unsupported:
        reasons.append('Thai phrase support is experimental and has no measured local accuracy.')
        if len(labels)==1 and len(reasons)==1:
            label=next(iter(labels));score=None;method='language_rules'
        else:
            label=None;score=None;method='manual_review'
            if not labels:reasons.append('No supported Thai sentiment phrase was found.')
    elif unsupported:
        label=None;score=None;method='manual_review'
        reasons.append('This script is not supported by the current local classifier.')
    elif not LATIN.search(str(text)):
        emoji_labels=set()
        if EMOJI_POS.search(str(text)):emoji_labels.add('positive')
        if EMOJI_NEG.search(str(text)):emoji_labels.add('negative')
        label=next(iter(emoji_labels)) if len(emoji_labels)==1 else None
        score=None;method='language_rules' if label else 'manual_review'
        reasons.append('Emoji-only sentiment depends on context and needs review.')
    elif len(labels)==1 and not reasons and (any(c['negated'] for c in cues) or DIALECT.search(str(text))):
        # A limited corrective rule for explicit nearby negation. It is not a
        # probability, so never attach the model's score to a changed label.
        corrected=next(iter(labels))
        if corrected!=model_label:
            label=corrected;score=None;method='language_rules'
            reasons.append('A targeted negation or dialect rule changed the model label; verify the wording.')
    if method=='local_ml' and model_score is not None and model_score<.60:
        reasons.append('Model score below the review threshold; this is not a calibrated accuracy estimate.')
    if DIALECT.search(str(text)):
        reasons.append('Regional/dialect cue detected; local accuracy has not been measured separately.')
    return dict(label=label,confidence=score,method=method,language=hint,mixed=mixed,
                needs_review=bool(reasons),reasons=reasons,version=VERSION)
