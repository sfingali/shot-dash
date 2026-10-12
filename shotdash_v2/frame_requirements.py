"""Offline, bounded mention extraction and evidence-based classification.

This is deliberately not an English parser. Recognised noun heads have semantic
roles; an unfamiliar determiner-led span is a *coverage question*, not a prop.
Parser diagnostics never decide readiness. The importer reconciles individual
questions after classification/binding. No model, network or renderer imports.
"""
from __future__ import annotations

import re


# Positive semantic vocabulary, not a blacklist of supposedly incidental props.
# Every physical head takes the SAME identity-evidence path (including doors).
_HEADS = {
    "prop": "door bed table chair box blanket lamp flashlight bookcase bookshelf "
            "book books volume volumes thesis recorder tape tapes can cans revolver "
            "gun ax axe bottle bottles bag papers paper notebook iron toy toys car "
            "truck bat keypad system mirror easel certificate frame fridge jacket "
            "shirt boot boots covers sofa desk radio bench wallet dollars shutter "
            "loppers keys locks lock deadbolt deadbolts bolt grille speakeasy "
            "floorboard floorboards fusebox breaker breakers fuse knife wire "
            "screwdriver phone round ammunition cartridges basket wheelchair "
            "drugs bowl crimp wiring stove furniture armchair envelope money "
            "sneakers shoes cigarette glass saucepan pan bullet chisel jeans "
            "coat rope cable cables solenoids watch clock photograph picture "
            "pictures drawings drawing textbooks trash bucket fish food coffee "
            "coffees cup cups plates plate counter cabinet drawer bench log "
            "branch branches trees tree bushes curtains blinds towel pillow "
            "pistol weapon tools tool lantern television TV television set "
            "dumbphone solenoid bulb pipe bulb-pipe screen switch switches "
            "seat roof window windows wall walls floor ground cover",
    "character_detail": "hand hands face faces expression expressions eye eyes "
                        "finger fingers knuckles arm arms back foot feet head "
                        "hair shoulder shoulders mouth lips knees knee wrist "
                        "wrists chest skin elbow elbows neck throat forehead "
                        "brow jaw jaws ankles legs leg body bodies features "
                        "palm waist waistband stomach ears ear thumb teeth breath gaze "
                        "smile silhouette form posture tattoo tattoos wound "
                        "eyeball flesh skull sinews",
    "lighting": "light lights glow shadows shadow daylight sunlight moonlight "
                "lighting houselights darkness gloom lamplight flamelight "
                "firelight beam fire flames",
    "setting": "room corridor hallway kitchen doorway driveway house cabin "
               "street road yard porch clearing forest lawn landscape sky "
               "interior exterior entrance threshold background foreground "
               "corner side edge top bottom end space distance surroundings",
    "camera": "camera shot close-up closeup frame view focus composition lens "
              "angle perspective palette tones colors colour color framing scene",
    "abstract": "mix determination nostalgia moment tension fear curiosity "
                "shock disbelief terror panic emotion emotions feeling sense "
                "presence action actions significance state silence stillness "
                "motion movement movements interaction contrast atmosphere "
                "mood ambiance quality situation conversation request guidance "
                "accusation sincerity weight time way intent discomfort "
                "horror urgency suspense isolation intensity transformation",
}
LEXICON = {word.lower(): kind for kind, words in _HEADS.items() for word in words.split()}
# Productive inflections share a semantic head. These do not carry criticality.
for _word, _kind in list(LEXICON.items()):
    if not _word.endswith("s"):
        LEXICON.setdefault(_word + "s", _kind)

# Additional noun classes with a distinct output role. Unrecognised vocabulary
# is still reviewed; neither these classes nor position implies incidentality.
for _kind, _heads in {
    "prop": "flatbar pen ball lighter dustpan tweezers toothbrush rack basin mug "
            "washing-machine coin trimmer fence luggage headphones fort workbench "
            "sword blade box-cutter key couch dress clothes clothing sleeve sleeves "
            "cane swing pickup trashcan trash bin wastebasket cylinder barrel shell "
            "woodburner stove burner desktop chain packs pump wagon equipment "
            "gravestone photo photograph headphones flannel shorts linoleum planks "
            "ammunition bullets hat padlock Band-Aid CCTV Keurig headphones",
    "prop_detail": "handle trigger muzzle chamber fin tail-fin hood keypad dial "
                   "reel button filament cord engine headlights wheel slats bars "
                   "page diagram insignia label scrawl illustration symbol",
    "character_detail": "temple sweat profile bruise scorch-mark ankle forearm "
                        "nail fingernail fist fur gait clothing demeanor",
    "setting": "store bridge night air water wind rain storm snow sun moon "
               "bathroom kitchenette lab garden mansion enclave area shoreline "
               "shore lake trail undergrowth foliage treeline diner backroom "
               "basement pantry bedroom stairs staircase landing avenue path "
               "skyscraper building pavement barracks intersection crossroads "
               "crawl-space countertop mantelpiece decor wallpaper siding "
               "layout clutter backdrop setting environment midground",
    "appearance_detail": "reflection texture detail outline shape pattern "
                         "image grain line gap hole shade steel metal wood dirt "
                         "rainwater soot steam flame flash blur glow tone hue "
                         "height depth scale sound music shriek knock whir click",
}.items():
    for _word in _heads.lower().split():
        LEXICON.setdefault(_word, _kind)
        if not _word.endswith("s"):
            LEXICON.setdefault(_word + "s", _kind)
_ADJECTIVES = set("eerie dark cool soft desaturated dim pale tense black warm "
                  "lamp-lit isolated rustic serene intense expansive narrow "
                  "surreal haunting stark cautious cramped shadowy left front".split())

_COMPOUNDS = re.compile(r"\b(?:dinosaur toys?|toy car|soldering iron|divorce papers|"
                        r"cassette recorder|tail[- ]fin)\b", re.I)
# "frame" is camera syntax unless its attributive material/content specifies a
# physical frame. Light is illumination, not automatically an asset requirement.
_PHYSICAL_FRAME = re.compile(r"\b(?:certificate|picture|wooden|metal|broken|fresh)\s+frame\b", re.I)
_TOKEN = re.compile(r"[\w]+(?:[-’'][\w]+)*", re.UNICODE)
_START = re.compile(r"\b(?:the|a|an|his|her|their|its|some)\s+", re.I)
_BOUNDARY = re.compile(
    r"[,.;!?]|(?<![\w-])(?:and|as|while|from|on|onto|in|into|at|by|with|for|to|near|"
    r"beside|behind|under|over|against|around|through|across|toward|towards|"
    r"is|are|was|were|which|that|whose|he|she|they|it|out|up|down|"
    r"pulling|holding|casting|showing|capturing|containing|resting|visible|"
    r"focuses|captures|shows|rests|stands|sits|lies)\b", re.I)
_QUOTED = re.compile(r"(?<!\w)[\"‘“']([^\"’”']{3,100})[\"’”'](?!\w)")
_PROPER = re.compile(r"\b[A-Z][\w-]*(?:\s+[A-Z][\w-]*)+\b")

# Adjudicated project story identities, NOT a generic 'important nouns' rule.
# These are supported by the screenplay discoveries/reset variation and the
# review's explicit identity contract, independently of library availability.
STORY_IDENTITIES = {
    "dinosaur toy": {
        "reason": "defining_story_object",
        "source": "astra_review_of_my_comments.md:137,165,242,248",
        "evidence": "The dinosaur discovery identifies the cabin/reset story object; a rubber ball is not interchangeable.",
    },
    "toy car": {
        "reason": "defining_story_object",
        "source": "astra_review_of_my_comments.md:114,215-219; screenplay corridor/reset",
        "evidence": "The toy car's sharp tail fin is the repeated near-miss/injury detail; preserve the parent identity.",
    },
}


def _words(text):
    return [m.group().lower().replace("’", "'") for m in _TOKEN.finditer(text)]


def _name(text):
    return re.sub(r"^(?:the|a|an)\s+", "", text.strip(), flags=re.I).lower()


def _span(text, start, end, kind, **extra):
    return {"requirement": text[start:end], "kind": kind,
            "source": "setup_instructions", "source_span": [start, end],
            "description": text[start:end], **extra}


def entity_names(assets=(), characters=()):
    """Vocabulary for entity KIND, not candidate discovery or binding."""
    names = {}
    for asset in assets:
        if asset.get("kind") != "character":
            continue
        for label in [asset.get("name", "")] + list(asset.get("aliases") or []):
            base = re.split(r"\s+[—–-]\s+|\s*\(", label)[0]
            if base:
                names[_name(base)] = "character"
    for name in characters:
        if name.strip():
            names[_name(name)] = "character"
    # Audited singular of the collective, NOT a fuzzy substring/singularizer.
    if "others" in names:
        names["other"] = "character"
    return names


def extract_mentions(text, names=None):
    """Return bounded typed mentions and non-readiness parser diagnostics.

    Longest adjacent noun compounds are retained. Possessive complements and
    material quantities are relationships, not truncation/exclusion triggers.
    Unsupported spans remain kind=unknown with their exact source evidence.
    """
    names = names or {}
    mentions, diagnostics = [], []
    quotes = [(m.start(), m.end()) for m in _QUOTED.finditer(text)]
    covered = []

    def add(start, end, kind, **attrs):
        if start >= end or any(a <= start and end <= b for a, b in covered):
            return
        mentions.append(_span(text, start, end, kind, **attrs))
        covered.append((start, end))

    # Explicit whole/part and material/quantity constructions take precedence.
    # Possessive parts retain the whole/part relation, not a made-up fin,
    # chamber or muzzle asset. Parent nouns and characters use separate kinds.
    parent_words = sorted({w for w, k in LEXICON.items() if k == "prop"} | set(names), key=len, reverse=True)
    parent_pattern = "|".join(re.escape(w) for w in parent_words)
    part_pattern = "|".join(re.escape(w) for w, k in LEXICON.items()
                            if k in {"prop_detail", "character_detail", "appearance_detail"})
    part_re = re.compile(
        r"\b((?:(?:same|recurring|distinctive)\s+)?(?:toy\s+)?(?:" + parent_pattern + r"))['’]s\s+"
        r"((?:[\w-]+\s+){0,3}?((?:tail[- ]fin)|(?:" + part_pattern + r")))\b", re.I)
    for m in part_re.finditer(text):
        parent_kind = names.get(_name(m.group(1)), "prop")
        detail_kind = "character_detail" if parent_kind == "character" else "prop_detail"
        add(m.start(1), m.end(2), detail_kind, parent=m.group(1),
            part=m.group(3), part_description=m.group(2), parent_kind=parent_kind)
    for m in re.finditer(r"\b(?:a|one)\s+(drop|pool|smear)\s+of\s+(blood|oil|water)\b", text, re.I):
        add(m.start(1), m.end(2), "material_detail", quantity=m.group(1), material=m.group(2))
    # An explicitly labelled member is not interchangeable with the rest of
    # its collection. Keep the named tape and the generic tapes separate.
    for m in re.finditer(r"\bone\s+labeled\s+['\"‘“]([^'\"’”]+)['\"’”]", text, re.I):
        words = _words(m.group(1))
        kind = "prop" if words and LEXICON.get(words[-1]) == "prop" else "unknown"
        add(m.start(1), m.end(1), kind, named=True, label=m.group(1),
            relationship="labelled_member", quantity="one")

    for match in _START.finditer(text):
        start = match.end()
        if any(a <= start < b for a, b in quotes + covered):
            continue
        boundary = _BOUNDARY.search(text, start)
        end = boundary.start() if boundary else len(text)
        chunk = text[start:end].strip()
        if not chunk:
            continue
        if chunk.lower().startswith(("title ", "one labeled ")):
            diagnostics.append({"source_span": [start, end], "reason": "text_policy_or_label"})
            continue
        model = re.search(r"\b(?:Ford F-250|Toyota Corolla|Corolla|F-250)\b", chunk)
        if model:
            add(start + model.start(), start + model.end(), "prop", named=True)
            continue
        # Match known character labels before common noun heads (The Other is
        # a character; 'Other' inside a transformed Waif label is not an alias).
        label = next((n for n in sorted(names, key=len, reverse=True)
                      if re.match(re.escape(n) + r"\b", chunk, re.I)
                      and LEXICON.get(_words(n)[-1]) != "prop"), None)
        if label:
            add(start, start + len(label), "character")
            continue
        tokens = list(_TOKEN.finditer(chunk))
        found = [(i, LEXICON[t.group().lower()]) for i, t in enumerate(tokens)
                 if t.group().lower() in LEXICON]
        if found:
            i, kind = found[0]
            # Noun compounds: 'toy car', 'cassette recorder', 'door handle'.
            while i + 1 < len(tokens) and tokens[i + 1].group().lower() in LEXICON:
                i += 1
                kind = LEXICON[tokens[i].group().lower()]
            local_end = tokens[i].end()
            phrase = chunk[:local_end]
            if _PHYSICAL_FRAME.search(phrase):
                kind = "prop"
            # Possessive parent phrases keep the body/appearance detail but
            # are not standalone props (Ben's face, toy's bright colors).
            attrs = {}
            if kind == "prop_detail" and i > 0:
                parent_end = tokens[i - 1].end()
                if any(LEXICON.get(t.group().lower()) == "prop" for t in tokens[:i]):
                    attrs = {"parent": chunk[:parent_end], "parent_kind": "prop",
                             "part": tokens[i].group(), "relationship": "part_of"}
            owner = re.match(r"(.+?)['’]s\s+(.+)", phrase)
            if owner:
                attrs = {"parent": owner.group(1), "part": owner.group(2)}
                if kind == "camera":
                    kind = "appearance_detail"
            add(start, start + local_end, kind, **attrs)
            diagnostics.append({"source_span": [start, end], "reason": "bounded_by_semantic_head", "head": tokens[i].group()})
        else:
            # An interrupted adjective list isn't a noun or an extraction gap.
            # A suffix alone cannot prove abstraction (document, garment).
            words = _words(chunk)
            if words and all(w in _ADJECTIVES for w in words):
                add(start, start + len(chunk), "abstract")
            else:
                add(start, start + len(chunk), "unknown")

    for m in _COMPOUNDS.finditer(text):
        if not any(a <= m.start() < b for a, b in quotes + covered):
            add(m.start(), m.end(), "prop_detail" if "fin" in m.group().lower() else "prop")

    # Bare physical heads ("into bed", "holds a recorder and tapes") also
    # receive coverage. Do not interpret the contents of lettering as objects.
    for m in _TOKEN.finditer(text):
        if any(a <= m.start() < b for a, b in quotes + covered):
            continue
        word = m.group().lower()
        if LEXICON.get(word) != "prop":
            continue
        previous = _words(text[:m.start()])
        if previous and (previous[-1] in {"he", "she", "they", "it"} or previous[-1] in names):
            diagnostics.append({"source_span": [m.start(), m.end()], "reason": "predicate_not_nominal"})
            continue
        # Bare nouns are deliberately not expanded backward over predicates.
        add(m.start(), m.end(), "prop")

    # Proper names go through the SAME classification contract as common nouns.
    for m in _PROPER.finditer(text):
        if any(a <= m.start() < b or a < m.end() <= b for a, b in quotes + covered):
            continue
        phrase = m.group()
        if (phrase.isupper() or _name(phrase) in names
                or _words(phrase)[0] in {"over", "from", "both", "behind", "beside", "towards", "inside"}):
            continue
        if any(w in LEXICON for w in _words(phrase)):
            continue
        # Named makes/models have physical identity semantics. Capitalisation
        # alone does not establish a prop (unknown named entities get review).
        kind = "prop" if re.match(r"(?:Toyota|Ford)\s+", phrase) else "unknown"
        add(m.start(), m.end(), kind, named=True)

    # Already-delimited single model names are an identity, too.
    for m in re.finditer(r"\b(?:Corolla|F-250)\b", text):
        if not any(a <= m.start() < b for a, b in covered):
            add(m.start(), m.end(), "prop", named=True)

    mentions.sort(key=lambda r: r["source_span"])
    # A title belongs to the nearest preceding book mention, not every book in
    # its sentence/frame. This also supports the next-sentence cover in 0330.
    for title in re.finditer(r"\btitle(?:d)?\s+['\"‘“]([^'\"’”]+)", text, re.I):
        owner = next((m for m in reversed(mentions)
                      if m["source_span"][1] <= title.start()
                      and re.search(r"\b(?:book|volume|thesis)\b", m["requirement"], re.I)), None)
        if owner:
            owner["title_evidence"] = {"reason": "explicit_title", "source": "setup_instructions",
                                       "source_span": [title.start(), title.end()], "evidence": title.group()}
    # Keep an explicit attachment to the preceding body surface. Do not guess
    # the referent of 'her' when several people are present in the frame.
    for i, mention in enumerate(mentions):
        if mention["kind"] == "character_detail" and "tattoo" in mention["requirement"].lower():
            surface = next((m for m in reversed(mentions[:i])
                            if m["kind"] == "character_detail"), None)
            if surface:
                mention["parent_mention"] = surface["requirement"]
                mention["parent_source_span"] = surface["source_span"]
                mention["relationship"] = "mark_on_body_surface"
    return mentions, diagnostics


def identity_evidence(mention, text, legacy=()):
    """Establish identity need BEFORE any canon candidate search.

    Handling, focus, foreground/background position and noun count are never
    evidence here. A canon text source is an explicit historical designation,
    not a library availability test; compatible kind and full terms are needed.
    """
    phrase = (mention.get("parent") or mention["requirement"]
              if mention["kind"] == "prop_detail" else mention["requirement"])
    normalized = _name(phrase)
    evidence = []
    for name, rule in STORY_IDENTITIES.items():
        if re.search(r"\b" + re.escape(name) + r"s?\b", normalized):
            evidence.append(dict(rule))
    start, end = mention["source_span"]
    # Scope continuity to THIS nominal, never the whole focus sentence.
    prefix = text[max(0, start - 25):start]
    suffix = text[end:end + 90]
    if re.search(r"\b(?:same|recurring|identifiable|distinctive)\b", normalized) or re.search(
            r"\b(?:same|recurring|identifiable|distinctive)\s+$", prefix, re.I) or re.match(
                r"\s+(?:seen earlier|from the previous scene|must match)\b", suffix, re.I):
        evidence.append({"reason": "explicit_continuity", "source": "setup_instructions",
                         "evidence": text[max(0, start - 25):end + 90]})
    if mention.get("named") and mention["kind"] == "prop" or re.search(r"\b(?:Toyota Corolla|Ford F-250|Corolla|F-250)\b", phrase):
        evidence.append({"reason": "explicit_named_identity", "source": "setup_instructions", "evidence": phrase})
    if mention["kind"] == "character":
        evidence.append({"reason": "named_character", "source": "setup_instructions", "evidence": phrase})
    if mention.get("title_evidence"):
        evidence.append(mention["title_evidence"])
    kind = mention.get("parent_kind", mention["kind"])
    terms = [w for w in _words(phrase) if w not in {"the", "a", "an", "small", "slender", "brown", "old", "new"}]
    for designation in legacy:
        if designation.get("kind") == kind and terms and all(
                re.search(r"\b" + re.escape(w) + r"\b", designation["name"], re.I)
                for w in terms):
            evidence.append({"reason": "explicit_legacy_identity_designation", "source": "canon_text_sources",
                             "evidence": designation["name"]})
    return evidence


def classify_mentions(mentions, text, legacy=()):
    inventory, details, issues = [], [], []
    seen = set()
    for mention in mentions:
        r = dict(mention)
        key = (r["requirement"].lower(), r["kind"])
        if key in seen:
            continue
        seen.add(key)
        kind = r["kind"]
        if kind in {"camera", "abstract", "lighting", "setting", "appearance_detail"} or (
                kind == "character_detail" and not re.search(r"\btattoos?\b", r["requirement"], re.I)):
            details.append(r)
            continue
        r["requirement_id"] = "mention_%d_%d" % tuple(r["source_span"])
        # An exact, explicitly typed historical designation can settle an
        # unfamiliar noun. Merely finding a library name cannot do so.
        if kind == "unknown":
            declarations = [d for d in legacy if _name(d["name"]) == _name(r["requirement"])]
            kinds = {d["kind"] for d in declarations}
            if len(kinds) == 1 and next(iter(kinds)) in {"prop", "character", "location"}:
                kind = r["kind"] = next(iter(kinds))
                r["classification_evidence"] = declarations
        r["identity_evidence"] = identity_evidence(r, text, legacy)
        r["critical"] = None if kind == "unknown" else bool(r["identity_evidence"])
        r["status"] = "pending"
        r["disposition"] = "canonical_identity" if r["critical"] else "classification_review" if r["critical"] is None else "shot_local_description"
        if r["critical"] is None:
            issues.append({"requirement_id": r["requirement_id"], "mention": r["requirement"],
                           "source_span": r["source_span"], "reason": "unclassified_entity_or_coverage",
                           "evidence": text[r["source_span"][0]:r["source_span"][1]],
                           "impact": "Cannot determine whether this mention needs a physical or identity-bearing depiction."})
        inventory.append(r)
    return inventory, issues, details


def inventory_from_text(text, *, assets=(), characters=(), legacy=()):
    mentions, diagnostics = extract_mentions(text, entity_names(assets, characters))
    inventory, issues, details = classify_mentions(mentions, text, legacy)
    return inventory, issues, details, diagnostics
