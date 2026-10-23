import tempfile
import unittest
from pathlib import Path

from singine.lambda_request import DEFAULT_VOCAB, execute_request, load_taxonomy


SILKPAGE_LAYOUT = """<layout>
  <toc page="index.xml" filename="index.html">
    <tocentry page="about/index.xml" dir="about" filename="index.html">
      <tocentry page="about/team.xml" dir="team" filename="index.html"/>
    </tocentry>
  </toc>
  <notoc page="sitemap.xml" dir="site/map" filename="index.html"/>
</layout>"""

LUTINO_DATASET = """<recurringGoodsAndServicesDataset version="0.1" scope="test">
  <countries><country id="BE"/></countries>
  <cities><city id="brussels" countryRef="BE"/></cities>
  <categories><category id="energy-utility"/></categories>
  <companies>
    <company id="engie"><name>Engie</name><originCity ref="brussels"/>
      <presence><market cityRef="brussels"/></presence></company>
  </companies>
</recurringGoodsAndServicesDataset>"""


def request_xml(source, lambda_concept, href, scheme="urn:sindoc:scheme:singine-request"):
    return (
        f'<singine-request kind="lambda" scheme="{scheme}">'
        f'<source concept="{source}"/><lambda concept="{lambda_concept}"/>'
        f'<input href="{href}"/></singine-request>'
    )


class LambdaRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "layout.xml").write_text(SILKPAGE_LAYOUT, encoding="utf-8")
        (self.dir / "dataset.xml").write_text(LUTINO_DATASET, encoding="utf-8")
        self.taxonomy = load_taxonomy(DEFAULT_VOCAB)

    def tearDown(self):
        self.tmp.cleanup()

    def run_request(self, *args, **kwargs):
        path = self.dir / "request.xml"
        path.write_text(request_xml(*args, **kwargs), encoding="utf-8")
        return execute_request(path, self.taxonomy)

    def test_silkpage_layout_index(self):
        response = self.run_request("urn:sindoc:source:silkpage", "urn:sindoc:lambda:silkpage-layout-index", "layout.xml")
        self.assertEqual(response.get("status"), "ok")
        pages = response.find("result/pages")
        self.assertEqual(pages.get("count"), "4")
        self.assertEqual([p.get("depth") for p in pages], ["0", "1", "2", "0"])
        self.assertEqual(pages[-1].get("in-toc"), "false")

    def test_lutino_dataset_index(self):
        response = self.run_request("urn:sindoc:source:lutino.io", "urn:sindoc:lambda:lutino-dataset-index", "dataset.xml")
        self.assertEqual(response.get("status"), "ok")
        dataset = response.find("result/dataset")
        self.assertEqual(dataset.get("companies"), "1")
        self.assertEqual(dataset.find("company").text, "Engie")

    def test_generic_lambda_accepts_both_sources(self):
        for source, href in (("silkpage", "layout.xml"), ("lutino.io", "dataset.xml")):
            response = self.run_request(f"urn:sindoc:source:{source}", "urn:sindoc:lambda:xml-outline", href)
            self.assertEqual(response.get("status"), "ok", source)

    def test_rejects_lambda_not_related_to_source(self):
        response = self.run_request("urn:sindoc:source:lutino.io", "urn:sindoc:lambda:silkpage-layout-index", "dataset.xml")
        self.assertEqual(response.get("status"), "rejected")
        self.assertIn("not skos:related", response.find("error").text)

    def test_rejects_unknown_concepts_and_scheme(self):
        response = self.run_request("urn:sindoc:source:nope", "urn:sindoc:concept:RequestSource", "missing.xml", scheme="urn:other")
        self.assertEqual(response.get("status"), "rejected")
        self.assertEqual(len(response.findall("error")), 4)

    def test_lambda_failure_on_wrong_input_shape(self):
        response = self.run_request("urn:sindoc:source:silkpage", "urn:sindoc:lambda:silkpage-layout-index", "dataset.xml")
        self.assertEqual(response.get("status"), "failed")


if __name__ == "__main__":
    unittest.main()
