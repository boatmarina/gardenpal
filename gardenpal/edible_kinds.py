"""Which edibles usually stay in the ground past the end of a season, from the name alone.

Used to sort the end-of-season wrap-up: these aren't ticked for "done for the season" by
default. It's a guess from common names, so the gardener always has the last word.
"""

import re

# Plants that live for years. Matched as whole words, or as the end of a word
# ("spearmint" → mint, "boysenberry" → berry types listed here).
PERENNIALS = (
    "asparagus", "rhubarb", "artichoke", "cardoon", "horseradish", "sunchoke", "jerusalem artichoke",
    "sorrel", "lovage", "sea kale", "good king henry", "walking onion", "egyptian onion", "welsh onion",
    "perennial onion", "potato onion", "multiplier onion", "tree onion",
    # herbs
    "chives", "chive", "mint", "oregano", "thyme", "sage", "rosemary", "lavender", "tarragon",
    "lemon balm", "marjoram", "bay", "bay laurel", "winter savory", "hyssop", "lemongrass", "lemon verbena",
    "sweet cicely", "chamomile roman",
    # fruit
    "strawberry", "strawberries", "raspberry", "raspberries", "blackberry", "blackberries", "blueberry",
    "blueberries", "boysenberry", "loganberry", "tayberry", "marionberry", "gooseberry", "currant",
    "elderberry", "honeyberry", "haskap", "mulberry", "serviceberry", "saskatoon", "aronia", "lingonberry",
    "cranberry", "grape", "grapes", "grapevine", "kiwi", "kiwiberry", "hops", "passion fruit", "passionfruit",
    # fruit and nut trees
    "apple", "pear", "cherry", "plum", "peach", "nectarine", "apricot", "fig", "quince", "persimmon",
    "pawpaw", "lemon", "lime", "orange", "mandarin", "grapefruit", "kumquat", "citrus", "olive",
    "avocado", "pomegranate", "loquat", "feijoa", "hazelnut", "walnut", "almond", "chestnut", "pecan",
)

# Names that contain a perennial word but are grown as annuals.
ANNUAL_LOOKALIKES = (
    "tomato", "pepper", "ground cherry", "husk cherry", "cherry tomato", "pineapple", "melon", "squash",
    "bean", "pea", "lettuce", "orange mint marigold", "lemon cucumber", "lemon basil", "lime basil",
    "strawberry spinach", "apple mint basil", "sage brush", "pear tomato", "kiwano", "plum tomato",
    "mint marigold", "chamomile german", "german chamomile",
)

# Planted in late summer or fall to grow through winter and be harvested next year.
OVERWINTERING = ("garlic", "elephant garlic", "shallot", "shallots", "fava", "broad bean", "overwintering onion",
                 "winter onion", "spring onion overwintering")
_FALL_MONTHS = {8, 9, 10, 11, 12}


def _singular(word):
    if len(word) <= 3:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"           # gooseberries → gooseberry
    if word.endswith(("oes", "ches", "shes", "xes")):
        return word[:-2]                 # tomatoes → tomato, peaches → peach
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]                 # currants → currant (asparagus stays)
    return word


def _words(text):
    """Lowercase words, each made singular, so plurals match the lists."""
    return " ".join(_singular(w) for w in re.findall(r"[a-z]+", (text or "").lower()))


def _has(name, words, suffix=False):
    for w in (_words(w) for w in words):
        if re.search(r"(?:^| )" + re.escape(w) + r"(?:$| )", name):
            return True
        if suffix and " " not in w and len(w) >= 4 and re.search(r"[a-z]" + re.escape(w) + r"(?:$| )", name):
            return True
    return False


def stays_in_ground(plant_name, variety=None, planted_date=None):
    """'perennial', 'overwinters', or None (most likely finished when the season ends)."""
    name = _words(plant_name)
    full = _words(f"{plant_name} {variety or ''}")
    if not name:
        return None
    if _has(name, ("chives", "chive")):          # garlic chives are perennial, unlike garlic
        return "perennial"
    if _has(full, OVERWINTERING):
        month = str(planted_date or "")[5:7]
        if month.isdigit() and int(month) in _FALL_MONTHS:
            return "overwinters"
        return None
    if _has(name, ANNUAL_LOOKALIKES) or _has(full, ANNUAL_LOOKALIKES):
        return None
    if _has(name, PERENNIALS, suffix=True):
        return "perennial"
    return None


REASONS = {"perennial": "Perennial", "overwinters": "Planted in fall to overwinter",
           "recent": "Planted recently"}
