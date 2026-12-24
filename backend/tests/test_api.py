import pytest
from sqlalchemy import inspect

from app.database import engine
from app.models.lead import ResearchResult
from app.services.email_sender import EmailSendError
from app.services.scraper import ScrapeError, assert_public

NEW = {"companyName": "Acme Dental", "website": "acme-dental.example", "industry": "Healthcare", "location": "Pune",
       "size": "11–50", "summary": "Books appointments by phone", "founderName": "Dr Acme", "contactEmail": "hi@acme.example",
       "opportunities": ["Booking app"]}


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/health").json() == {"status": "ok"}


def test_api_prefixed_routes(client):
    response = client.get("/api/leads?limit=2")

    assert response.status_code == 200
    assert len(response.json()) <= 2


def test_list_has_test_fixtures_and_total_header(client):
    res = client.get("/leads?limit=2")
    assert res.status_code == 200 and len(res.json()) <= 2
    assert int(res.headers["X-Total-Count"]) >= 6


def test_create_get_and_status_update(client):
    created = client.post("/leads", json=NEW).json()
    assert created["status"] == "New" and created["score"] > 0
    assert client.get(f"/leads/{created['id']}").json()["companyName"] == "Acme Dental"
    moved = client.patch(f"/leads/{created['id']}/status", json={"status": "Won"}).json()
    assert moved["status"] == "Won"
    parts = client.get(f"/leads/{created['id']}/score").json()["parts"]
    assert sum(p["max"] for p in parts) == 100


def test_missing_lead_is_404(client):
    assert client.get("/leads/nope").status_code == 404


def test_bulk_delete_removes_selected_lead_and_its_emails(client):
    leads = client.get("/leads?limit=2").json()
    lead_id, keep_id = leads[0]["id"], leads[1]["id"]
    email = client.post(f"/ai/email/{lead_id}").json()

    response = client.post("/leads/bulk-delete", json={"leadIds": [lead_id]})

    assert response.status_code == 200 and response.json() == {"deleted": 1}
    assert client.get(f"/leads/{lead_id}").status_code == 404
    assert client.get(f"/leads/{keep_id}").status_code == 200
    assert all(item["id"] != email["id"] for item in client.get("/emails").json())


def test_enrich_updates_researched_industry(client, monkeypatch):
    lead = client.post("/leads", json=NEW).json()
    monkeypatch.setattr("app.routes.ai.research_company", lambda website: ResearchResult(
        company_name="Acme Dental", website=website, industry="Dental care", summary="Updated summary", source="ai"))

    response = client.post(f"/ai/enrich/{lead['id']}")

    assert response.status_code == 200
    assert response.json()["industry"] == "Dental care"
    assert response.json()["summary"] == "Updated summary"


def test_research_api_returns_location(client, monkeypatch):
    monkeypatch.setattr("app.routes.ai.research_company", lambda website: ResearchResult(
        company_name="Acme Dental", website=website, industry="Healthcare",
        location="Pune, Maharashtra, India", source="heuristic"))

    response = client.post("/ai/research", json={"website": "https://acme.example"})

    assert response.status_code == 200
    assert response.json()["location"] == "Pune, Maharashtra, India"


def test_scoring_weights_must_total_100(client):
    weights = client.get("/settings/scoring").json()
    bad = {**weights, "industry": weights["industry"] + 5}
    assert client.put("/settings/scoring", json=bad).status_code == 422
    assert client.put("/settings/scoring", json=weights).status_code == 200


def test_email_lifecycle(client, monkeypatch):
    lead_id = client.post("/leads", json=NEW).json()["id"]
    email = client.post(f"/ai/email/{lead_id}").json()
    assert email["subject"] and email["body"] and email["sent"] is False
    patched = client.patch(f"/emails/{email['id']}", json={"subject": "Hello"}).json()
    assert patched["sent"] is False and patched["subject"] == "Hello"
    monkeypatch.setattr("app.routes.emails.send_email", lambda *args: None)
    sent = client.post(f"/emails/{email['id']}/send")
    assert sent.status_code == 200 and sent.json()["sent"] is True
    assert client.get(f"/leads/{lead_id}").json()["status"] == "Contacted"
    assert client.post(f"/emails/{email['id']}/send").status_code == 409
    assert any(e["id"] == email["id"] for e in client.get("/emails").json())
    assert client.delete(f"/emails/{email['id']}").status_code == 204


def test_email_timestamp_column_fits_utc_microseconds(client):
    columns = {column["name"]: column["type"] for column in inspect(engine).get_columns("emails")}

    assert columns["created_at"].length >= 32


def test_email_send_failure_keeps_draft_unsent(client, monkeypatch):
    lead_id = client.post("/leads", json=NEW).json()["id"]
    email = client.post(f"/ai/email/{lead_id}").json()
    monkeypatch.setattr("app.routes.emails.send_email", lambda *args: (_ for _ in ()).throw(EmailSendError("SMTP unavailable")))

    response = client.post(f"/emails/{email['id']}/send")

    assert response.status_code == 503
    saved = next(item for item in client.get("/emails").json() if item["id"] == email["id"])
    assert saved["sent"] is False
    assert client.get(f"/leads/{lead_id}").json()["status"] == "New"


def test_email_sent_state_cannot_be_changed_without_sending(client):
    lead_id = client.post("/leads", json=NEW).json()["id"]
    email = client.post(f"/ai/email/{lead_id}").json()

    response = client.patch(f"/emails/{email['id']}", json={"sent": True})

    assert response.status_code == 422
    saved = next(item for item in client.get("/emails").json() if item["id"] == email["id"])
    assert saved["sent"] is False


def test_email_send_requires_lead_contact_address(client):
    lead = client.post("/leads", json={**NEW, "contactEmail": ""}).json()
    email = client.post(f"/ai/email/{lead['id']}").json()

    response = client.post(f"/emails/{email['id']}/send")

    assert response.status_code == 422


def test_regenerate_email_returns_different_fallback(client, monkeypatch):
    monkeypatch.setattr("app.services.email_gen.ask_json", lambda *args, **kwargs: None)
    lead = client.post("/leads", json=NEW).json()

    first = client.post(f"/ai/email/{lead['id']}").json()
    second = client.post(f"/ai/email/{lead['id']}").json()

    assert first["id"] == second["id"]
    assert (first["subject"], first["body"]) != (second["subject"], second["body"])
    drafts = [email for email in client.get("/emails").json()
              if email["leadId"] == lead["id"] and not email["sent"]]
    assert len(drafts) == 1 and drafts[0]["id"] == second["id"]


def test_regeneration_keeps_sent_email_and_replaces_unsent_draft(client, monkeypatch):
    monkeypatch.setattr("app.services.email_gen.ask_json", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.routes.emails.send_email", lambda *args: None)
    lead = client.post("/leads", json=NEW).json()
    sent = client.post(f"/ai/email/{lead['id']}").json()
    assert client.post(f"/emails/{sent['id']}/send").status_code == 200

    draft = client.post(f"/ai/email/{lead['id']}").json()
    emails = [email for email in client.get("/emails").json() if email["leadId"] == lead["id"]]

    assert draft["id"] != sent["id"]
    assert len(emails) == 2
    assert next(email for email in emails if email["id"] == sent["id"])["sent"] is True
    assert next(email for email in emails if email["id"] == draft["id"])["sent"] is False


def test_discover_creates_scored_leads_and_skips_duplicates(client, monkeypatch):
    places = [{"title": "Bright Smiles", "website": "https://www.brightsmiles.example",
               "category": "Dental clinic", "address": "Pune, India", "snippet": "Family dental practice"},
              {"title": "Acme Dental Again", "website": "https://acme-dental.example/contact"}]
    monkeypatch.setattr("app.routes.discover.search_places", lambda *a: places)
    def fail_if_researched(*args, **kwargs):
        pytest.fail("lead discovery must not wait for website scraping")
    monkeypatch.setattr("app.services.ai_research.research_company", fail_if_researched)
    res = client.post("/discover", json={"industry": "dentists", "location": "Pune", "limit": 5})
    assert res.status_code == 201
    names = [l["companyName"] for l in res.json()]
    assert names == ["Bright Smiles"]  # the Acme site already exists as a lead
    lead = res.json()[0]
    assert lead["industry"] == "Dental clinic"
    assert lead["location"] == "Pune, India"
    assert lead["summary"] == "Family dental practice"


def test_discover_without_search_key_gives_clear_error(client, monkeypatch):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    res = client.post("/discover", json={"industry": "dentists", "location": "Pune"})
    assert res.status_code == 503 and "SERPER_API_KEY" in res.json()["detail"]


@pytest.mark.parametrize("url", ["http://127.0.0.1", "http://localhost", "http://10.0.0.5"])
def test_private_addresses_are_rejected(url):
    with pytest.raises(ScrapeError):
        assert_public(url)
