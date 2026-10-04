"""Taxonomy layer: concepts, labels, roles and relationships from a filing's own schema and linkbases.

Files come from download_xbrl.py (data/xbrl/<TICKER>/<FORM>/<ACCESSION>/):
  <name>.xsd              extension concepts (type, period type, balance) and role definitions;
                          newer filings may also embed their linkbases here
  *_lab.xml               labels (the company's own wording, also for standard us-gaap concepts)
  *_pre.xml / *_cal.xml / *_def.xml   presentation / calculation / definition relationships
  FilingSummary.xml       report names and menu categories (Statements, Notes, Details, ...)

This is kept apart from the HTML layout on purpose: presentation relationships say how concepts are
organised in the taxonomy, which is not the same as where the HTML shows them.
Only the filing's own files are read; the base us-gaap taxonomy is not downloaded, so standard
concepts get labels only where the company's label linkbase provides them.
"""

import re
from pathlib import Path

from lxml import etree

from edgar_rag.fact_store import TAXONOMY_TABLES, delete_rows

LINK = "http://www.xbrl.org/2003/linkbase"
XLINK = "http://www.w3.org/1999/xlink"
XSD = "http://www.w3.org/2001/XMLSchema"
XBRLI = "http://www.xbrl.org/2003/instance"

EXTENDED_LINKS = {"labelLink": "label", "presentationLink": "presentation",
                  "calculationLink": "calculation", "definitionLink": "definition"}
SKIPPED_LABEL_ROLES = {"documentation", "definitionGuidance", "commentaryGuidance"}


def x(name):
    return f"{{{XLINK}}}{name}"


def concept_from_href(href, ids):
    """'...us-gaap-2024.xsd#us-gaap_Revenues' -> 'us-gaap:Revenues' (ids maps extension element ids)."""
    fragment = href.rpartition("#")[2]
    if fragment in ids:
        return ids[fragment]
    prefix, _, name = fragment.partition("_")
    return f"{prefix}:{name}" if name else fragment


def read_schema(path):
    """(concepts, ids, roles) from an extension schema."""
    root = etree.parse(str(path)).getroot()
    target = root.get("targetNamespace")
    prefix = next((p for p, uri in root.nsmap.items() if uri == target and p), None)
    concepts, ids = [], {}
    for element in root.iter(f"{{{XSD}}}element"):
        name = element.get("name")
        if not name:
            continue
        element_id = element.get("id") or ""
        own_prefix = element_id[: -len(name) - 1] if element_id.endswith("_" + name) else prefix
        concept = f"{own_prefix}:{name}"
        if element_id:
            ids[element_id] = concept
        concepts.append({"concept": concept, "data_type": element.get("type"),
                         "period_type": element.get(f"{{{XBRLI}}}periodType"),
                         "balance": element.get(f"{{{XBRLI}}}balance"),
                         "abstract": int(element.get("abstract") == "true"),
                         "substitution_group": element.get("substitutionGroup")})
    roles = {}
    for role in root.iter(f"{{{LINK}}}roleType"):
        definition = (role.findtext(f"{{{LINK}}}definition") or "").strip()
        roles[role.get("roleURI")] = {"definition": definition, "category": role_category(definition)}
    return concepts, ids, roles


def role_category(definition):
    """'0000004 - Statement - CONSOLIDATED BALANCE SHEETS' -> 'Statement'."""
    parts = [p.strip() for p in definition.split(" - ")]
    return parts[1] if len(parts) >= 3 else None


def read_linkbase(root, ids):
    """(labels, relationships) from every extended link in an XML tree (a linkbase or a schema)."""
    labels, relationships = [], []
    for link in root.iter(*(f"{{{LINK}}}{name}" for name in EXTENDED_LINKS)):
        kind = EXTENDED_LINKS[etree.QName(link).localname]
        role_uri = link.get(x("role"))
        locators, resources = {}, {}
        for child in link:
            if not isinstance(child.tag, str):
                continue
            name = etree.QName(child).localname
            if name == "loc":
                locators.setdefault(child.get(x("label")), []).append(concept_from_href(child.get(x("href")), ids))
            elif name == "label":
                role = (child.get(x("role")) or "").rpartition("/")[2]
                text = re.sub(r"\s+", " ", "".join(child.itertext())).strip()
                resources.setdefault(child.get(x("label")), []).append(
                    (role, child.get("{http://www.w3.org/XML/1998/namespace}lang"), text))
        for arc in link:
            if not isinstance(arc.tag, str) or not etree.QName(arc).localname.endswith("Arc"):
                continue
            sources, targets = locators.get(arc.get(x("from")), []), arc.get(x("to"))
            arcrole = arc.get(x("arcrole")) or ""
            if kind == "label":
                for concept in sources:
                    for role, lang, text in resources.get(targets, []):
                        if role not in SKIPPED_LABEL_ROLES:
                            labels.append((concept, role, lang, text))
                continue
            for parent in sources:
                for child in locators.get(targets, []):
                    relationships.append((kind, role_uri, arcrole.rpartition("/")[2], parent, child,
                                          float(arc.get("order") or 0),
                                          float(arc.get("weight")) if arc.get("weight") else None,
                                          (arc.get("preferredLabel") or "").rpartition("/")[2] or None))
    return labels, relationships


def read_filing_summary(path):
    """{role URI: (long name, menu category)} from FilingSummary.xml."""
    root = etree.parse(str(path)).getroot()
    reports = {}
    for report in root.iter("Report"):
        role = report.findtext("Role")
        if role:
            reports[role] = ((report.findtext("LongName") or "").strip(), report.findtext("MenuCategory"))
    return reports


def taxonomy_files(folder):
    folder = Path(folder)
    schemas = sorted(folder.glob("*.xsd"))
    linkbases = [p for p in sorted(folder.glob("*.xml"))
                 if p.name != "FilingSummary.xml" and not p.name.endswith("_htm.xml")]
    summary = folder / "FilingSummary.xml"
    return schemas, linkbases, summary if summary.exists() else None


def load_taxonomy(conn, accession, folder):
    """Replace the filing's taxonomy rows with what the downloaded files contain. Returns counts,
    or None when the folder has no schema (nothing downloaded)."""
    schemas, linkbases, summary = taxonomy_files(folder)
    if not schemas:
        return None
    concepts, ids, roles = [], {}, {}
    for path in schemas:
        schema_concepts, schema_ids, schema_roles = read_schema(path)
        concepts += schema_concepts
        ids.update(schema_ids)
        roles.update(schema_roles)
    labels, relationships = [], []
    for path in schemas + linkbases:     # schemas too: linkbases may be embedded in them
        found_labels, found_relationships = read_linkbase(etree.parse(str(path)).getroot(), ids)
        labels += found_labels
        relationships += found_relationships
    if summary:
        for role_uri, (long_name, category) in read_filing_summary(summary).items():
            entry = roles.setdefault(role_uri, {"definition": long_name, "category": None})
            entry["category"] = entry["category"] or category

    delete_rows(conn, accession, TAXONOMY_TABLES)
    conn.executemany("INSERT OR REPLACE INTO concepts VALUES (?,?,?,?,?,?,?)",
                     [(accession, c["concept"], c["data_type"], c["period_type"], c["balance"], c["abstract"],
                       c["substitution_group"]) for c in concepts])
    conn.executemany("INSERT INTO labels VALUES (?,?,?,?,?)",
                     [(accession, *label) for label in set(labels)])
    conn.executemany("INSERT OR REPLACE INTO roles VALUES (?,?,?,?)",
                     [(accession, uri, r["definition"], r["category"]) for uri, r in roles.items()])
    conn.executemany("INSERT INTO relationships VALUES (?,?,?,?,?,?,?,?,?)",
                     [(accession, *rel) for rel in relationships])
    conn.execute("UPDATE filings SET taxonomy_loaded = 1 WHERE accession = ?", (accession,))
    conn.commit()
    return {"concepts": len(concepts), "labels": len(set(labels)), "roles": len(roles),
            "relationships": len(relationships)}


# ---------------------------------------------------------------- graph queries
def statement_concepts(conn, accession):
    """Concepts that appear in a presentation role categorised as a financial statement."""
    rows = conn.execute(
        "SELECT DISTINCT r.parent, r.child FROM relationships r JOIN roles o ON o.accession = r.accession "
        "AND o.role_uri = r.role_uri WHERE r.accession = ? AND r.kind = 'presentation' "
        "AND lower(o.category) IN ('statement', 'statements')", (accession,))
    return {concept for r in rows for concept in (r["parent"], r["child"])}


def calculation_children(conn, accession, concept):
    """[(child concept, weight, role)] of a summation (calculation linkbase)."""
    rows = conn.execute("SELECT child, weight, role_uri FROM relationships WHERE accession = ? "
                        "AND kind = 'calculation' AND parent = ? ORDER BY role_uri, ord", (accession, concept))
    return [(r["child"], r["weight"], r["role_uri"]) for r in rows]


def related_concepts(conn, accession, concept):
    """Parents and children of a concept in every relationship kind, for display."""
    related = {}
    for direction, mine, other in (("parent", "child", "parent"), ("child", "parent", "child")):
        for r in conn.execute(f"SELECT kind, arcrole, {other} AS other, weight FROM relationships "
                              f"WHERE accession = ? AND {mine} = ?", (accession, concept)):
            related.setdefault(r["kind"], set()).add((direction, r["arcrole"], r["other"], r["weight"]))
    return {kind: sorted(values, key=str) for kind, values in related.items()}


def dimension_defaults(conn, accession):
    """{axis: default member} from definition 'dimension-default' arcs."""
    rows = conn.execute("SELECT parent, child FROM relationships WHERE accession = ? AND kind = 'definition' "
                        "AND arcrole = 'dimension-default'", (accession,))
    return {r["parent"]: r["child"] for r in rows}
