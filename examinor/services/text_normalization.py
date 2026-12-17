APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'"})


def straighten_apostrophes(value):
    """Make a pasted \u2019 equal to the ' that keyboards and transcripts use."""
    return str(value or "").translate(APOSTROPHES)
