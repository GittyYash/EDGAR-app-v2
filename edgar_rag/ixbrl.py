"""Deterministic Inline XBRL extraction: contexts, units, facts and where each fact sits in the document.

The filing is parsed as XML with lxml (EDGAR iXBRL documents are well-formed XHTML), so tag and
attribute names keep their namespaces. Nothing here is guessed: a fact whose context, unit, concept
prefix or transform can't be resolved keeps parse_status="unresolved" and a reason.

Per fact we keep both the XBRL meaning and the document location:
  meaning   concept, context (entity, period, dimensions), unit, value, decimals, scale, sign, format
  location  document-order number `n`, element id, DOM path, section ("Item 8. ..."), table / row / column,
            the row label and its group header (e.g. "Net sales:" above "Services"), hidden or visible
  structure the parent fact for nested facts, the continuation chain, footnotes

Values follow the Inline XBRL rules, in this order:
  displayed text -> transform (format) -> x 10^scale -> negated when sign="-"
Parentheses in the displayed text never make a value negative; only sign="-" does.
"""

import hashlib
import re
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

from lxml import etree

from edgar_rag.ixt import TransformError, apply_transform, normalize_space
from edgar_rag.parsing import is_value

PARSER_VERSION = "ixbrl-1"

IX = "http://www.xbrl.org/2013/inlineXBRL"
XBRLI = "http://www.xbrl.org/2003/instance"
XBRLDI = "http://xbrl.org/2006/xbrldi"
XHTML = "http://www.w3.org/1999/xhtml"
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
ISO4217 = "http://www.xbrl.org/2003/iso4217"

FACT_TAGS = (f"{{{IX}}}nonFraction", f"{{{IX}}}nonNumeric")
BLOCK_TAGS = {"p", "div", "td", "th", "li", "h1", "h2", "h3", "h4", "h5", "h6"}
ITEM_RE = re.compile(r"^\s*item\s*\d{1,2}[a-c]?\b", re.IGNORECASE)
HIDDEN_STYLE_RE = re.compile(r"-sec-ix-hidden\s*:\s*([^;\s]+)")
DEI_FIELDS = ["DocumentType", "DocumentPeriodEndDate", "DocumentFiscalYearFocus", "DocumentFiscalPeriodFocus",
              "CurrentFiscalYearEndDate", "EntityCentralIndexKey", "EntityRegistrantName", "AmendmentFlag"]


def local(el):
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def namespace(el):
    return etree.QName(el).namespace if isinstance(el.tag, str) else ""


def resolve_qname(el, text):
    """'us-gaap:Revenues' -> ('us-gaap:Revenues', namespace URI) using the prefixes in scope at `el`.
    Returns (qname, None) when the prefix is not declared."""
    text = (text or "").strip()
    prefix, _, name = text.rpartition(":")
    return text, el.nsmap.get(prefix or None)


# ---------------------------------------------------------------- values
def numeric_value(text, fmt_ns, fmt_local, scale, sign):
    """Displayed text -> exact Decimal value, applying transform, scale and sign (in that order)."""
    if fmt_local:
        lexical = apply_transform(fmt_ns, fmt_local, text)
    else:
        lexical = normalize_space(text)   # no format: the text must already be a plain number
    try:
        value = Decimal(lexical)
    except InvalidOperation:
        raise TransformError(f"not a number after transform: {lexical!r}") from None
    value = value.scaleb(int(scale or 0))
    return -value if sign == "-" else value


def decimal_to_text(value):
    """Exact, non-exponent text for a Decimal: Decimal('1.234E+11') -> '123400000000'."""
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def round_to_decimals(value, decimals):
    if decimals in (None, "", "INF"):
        return value
    return value.quantize(Decimal(1).scaleb(-int(decimals)), rounding=ROUND_HALF_EVEN)


# ---------------------------------------------------------------- contexts and units
def parse_date(text):
    text = (text or "").strip()[:10]
    return date.fromisoformat(text).isoformat() if text else None


def parse_context(ctx):
    context = {"context_id": ctx.get("id"), "entity_scheme": None, "entity_id": None, "period_type": None,
               "start_date": None, "end_date": None, "duration_days": None, "dimensions": [],
               "parse_status": "ok", "reason": None}
    identifier = ctx.find(f"{{{XBRLI}}}entity/{{{XBRLI}}}identifier")
    if identifier is not None:
        context["entity_scheme"] = identifier.get("scheme")
        context["entity_id"] = (identifier.text or "").strip()

    period = ctx.find(f"{{{XBRLI}}}period")
    try:
        if period is None:
            raise ValueError("no period")
        instant = period.find(f"{{{XBRLI}}}instant")
        if instant is not None:
            context.update(period_type="instant", end_date=parse_date(instant.text))
        elif period.find(f"{{{XBRLI}}}forever") is not None:
            context["period_type"] = "forever"
        else:
            start = parse_date(period.findtext(f"{{{XBRLI}}}startDate"))
            end = parse_date(period.findtext(f"{{{XBRLI}}}endDate"))
            # XBRL end dates are inclusive, so a 52-week year spans 364 days.
            days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
            context.update(period_type="duration", start_date=start, end_date=end, duration_days=days)
    except ValueError as error:
        context.update(parse_status="unresolved", reason=f"bad period: {error}")

    # Dimensions may sit in the entity segment or in the scenario.
    for container in ctx.iter(f"{{{XBRLI}}}segment", f"{{{XBRLI}}}scenario"):
        for member in container:
            if not isinstance(member.tag, str):
                continue
            axis, axis_ns = resolve_qname(member, member.get("dimension"))
            if local(member) == "explicitMember":
                value, value_ns = resolve_qname(member, member.text)
                dim = {"axis": axis, "member": value, "dim_type": "explicit", "typed_value": None}
                if axis_ns is None or value_ns is None:
                    context.update(parse_status="unresolved", reason=f"undeclared prefix in {axis}={value}")
            elif local(member) == "typedMember":
                typed = normalize_space(" ".join(member.itertext()))
                dim = {"axis": axis, "member": None, "dim_type": "typed", "typed_value": typed}
            else:
                context.update(parse_status="unresolved", reason=f"non-dimensional segment content <{local(member)}>")
                continue
            context["dimensions"].append(dim)
    context["dims_key"] = dims_key(context["dimensions"])
    return context


def dims_key(dimensions):
    """Canonical text for a set of dimensions; '' means no dimensions (the default member / total)."""
    parts = [f"{d['axis']}={d['member'] if d['dim_type'] == 'explicit' else 'typed:' + str(d['typed_value'])}"
             for d in dimensions]
    return ";".join(sorted(parts))


def measure_name(el, text):
    qname, uri = resolve_qname(el, text)
    local_name = qname.rpartition(":")[2]
    if uri == ISO4217:
        return f"iso4217:{local_name}"
    if uri == XBRLI:
        return f"xbrli:{local_name}"
    return qname


def parse_unit(unit):
    def measures(parent):
        return sorted(measure_name(m, m.text) for m in parent.iter(f"{{{XBRLI}}}measure"))

    divide = unit.find(f"{{{XBRLI}}}divide")
    if divide is not None:
        numerator = measures(divide.find(f"{{{XBRLI}}}unitNumerator"))
        denominator = measures(divide.find(f"{{{XBRLI}}}unitDenominator"))
        measure = "*".join(numerator) + "/" + "*".join(denominator)
    else:
        numerator, denominator = measures(unit), []
        measure = "*".join(numerator)
    status = "ok" if numerator else "unresolved"
    return {"unit_id": unit.get("id"), "measure": measure, "parse_status": status,
            "reason": None if numerator else "unit has no measure"}


# ---------------------------------------------------------------- document locations
class TableIndex:
    """Row / column / label lookups for table cells, cached per table."""

    def __init__(self):
        self.tables = {}     # table element -> document-order number
        self.rows = {}       # table element -> [tr, ...] (nested tables excluded)
        self.labels = {}     # tr -> (label, has_values)

    def add_table(self, table):
        self.tables[table] = len(self.tables)

    def table_rows(self, table):
        if table not in self.rows:
            self.rows[table] = [tr for tr in table.iter(f"{{{XHTML}}}tr") if nearest(tr, "table") is table]
        return self.rows[table]

    def row_info(self, tr):
        """(label, has_values): the row's first text cell that is not a number, and whether it has numbers."""
        if tr not in self.labels:
            label, has_values = "", False
            for cell in tr:
                if local(cell) not in ("td", "th"):
                    continue
                text = normalize_space("".join(cell.itertext()))
                if not text or text in ("$", "%", ")", "(", "—", "-"):
                    continue
                if is_value(text):
                    has_values = True
                elif not label:
                    label = text
            self.labels[tr] = (label, has_values)
        return self.labels[tr]

    def locate(self, el):
        """Table number, row, grid column, row label and group header for a fact inside a table cell."""
        cell = nearest(el, "td", "th")
        table = nearest(el, "table")
        if cell is None or table is None:
            return {}
        tr = cell.getparent()
        rows = self.table_rows(table)
        if tr not in rows:
            return {"table_n": self.tables.get(table)}
        column = 0
        for sibling in tr:
            if sibling is cell:
                break
            if local(sibling) in ("td", "th"):
                span = sibling.get("colspan", "1")
                column += int(span) if span.isdigit() else 1
        row_n = rows.index(tr)
        label, _ = self.row_info(tr)
        group = ""
        for previous in reversed(rows[max(0, row_n - 40):row_n]):
            previous_label, previous_values = self.row_info(previous)
            if previous_label and not previous_values:
                if not re.fullmatch(r"[\d\s,]+|(19|20)\d\d.*", previous_label):
                    group = previous_label
                break
        return {"table_n": self.tables.get(table), "row_n": row_n, "col_n": column,
                "row_label": label[:300], "row_group": group[:200]}


def nearest(el, *names):
    """The nearest ancestor (or el itself) that is an XHTML element with one of these local names."""
    while el is not None:
        if isinstance(el.tag, str) and namespace(el) == XHTML and local(el) in names:
            return el
        el = el.getparent()
    return None


def block_text(el):
    block = el
    while block is not None and not (namespace(block) == XHTML and local(block) in BLOCK_TAGS):
        block = block.getparent()
    return normalize_space("".join((block if block is not None else el).itertext()))


def scan_document(root):
    """One pass in document order: the section heading in force at each fact, the tables, and
    visible elements that stand in for hidden facts (style '-sec-ix-hidden: <fact id>')."""
    sections, twins, tables = {}, {}, TableIndex()
    current = None
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag in FACT_TAGS:
            sections[el] = current
        elif namespace(el) == XHTML and local(el) == "table":
            tables.add_table(el)
        style = el.get("style")
        if style and "-sec-ix-hidden" in style:
            match = HIDDEN_STYLE_RE.search(style)
            if match:
                twins[match.group(1)] = el
        if el.text and ITEM_RE.match(el.text):
            heading = block_text(el)
            if len(heading) <= 200:          # a heading, not a sentence that mentions an Item
                current = heading[:150]
    return sections, twins, tables


# ---------------------------------------------------------------- text of non-numeric facts
def fact_text(el):
    """Text content of a fact or continuation, leaving out ix:exclude parts."""
    parts = [el.text or ""]
    for child in el:
        if isinstance(child.tag, str) and child.tag != f"{{{IX}}}exclude":
            parts.append(fact_text(child))
        parts.append(child.tail or "")
    return "".join(parts)


def follow_continuations(start_id, continuations):
    """[continuation elements] for a continuedAt chain, and an error text for a missing link or a cycle."""
    chain, seen, next_id = [], set(), start_id
    while next_id:
        if next_id in seen:
            return chain, f"continuation cycle at {next_id}"
        seen.add(next_id)
        element = continuations.get(next_id)
        if element is None:
            return chain, f"missing continuation {next_id}"
        chain.append(element)
        next_id = element.get("continuedAt")
    return chain, None


# ---------------------------------------------------------------- facts
def semantic_key(fact, context, unit):
    """Facts with equal keys report the same thing (possibly in several places of the document)."""
    parts = [fact["concept"], f"{context['entity_scheme']}#{context['entity_id']}", context["period_type"],
             context["start_date"] or "", context["end_date"] or "", context["dims_key"],
             unit["measure"] if unit else "", fact.get("lang") or ""]
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:16]


def classify_duplicates(facts):
    """{semantic_key: (canonical fact n, status)} with status single / complete / consistent / inconsistent.

    complete    same value and same decimals
    consistent  numeric values agree once rounded to the least precise decimals
    inconsistent anything else (kept, flagged, never silently resolved)
    The canonical fact is the most precise one; ties go to the first visible occurrence.
    """
    groups = {}
    for fact in facts:
        if fact["parse_status"] == "ok" and fact["semantic_key"]:
            groups.setdefault(fact["semantic_key"], []).append(fact)
    result = {}
    for key, group in groups.items():
        def precision(f):
            d = f["decimals"]
            return float("inf") if d in (None, "", "INF") else int(d)
        best = sorted(group, key=lambda f: (-precision(f), f["hidden"], f["n"]))[0]
        if len(group) == 1:
            status = "single"
        elif group[0]["kind"] == "numeric":
            values = [Decimal(f["value"]) for f in group]
            if len(set(values)) == 1 and len({f["decimals"] for f in group}) == 1:
                status = "complete"
            else:
                least = min(group, key=precision)["decimals"]
                rounded = {round_to_decimals(v, least) for v in values}
                status = "consistent" if len(rounded) == 1 else "inconsistent"
        else:
            texts = {normalize_space(f["value"] or "") for f in group}
            status = "complete" if len(texts) == 1 else "inconsistent"
        result[key] = (best["n"], status)
    return result


def extract(path_or_bytes):
    """Parse one iXBRL document. Returns a dict with dei, contexts, units, facts, footnotes, relationships."""
    parser = etree.XMLParser(huge_tree=True, remove_comments=True)
    if isinstance(path_or_bytes, bytes):
        root = etree.fromstring(path_or_bytes, parser)
    else:
        root = etree.parse(str(path_or_bytes), parser).getroot()
    tree = root.getroottree()

    contexts = {c["context_id"]: c for c in map(parse_context, root.iter(f"{{{XBRLI}}}context"))}
    units = {u["unit_id"]: u for u in map(parse_unit, root.iter(f"{{{XBRLI}}}unit"))}
    continuations = {c.get("id"): c for c in root.iter(f"{{{IX}}}continuation")}
    sections, twins, tables = scan_document(root)
    default_lang = next((el.get(XML_LANG) for el in root.iter(f"{{{IX}}}references") if el.get(XML_LANG)),
                        root.get(XML_LANG))

    elements = list(root.iter(*FACT_TAGS))
    number_of = {el: n for n, el in enumerate(elements)}
    # Which fact owns each continuation (so facts nested in a continuation get the right parent).
    owner_of_continuation = {}
    for el in elements:
        if el.get("continuedAt"):
            for part in follow_continuations(el.get("continuedAt"), continuations)[0]:
                owner_of_continuation[part] = number_of[el]

    facts = []
    for n, el in enumerate(elements):
        facts.append(extract_fact(n, el, contexts, units, continuations, number_of, owner_of_continuation,
                                  sections, twins, tables, tree, default_lang))

    duplicates = classify_duplicates(facts)
    for fact in facts:
        canonical, status = duplicates.get(fact["semantic_key"], (None, None))
        fact["duplicate_status"] = status
        fact["is_canonical"] = canonical == fact["n"]

    footnotes, relationships = extract_footnotes(root, continuations)
    id_to_n = {f["element_id"]: f["n"] for f in facts if f["element_id"]}
    fact_footnotes = [(id_to_n[src], dst, arcrole) for src, dst, arcrole in relationships if src in id_to_n]

    dei = {}
    for fact in facts:
        prefix, _, name = fact["concept"].partition(":")
        context = contexts.get(fact["context_id"])
        if prefix == "dei" and name in DEI_FIELDS and name not in dei and context and not context["dims_key"]:
            dei[name] = fact["value"]
    return {"parser_version": PARSER_VERSION, "dei": dei, "contexts": contexts, "units": units,
            "facts": facts, "footnotes": footnotes, "fact_footnotes": fact_footnotes}


def extract_fact(n, el, contexts, units, continuations, number_of, owner_of_continuation,
                 sections, twins, tables, tree, default_lang):
    numeric = local(el) == "nonFraction"
    concept, concept_ns = resolve_qname(el, el.get("name"))
    fact = {
        "n": n, "element_id": el.get("id"), "kind": "numeric" if numeric else "nonnumeric",
        "concept": concept, "concept_ns": concept_ns, "context_id": el.get("contextRef"),
        "unit_id": el.get("unitRef"), "decimals": el.get("decimals"), "scale": el.get("scale"),
        "sign": el.get("sign"), "format": el.get("format"), "escape": el.get("escape") == "true",
        "is_nil": el.get(XSI_NIL) == "true", "lang": None, "value": None, "display_text": "",
        "continuation_ids": [], "parent_n": None, "hidden": False, "section": sections.get(el),
        "dom_path": tree.getpath(el), "parse_status": "ok", "reason": None,
    }
    problems = []

    # Nesting: the closest enclosing fact, directly or through a continuation it owns.
    ancestor = el.getparent()
    while ancestor is not None:
        if ancestor in number_of and local(ancestor) == "nonNumeric":
            fact["parent_n"] = number_of[ancestor]
            break
        if ancestor in owner_of_continuation:
            fact["parent_n"] = owner_of_continuation[ancestor]
            break
        ancestor = ancestor.getparent()
    fact["hidden"] = any(a.tag == f"{{{IX}}}hidden" for a in el.iterancestors())

    # Where it shows in the document; hidden facts use their visible stand-in, if there is one.
    location_el = el
    if fact["hidden"] and fact["element_id"] in twins:
        location_el = twins[fact["element_id"]]
        fact["section"] = sections.get(location_el) or section_before(location_el, sections)
        fact["visible_path"] = tree.getpath(location_el)
    fact.update(tables.locate(location_el))

    if concept_ns is None:
        problems.append(f"undeclared prefix in concept {concept!r}")
    context = contexts.get(fact["context_id"])
    if context is None:
        problems.append(f"missing context {fact['context_id']!r}")
    elif context["parse_status"] != "ok":
        problems.append(f"context {fact['context_id']}: {context['reason']}")
    unit = units.get(fact["unit_id"]) if numeric else None
    if numeric and unit is None:
        problems.append(f"missing unit {fact['unit_id']!r}")

    fmt_ns = fmt_local = None
    if fact["format"]:
        prefix, _, fmt_local = fact["format"].rpartition(":")
        fmt_ns = el.nsmap.get(prefix or None)
    fact["format_ns"] = fmt_ns

    text = fact_text(el)
    if not numeric and el.get("continuedAt"):
        chain, error = follow_continuations(el.get("continuedAt"), continuations)
        fact["continuation_ids"] = [c.get("id") for c in chain]
        text += "".join(" " + fact_text(c) for c in chain)
        if error:
            problems.append(error)
    fact["display_text"] = normalize_space(text) if numeric else text

    if fact["is_nil"]:
        fact["parse_status"] = "nil"
    else:
        try:
            if numeric:
                visible = fact["display_text"] or normalize_space("".join(location_el.itertext()))
                value = numeric_value(visible, fmt_ns, fmt_local, fact["scale"], fact["sign"])
                fact["value"] = decimal_to_text(value)
            else:
                lang = el.get(XML_LANG)
                ancestor = el
                while lang is None and ancestor is not None:
                    lang = ancestor.get(XML_LANG)
                    ancestor = ancestor.getparent()
                fact["lang"] = lang or default_lang
                fact["value"] = (apply_transform(fmt_ns, fmt_local, text) if fmt_local
                                 else normalize_space(text) if not fact["escape"] else text.strip())
        except TransformError as error:
            problems.append(str(error))

    if problems:
        fact["parse_status"], fact["reason"] = "unresolved", "; ".join(problems)
    fact["semantic_key"] = semantic_key(fact, context, unit) if context and (unit or not numeric) else None
    return fact


def section_before(el, sections):
    """Section of the nearest fact element before `el` in document order (for hidden-fact stand-ins)."""
    for previous in el.itersiblings(preceding=True):
        for candidate in previous.iter(*FACT_TAGS):
            if candidate in sections:
                return sections[candidate]
    parent = el.getparent()
    return section_before(parent, sections) if parent is not None else None


def extract_footnotes(root, continuations):
    footnotes = {}
    for note in root.iter(f"{{{IX}}}footnote"):
        text = fact_text(note)
        if note.get("continuedAt"):
            chain, _ = follow_continuations(note.get("continuedAt"), continuations)
            text += "".join(" " + fact_text(c) for c in chain)
        footnotes[note.get("id")] = normalize_space(text)
    relationships = []
    for rel in root.iter(f"{{{IX}}}relationship"):
        arcrole = rel.get("arcrole", "http://www.xbrl.org/2003/arcrole/fact-footnote")
        for source in (rel.get("fromRefs") or "").split():
            for target in (rel.get("toRefs") or "").split():
                relationships.append((source, target, arcrole))
    return footnotes, relationships
