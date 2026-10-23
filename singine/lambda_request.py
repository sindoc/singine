"""Execute lambdas from XML request files governed by a SKOS taxonomy.

A request looks like:

    <singine-request kind="lambda" scheme="urn:sindoc:scheme:singine-request">
      <source concept="urn:sindoc:source:silkpage"/>
      <lambda concept="urn:sindoc:lambda:silkpage-layout-index"/>
      <input href="path/to/layout.xml"/>
    </singine-request>

The request is validated against vocab/singine-request.skos.rdf, the lambda
named by the concept's skos:notation is applied to the input XML, and a
<singine-response kind="lambda-result"> is emitted.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set
from xml.etree import ElementTree as ET


RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
SKOS_NS = "http://www.w3.org/2004/02/skos/core#"

DEFAULT_VOCAB = Path(__file__).resolve().parent.parent / "vocab" / "singine-request.skos.rdf"
SCHEME_IRI = "urn:sindoc:scheme:singine-request"
SOURCE_ROOT = "urn:sindoc:concept:RequestSource"
LAMBDA_ROOT = "urn:sindoc:concept:Lambda"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── SKOS taxonomy ────────────────────────────────────────────────────────────

@dataclass
class Concept:
    iri: str
    label: str = ""
    notation: str = ""
    broader: Set[str] = field(default_factory=set)
    related: Set[str] = field(default_factory=set)


@dataclass
class Taxonomy:
    scheme: str
    concepts: Dict[str, Concept]

    def is_a(self, iri: str, ancestor: str) -> bool:
        seen: Set[str] = set()
        stack = [iri]
        while stack:
            current = stack.pop()
            if current == ancestor:
                return True
            if current in seen or current not in self.concepts:
                continue
            seen.add(current)
            stack.extend(self.concepts[current].broader)
        return False

    def narrower_of(self, ancestor: str) -> List[Concept]:
        return [c for c in self.concepts.values() if c.iri != ancestor and self.is_a(c.iri, ancestor)]


def load_taxonomy(path: Path) -> Taxonomy:
    root = ET.parse(path).getroot()
    about = f"{{{RDF_NS}}}about"
    resource = f"{{{RDF_NS}}}resource"
    scheme_el = root.find(f"{{{SKOS_NS}}}ConceptScheme")
    scheme = scheme_el.get(about, "") if scheme_el is not None else ""
    concepts: Dict[str, Concept] = {}
    for el in root.findall(f"{{{SKOS_NS}}}Concept"):
        iri = el.get(about, "")
        concept = Concept(
            iri=iri,
            label=(el.findtext(f"{{{SKOS_NS}}}prefLabel") or "").strip(),
            notation=(el.findtext(f"{{{SKOS_NS}}}notation") or "").strip(),
        )
        concept.broader = {b.get(resource, "") for b in el.findall(f"{{{SKOS_NS}}}broader")}
        concept.related = {r.get(resource, "") for r in el.findall(f"{{{SKOS_NS}}}related")}
        concepts[iri] = concept
    # skos:related is symmetric
    for concept in list(concepts.values()):
        for other in concept.related:
            if other in concepts:
                concepts[other].related.add(concept.iri)
    return Taxonomy(scheme=scheme, concepts=concepts)


# ── Lambdas (pure: input root element -> result element) ─────────────────────

def lambda_xml_outline(root: ET.Element) -> ET.Element:
    counts = Counter(el.tag for el in root.iter())
    result = ET.Element("outline", {"root": root.tag, "element-count": str(sum(counts.values()))})
    for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
        ET.SubElement(result, "element", {"tag": tag, "count": str(count)})
    return result


def lambda_silkpage_layout_index(root: ET.Element) -> ET.Element:
    if root.tag != "layout":
        raise ValueError(f"expected a SilkPage <layout> document, got <{root.tag}>")
    result = ET.Element("pages")

    def walk(parent: ET.Element, depth: int) -> None:
        for entry in parent.findall("tocentry"):
            ET.SubElement(result, "page", {
                "page": entry.get("page", ""),
                "dir": entry.get("dir", ""),
                "filename": entry.get("filename", ""),
                "in-toc": "true",
                "depth": str(depth),
            })
            walk(entry, depth + 1)

    for toc in root.findall("toc"):
        ET.SubElement(result, "page", {
            "page": toc.get("page", ""),
            "dir": "",
            "filename": toc.get("filename", ""),
            "in-toc": "true",
            "depth": "0",
        })
        walk(toc, 1)
    for notoc in root.findall("notoc"):
        ET.SubElement(result, "page", {
            "page": notoc.get("page", ""),
            "dir": notoc.get("dir", ""),
            "filename": notoc.get("filename", ""),
            "in-toc": "false",
            "depth": "0",
        })
    result.set("count", str(len(result)))
    return result


def lambda_lutino_dataset_index(root: ET.Element) -> ET.Element:
    if root.tag != "recurringGoodsAndServicesDataset":
        raise ValueError(f"expected a lutino.io <recurringGoodsAndServicesDataset>, got <{root.tag}>")
    companies = root.findall("companies/company")
    result = ET.Element("dataset", {
        "version": root.get("version", ""),
        "scope": root.get("scope", ""),
        "countries": str(len(root.findall("countries/country"))),
        "cities": str(len(root.findall("cities/city"))),
        "categories": str(len(root.findall("categories/category"))),
        "companies": str(len(companies)),
    })
    for company in companies:
        markets = company.findall("presence/market")
        item = ET.SubElement(result, "company", {
            "id": company.get("id", ""),
            "origin-city": (company.find("originCity").get("ref", "") if company.find("originCity") is not None else ""),
            "markets": str(len(markets)),
        })
        item.text = (company.findtext("name") or "").strip()
    return result


LAMBDAS: Dict[str, Callable[[ET.Element], ET.Element]] = {
    "xml-outline": lambda_xml_outline,
    "silkpage-layout-index": lambda_silkpage_layout_index,
    "lutino-dataset-index": lambda_lutino_dataset_index,
}


# ── Request validation and execution ─────────────────────────────────────────

@dataclass
class LambdaRequest:
    path: Path
    scheme: str
    source: str
    lambda_concept: str
    input_path: Optional[Path]


def parse_request(path: Path) -> LambdaRequest:
    root = ET.parse(path).getroot()
    source_el = root.find("source")
    lambda_el = root.find("lambda")
    input_el = root.find("input")
    href = input_el.get("href") if input_el is not None else None
    return LambdaRequest(
        path=path,
        scheme=root.get("scheme", "") if root.tag == "singine-request" and root.get("kind") == "lambda" else "",
        source=source_el.get("concept", "") if source_el is not None else "",
        lambda_concept=lambda_el.get("concept", "") if lambda_el is not None else "",
        input_path=(path.parent / href).resolve() if href else None,
    )


def validate_request(request: LambdaRequest, taxonomy: Taxonomy) -> List[str]:
    errors: List[str] = []
    if not request.scheme:
        errors.append('root must be <singine-request kind="lambda" scheme="...">')
    elif request.scheme != taxonomy.scheme:
        errors.append(f"scheme {request.scheme!r} does not match taxonomy scheme {taxonomy.scheme!r}")
    if request.source not in taxonomy.concepts:
        errors.append(f"source {request.source!r} is not a concept in the taxonomy")
    elif not taxonomy.is_a(request.source, SOURCE_ROOT):
        errors.append(f"source {request.source!r} is not narrower than {SOURCE_ROOT}")
    if request.lambda_concept not in taxonomy.concepts:
        errors.append(f"lambda {request.lambda_concept!r} is not a concept in the taxonomy")
    elif not taxonomy.is_a(request.lambda_concept, LAMBDA_ROOT):
        errors.append(f"lambda {request.lambda_concept!r} is not narrower than {LAMBDA_ROOT}")
    else:
        concept = taxonomy.concepts[request.lambda_concept]
        if request.source in taxonomy.concepts and request.source not in concept.related:
            errors.append(f"lambda {request.lambda_concept!r} is not skos:related to source {request.source!r}")
        if concept.notation not in LAMBDAS:
            errors.append(f"no lambda implementation registered for notation {concept.notation!r}")
    if request.input_path is None:
        errors.append("missing <input href=\"...\"/>")
    elif not request.input_path.is_file():
        errors.append(f"input file not found: {request.input_path}")
    return errors


def execute_request(path: Path, taxonomy: Taxonomy) -> ET.Element:
    response = ET.Element("singine-response", {"kind": "lambda-result", "request": str(path), "at": now_iso()})
    try:
        request = parse_request(path)
    except ET.ParseError as exc:
        response.set("status", "rejected")
        ET.SubElement(response, "error").text = f"request is not well-formed XML: {exc}"
        return response
    response.set("source", request.source)
    response.set("lambda", request.lambda_concept)
    errors = validate_request(request, taxonomy)
    if errors:
        response.set("status", "rejected")
        for message in errors:
            ET.SubElement(response, "error").text = message
        return response
    func = LAMBDAS[taxonomy.concepts[request.lambda_concept].notation]
    response.set("input", str(request.input_path))
    try:
        result = func(ET.parse(request.input_path).getroot())
    except (ET.ParseError, ValueError) as exc:
        response.set("status", "failed")
        ET.SubElement(response, "error").text = str(exc)
        return response
    response.set("status", "ok")
    ET.SubElement(response, "result").append(result)
    return response


def response_to_string(element: ET.Element) -> str:
    if hasattr(ET, "indent"):  # Python 3.9+
        ET.indent(element)
    return ET.tostring(element, encoding="unicode")


# ── CLI ──────────────────────────────────────────────────────────────────────

def run(requests: Sequence[str], vocab: str, output_dir: Optional[str]) -> int:
    taxonomy = load_taxonomy(Path(vocab).expanduser())
    out_dir = Path(output_dir).expanduser() if output_dir else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    exit_code = 0
    for item in requests:
        path = Path(item).expanduser().resolve()
        response = execute_request(path, taxonomy)
        if response.get("status") != "ok":
            exit_code = 2
        text = response_to_string(response)
        if out_dir:
            target = out_dir / f"{path.stem}.response.xml"
            target.write_text(text + "\n", encoding="utf-8")
            print(f"{response.get('status')}\t{path.name}\t{target}")
        else:
            print(text)
    return exit_code


def list_lambdas(vocab: str) -> int:
    taxonomy = load_taxonomy(Path(vocab).expanduser())
    for concept in sorted(taxonomy.narrower_of(LAMBDA_ROOT), key=lambda c: c.notation):
        sources = sorted(taxonomy.concepts[r].notation for r in concept.related if r in taxonomy.concepts)
        status = "ok" if concept.notation in LAMBDAS else "unimplemented"
        print(f"{concept.notation}\t{concept.iri}\tsources={','.join(sources)}\t{status}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Execute SKOS-governed lambdas from XML request files.")
    parser.add_argument("--vocab", default=str(DEFAULT_VOCAB))
    sub = parser.add_subparsers(dest="action")
    run_parser = sub.add_parser("run")
    run_parser.add_argument("requests", nargs="+")
    run_parser.add_argument("--output-dir")
    sub.add_parser("list")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.action == "run":
        return run(args.requests, args.vocab, args.output_dir)
    if args.action == "list":
        return list_lambdas(args.vocab)
    build_parser().print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
