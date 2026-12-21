APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'"})


def straighten_apostrophes(value):
    """Make a pasted \u2019 equal to the ' that keyboards and transcripts use."""
    return str(value or "").translate(APOSTROPHES)


# British spellings mapped to the American form, so either counts as the same
# word when an answer is compared with a key. Pearson accepts both.
_OUR_STEMS = (
    "ardour", "armour", "behaviour", "candour", "clamour", "colour", "endeavour",
    "favour", "flavour", "glamour", "harbour", "honour", "humour", "labour",
    "neighbour", "odour", "parlour", "rigour", "rumour", "saviour", "savour",
    "splendour", "tumour", "valour", "vapour", "vigour",
)
_SPELLINGS = {
    "centre": "center", "centres": "centers", "centred": "centered",
    "metre": "meter", "metres": "meters", "litre": "liter", "litres": "liters",
    "kilometre": "kilometer", "kilometres": "kilometers",
    "centimetre": "centimeter", "centimetres": "centimeters",
    "millimetre": "millimeter", "millimetres": "millimeters",
    "theatre": "theater", "theatres": "theaters", "fibre": "fiber", "fibres": "fibers",
    "calibre": "caliber", "spectre": "specter", "sombre": "somber", "lustre": "luster",
    "meagre": "meager", "manoeuvre": "maneuver", "manoeuvres": "maneuvers",
    "travelled": "traveled", "travelling": "traveling", "traveller": "traveler",
    "travellers": "travelers", "cancelled": "canceled", "cancelling": "canceling",
    "labelled": "labeled", "labelling": "labeling", "modelled": "modeled",
    "modelling": "modeling", "levelled": "leveled", "levelling": "leveling",
    "fuelled": "fueled", "fuelling": "fueling", "signalled": "signaled",
    "signalling": "signaling", "counselling": "counseling", "counsellor": "counselor",
    "counsellors": "counselors", "marvellous": "marvelous", "jewellery": "jewelry",
    "woollen": "woolen", "enrol": "enroll", "enrols": "enrolls", "enrolment": "enrollment",
    "enrolments": "enrollments", "fulfil": "fulfill", "fulfils": "fulfills",
    "fulfilment": "fulfillment", "skilful": "skillful", "wilful": "willful",
    "instalment": "installment", "instalments": "installments",
    "programme": "program", "programmes": "programs", "defence": "defense",
    "defences": "defenses", "offence": "offense", "offences": "offenses",
    "licence": "license", "licences": "licenses", "pretence": "pretense",
    "practise": "practice", "practised": "practiced", "practising": "practicing",
    "practises": "practices", "grey": "gray", "ageing": "aging",
    "judgement": "judgment", "judgements": "judgments",
    "acknowledgement": "acknowledgment", "catalogue": "catalog", "catalogues": "catalogs",
    "dialogue": "dialog", "dialogues": "dialogs", "analogue": "analog",
    "aluminium": "aluminum", "mould": "mold", "plough": "plow", "cheque": "check",
    "cheques": "checks", "pyjamas": "pajamas", "sceptical": "skeptical",
    "analyse": "analyze", "analysed": "analyzed", "analysing": "analyzing",
    "analyses": "analyzes", "paralyse": "paralyze", "paralysed": "paralyzed",
    "catalyse": "catalyze", "paediatric": "pediatric", "encyclopaedia": "encyclopedia",
    "anaemia": "anemia", "haemoglobin": "hemoglobin", "oesophagus": "esophagus",
}
_ISE_ENDINGS = ("isations", "isation", "isers", "iser", "ising", "ised", "ises", "ise")
# Words spelt -ise in American English too, so their -ise is not a British ending.
_ISE_IN_BOTH = frozenset((
    "advertise", "advise", "anise", "apprise", "arise", "bruise", "chastise", "chemise",
    "circumcise", "clockwise", "comprise", "compromise", "concise", "cruise", "demise",
    "despise", "devise", "disenfranchise", "disguise", "enfranchise", "enterprise",
    "excise", "exercise", "expertise", "franchise", "guise", "improvise", "incise",
    "likewise", "merchandise", "mortise", "noise", "otherwise", "paradise", "poise",
    "porpoise", "praise", "precise", "premise", "prise", "promise", "raise", "reprise",
    "revise", "rise", "sunrise", "supervise", "surprise", "televise", "tortoise", "treatise",
    "turquoise", "valise", "wise", "appraise", "bearnaise", "braise", "cerise", "chaise",
    "equipoise", "liaise", "malaise", "marquise", "mayonnaise", "polonaise", "reappraise",
    "surmise", "trellise", "upraise", "uprise", "verdigrise", "vichyssoise",
))
# Longer words built on these, such as "unwise" or "uncompromising".
_ISE_IN_BOTH_ENDINGS = (
    "advise", "appraise", "compromise", "disguise", "franchise", "precise", "promise",
    "supervise", "surprise", "wise",
)


def spelling_key(word):
    """One spelling for British and American variants of a lower-case word."""
    if word in _SPELLINGS:
        return _SPELLINGS[word]
    for stem in _OUR_STEMS:
        if word.startswith(stem):
            return stem[:-2] + "r" + word[len(stem):]
    for ending in _ISE_ENDINGS:
        if word.endswith(ending):
            stem = word[: -len(ending)]
            base = f"{stem}ise"
            if (
                len(stem) >= 3
                and base not in _ISE_IN_BOTH
                and not base.endswith(_ISE_IN_BOTH_ENDINGS)
            ):
                return stem + "iz" + ending[2:]
            break
    return word
