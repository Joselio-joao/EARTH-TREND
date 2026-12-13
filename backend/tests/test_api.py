"""Testes HTTP com o TestClient do FastAPI. Só correm se o fastapi e o httpx estiverem instalados."""
import tempfile
import unittest
import shutil
from pathlib import Path

try:
    from fastapi.testclient import TestClient
    HAVE_API = True
except Exception:          # fastapi ou httpx em falta
    HAVE_API = False

from app.config import Settings
from tests.test_service import PAYLOAD, FakeLoader
from app.security import rate_limiter


@unittest.skipUnless(HAVE_API, "fastapi e httpx não estão instalados (pip install -r requirements-dev.txt)")
class Api(unittest.TestCase):
    def setUp(self):
        rate_limiter.clear()
        from app.main import create_app
        self.create_app = create_app
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name), database_url='sqlite+pysqlite:///:memory:')
        shutil.copytree(Path(__file__).parents[1] / "data" / "regions", self.settings.regions_dir)
        self.client = TestClient(create_app(self.settings, loader=FakeLoader()))
        registered = self.client.post('/auth/register', json={'email':'owner@example.org','password':'a-secure-test-password'})
        self.assertEqual(registered.status_code, 200, registered.text)
        self.client.headers.update({'Authorization':'Bearer ' + registered.json()['access_token']})

    def tearDown(self):
        self.tmp.cleanup()

    def test_catalogue_endpoints(self):
        self.assertEqual(self.client.get("/health").json()["status"], "ok")
        datasets = {d["id"]: d for d in self.client.get("/datasets").json()["datasets"]}
        self.assertTrue(datasets["gpm_imerg_monthly"]["ready"])
        regions = {r["id"]: r for r in self.client.get("/regions").json()["regions"]}
        self.assertTrue(regions["angola"]["ready"])
        self.assertEqual(self.client.get("/").json()["docs"], "/docs")

    def test_full_flow(self):
        r = self.client.post("/analyze", json=PAYLOAD)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        rid = body["id"]
        self.assertEqual(body["trend"]["direction"], "increasing")
        self.assertEqual(self.client.get("/results/" + rid).json()["id"], rid)
        self.assertEqual(self.client.get("/results/%s/map" % rid).json()["unit"], "mm/ano")
        self.assertEqual(self.client.get("/results").status_code, 200)
        private_result = self.client.get("/results/" + rid)
        self.assertEqual(private_result.json()["id"], rid)
        self.assertIn("no-store", private_result.headers.get("cache-control", ""))
        csv = self.client.get("/results/%s/series.csv" % rid)
        self.assertTrue(csv.headers["content-type"].startswith("text/csv"))
        self.assertIn("attachment", csv.headers["content-disposition"])
        html = self.client.get("/report/" + rid)
        self.assertTrue(html.headers["content-type"].startswith("text/html"))
        self.assertIn("<svg", html.text)
        self.assertIn("## Limitações", self.client.get("/report/%s?format=md" % rid).text)
        self.assertEqual(self.client.get("/report/%s?format=pdf" % rid).status_code, 422)

    def test_private_results_are_not_visible_to_another_account(self):
        created = self.client.post("/analyze", json=PAYLOAD)
        self.assertEqual(created.status_code, 200, created.text)
        result_id = created.json()["id"]
        second = TestClient(self.client.app)
        registered = second.post("/auth/register", json={
            "email":"second@example.org", "password":"another-secure-test-password"})
        self.assertEqual(registered.status_code, 200, registered.text)
        second.headers.update({"Authorization":"Bearer " + registered.json()["access_token"]})
        self.assertEqual(second.get("/results/" + result_id).status_code, 404)
        self.assertEqual(second.get("/results/" + result_id + "/map").status_code, 404)
        self.assertEqual(second.get("/results").json()["results"], [])

    def test_analysis_requires_an_authenticated_account(self):
        anonymous = TestClient(self.client.app)
        response = anonymous.post("/analyze", json=PAYLOAD)
        self.assertEqual(response.status_code, 401)

    def test_map_preview_requires_an_authenticated_account(self):
        anonymous = TestClient(self.client.app)
        response = anonymous.get("/maps/preview", params={
            "dataset_id": "gpm_imerg_monthly", "region_id": "angola",
            "start": "2015", "end": "2024",
        })
        self.assertEqual(response.status_code, 401)

    def test_map_preview_returns_image_for_authenticated_account(self):
        self.client.app.state.service.map_preview = lambda payload: (
            b"fake-png", {"id": payload["dataset_id"]}, {"name": "Angola"}
        )
        response = self.client.get("/maps/preview", params={
            "dataset_id": "gpm_imerg_monthly", "region_id": "angola",
            "start": "2015", "end": "2024",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"fake-png")
        self.assertEqual(response.headers["content-type"], "image/png")
        self.assertEqual(response.headers["x-earthtrend-map-source"], "Google Earth Engine")
        self.assertIn("private", response.headers["cache-control"])

    def test_analysis_rate_limit_returns_retry_after(self):
        self.client.app.state.service.analyze = lambda payload, owner_id=None: {"status": "ok"}
        for _ in range(10):
            self.assertEqual(self.client.post("/analyze", json=PAYLOAD).status_code, 200)
        limited = self.client.post("/analyze", json=PAYLOAD)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["detail"]["code"], "rate_limit_exceeded")
        self.assertTrue(limited.headers.get("retry-after"))

    def test_trend_map_flow(self):
        r = self.client.post("/analyze", json=dict(PAYLOAD, include_trend_map=True))
        self.assertEqual(r.status_code, 200, r.text)
        rid = r.json()["id"]
        trend_map = self.client.get("/results/%s/trend-map" % rid)
        self.assertEqual(trend_map.status_code, 200)
        self.assertEqual(trend_map.json()["directions"][0][0], "increasing")

    def test_trend_map_requires_explicit_request(self):
        r = self.client.post("/analyze", json=PAYLOAD)
        rid = r.json()["id"]
        self.assertEqual(self.client.get("/results/%s/trend-map" % rid).status_code, 404)

    def test_years_can_be_sent_as_numbers(self):
        self.assertEqual(self.client.post("/analyze", json=dict(PAYLOAD, start=2005, end=2024)).status_code, 200)

    def test_errors_have_a_json_body_with_a_code(self):
        r = self.client.post("/analyze", json=dict(PAYLOAD, region_id="atlantida"))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (404, "region_not_found"))
        r = self.client.post("/analyze", json=dict(PAYLOAD, bbox={"lat_min": -10, "lat_max": -9, "lon_min": 14, "lon_max": 15}))
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (422, "invalid_request"))
        self.assertEqual(self.client.post("/analyze", json={"region_id": "angola"}).status_code, 422)
        self.assertEqual(self.client.post("/analyze", json=dict(PAYLOAD, alpha=0.9)).status_code, 422)
        self.assertEqual(self.client.get("/results/" + "0" * 32).status_code, 404)
        self.assertEqual(self.client.get("/results/..%2F..%2Fetc%2Fpasswd").status_code, 404)

    def test_without_data_the_server_says_409(self):
        client = TestClient(self.create_app(self.settings))        # carregador real, pasta vazia
        registered = client.post('/auth/register', json={'email':'other@example.org','password':'a-secure-test-password'})
        client.headers.update({'Authorization':'Bearer ' + registered.json()['access_token']})
        r = client.post("/analyze", json=PAYLOAD)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (409, "earth_engine_not_configured"))

    def test_cors_only_for_the_known_origins(self):
        ok = self.client.get("/health", headers={"Origin": "https://joselio-joao.github.io"})
        self.assertEqual(ok.headers.get("access-control-allow-origin"), "https://joselio-joao.github.io")
        bad = self.client.get("/health", headers={"Origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", bad.headers)


if __name__ == "__main__":
    unittest.main()
