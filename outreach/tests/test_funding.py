"""Financing tests; all HTTP used here is mocked."""
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx

from acquisitions import funding
from webui.app import app


class FundingTest(unittest.TestCase):
    def test_cash_seller_and_credit_not_conflated(self):
        p = funding.inputs({"price":"75000", "valuation":"80000", "cash":"5000", "seller":"10000",
                            "credit":"560", "min_credit":"600", "min_cash_pct":"10", "min_collateral":"1"})
        d = funding.deal(p)
        self.assertEqual(d["gap"], Decimal(60000))
        self.assertEqual(d["value_gap"], Decimal(-5000))
        self.assertEqual(funding.quoted_checks(p), ["Credit: below entered minimum", "Cash down: below entered minimum",
                                                     "Collateral equity: missing input"])
        self.assertTrue(any("50,000" in x for row in funding.catalog(p) if row["name"] == "SBA Microloan" for x in row["reasons"]))

    def test_input_and_location(self):
        for values in [{"credit":"NaN"}, {"price":"0"}, {"price":"99", "seller":"100"},
                       {"credit":"200"}, {"revenue":"Infinity"}, {"months":"1.2"}]:
            with self.subTest(values=values), self.assertRaises(ValueError):
                funding.inputs(values)
        rows = funding.catalog(funding.inputs({"state":"TN","county":"Knox","kind":"loan","rural":"no"}))
        self.assertFalse(any(row["state"] == "MI" for row in rows))
        self.assertTrue(all(row["kind"] == "loan" for row in rows))
        self.assertEqual(next(x["fit"] for x in rows if x["name"].startswith("USDA")), "Outside stated area")

    def test_federal_payload_contains_no_private_fields_and_details_escape(self):
        requests = []
        client_type = httpx.Client

        def handle(request):
            body = json.loads(request.content)
            requests.append(body)
            if str(request.url).endswith("/search2"):
                return httpx.Response(200, json={"errorcode":0, "data":{
                    "hitCount":15, "oppHits":[{"id":"42","title":"Federal test","oppStatus":"posted",
                                             "closeDate":"01/10/2027"}]}})
            return httpx.Response(200,json={"errorcode":0,"data":{"synopsis":{
                "synopsisDesc":"<b>Eligible project</b> &lt;img src=x&gt;", "costSharing":True,
                "applicantTypes":[{"description":"Small businesses"}]}}})

        with patch.object(funding.httpx, "Client", side_effect=lambda **kw: client_type(transport=httpx.MockTransport(handle), **kw)):
            with app.test_client() as c:
                r = c.post("/acquisitions/funding",data={"action":"federal:2", "topic":"energy",
                           "price":"94321","cash":"1234","credit":"456","county":"Manistee"})
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.headers["Cache-Control"], "no-store")
                self.assertIn(b"Small businesses",r.data)
                self.assertIn(b"01/10/2027",r.data)
                self.assertIn(b"&lt;img",r.data)
                self.assertNotIn(b"<img src=x>",r.data)
        self.assertEqual(requests[0]["keyword"],"energy efficiency")
        self.assertEqual(requests[0]["startRecordNum"],12)
        self.assertNotRegex(json.dumps(requests),"94321|1234|456|Manistee")
        self.assertEqual(requests[1],{"opportunityId":42})

    def test_route_guards_clear_and_offline(self):
        with app.test_client() as c, patch.object(funding,"federal",side_effect=httpx.ReadTimeout("fixture")) as f:
            self.assertEqual(c.get("/acquisitions/funding",base_url="http://remote.example").status_code,403)
            self.assertEqual(c.post("/acquisitions/funding",headers={"Origin":"https://remote.example"}).status_code,403)
            self.assertEqual(c.post("/acquisitions/funding",data={"credit":"900"}).status_code,400)
            self.assertIn(b"SBA 7(a)",c.post("/acquisitions/funding",data={"kind":"loan"}).data)
            f.assert_not_called()
            self.assertIn(b"Grants.gov did not return results",c.post("/acquisitions/funding",data={"action":"federal:1"}).data)
            self.assertNotIn(b'value="560"',c.get("/acquisitions/funding").data)


if __name__ == "__main__":
    unittest.main()
