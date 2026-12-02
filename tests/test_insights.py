"""Phase 2: Mine Board (orders heard during the live) and Live Recap."""

from __future__ import annotations

import json

from app.models import Clip, ClipStatus, Product, Transcript
from app.services import insights_service as ins


def _seg(t, text, length=3.0):
    return {"start": float(t), "end": float(t) + length, "text": text}


# Lines modelled on a real Taglish shoe live
LIVE = [
    _seg(270, "Okay guys, code court is next, 190 pesos lang."),
    _seg(380, "Hanggang 10 po yung size niya."),
    _seg(384, "Ate JC, confirm size 7."),
    _seg(390, "JC, confirm size 7."),  # repeated confirmation, same order
    _seg(820, "Atalaya confirm for active size nine."),
    _seg(1500, "Ate Enelra size 9 mens."),
    _seg(1502, "Confirm po."),
    _seg(1640, "At Eleya, Leya, 9.5. Confirm."),
    _seg(1700, "Ati edit confirm po size 10 brown."),
    _seg(1800, "Confirm."),  # bare confirm: nothing to record
    _seg(1900, "Thank you sa lahat ng nag-mine!"),
]


def test_claims_from_taglish_confirmations():
    claims = ins.extract_claims(LIVE)
    got = [(c.buyer, c.size) for c in claims]
    assert got == [("JC", "7"), ("Atalaya", "9"), ("Enelra", "9 men's"), ("Eleya", "9.5"), ("Edit", "10")]
    assert claims[0].item == "Code Court" and claims[0].price == "₱190"
    assert "Brown" in claims[-1].item
    assert all(c.confidence == "high" for c in claims)


def test_catalog_product_and_listed_price_win():
    product = Product(name="Elite Active", aliases="active", price_text="₱600")
    claims = ins.extract_claims([_seg(10, "Atalaya confirm for active size nine.")], [product])
    assert claims[0].item == "Elite Active" and claims[0].price == "₱600"


def test_chat_mine_comments_become_claims():
    chat = [{"time": 33, "user": "maria_22", "text": "mine size 8 po"}, {"time": 40, "user": "x", "text": "ganda!"}]
    claims = ins.extract_claims([], [], chat)
    assert len(claims) == 1 and claims[0].buyer == "maria_22" and claims[0].size == "8"
    assert claims[0].source == "chat" and claims[0].confidence == "check"


def test_unclear_claims_are_marked_check():
    claims = ins.extract_claims([_seg(5, "7.5 women's confirm.")])
    assert claims[0].buyer == "?" and claims[0].confidence == "check"


def test_buyer_messages_and_csv():
    claims = ins.extract_claims(LIVE)
    msgs = {m["buyer"]: m["text"] for m in ins.buyer_messages(claims, shop="Snowtee")}
    assert "Hi JC!" in msgs["JC"] and "Code Court size 7 ₱190" in msgs["JC"] and "Total: ₱190" in msgs["JC"]
    csv = ins.claims_csv(claims, {claims[0].key: "paid"})
    lines = csv.strip().splitlines()
    assert lines[0].startswith("time,buyer") and "6:24,JC" in lines[1] and ",paid," in lines[1]


def test_recap_counts_and_tips():
    claims = ins.extract_claims(LIVE)
    clips = [Clip(start_time=380, end_time=400, title="JC mines Court", score=8.5)]
    recap = ins.live_recap(LIVE, 2000, [], claims, None, clips)
    assert recap["claims"] == 5 and recap["buyers"] == 5
    assert recap["top_sizes"][0][0] in {"9", "7", "9.5", "10"}
    assert [p["name"] for p in recap["products"]] == [] or recap["products"][0]["name"].startswith("Code")
    assert recap["talk_ratio"] < 0.55 and any("quiet" in t for t in recap["tips"])
    assert recap["best"][0].title == "JC mines Court"


# ------------------------------------------------------------------ pages ---


def _with_live(fresh_db, project):
    fresh_db.add(Transcript(project_id=project.id, transcript_text="x", segments_json=json.dumps(LIVE),
                            srt_path="", origin="manual"))
    fresh_db.commit()
    fresh_db.refresh(project)


def test_mine_board_page_edit_and_csv(client, fresh_db, project):
    assert "Find clips" in client.get(f"/projects/{project.id}/orders").text  # nothing to read yet
    _with_live(fresh_db, project)
    page = client.get(f"/projects/{project.id}/orders").text
    assert "Atalaya" in page and "Enelra" in page and "Messages to send" in page
    key = ins.extract_claims(LIVE)[1].key
    client.post(f"/projects/{project.id}/orders/update", data={"key": key, "buyer": "Atalaya Cruz"})
    client.post(f"/projects/{project.id}/orders/update", data={"key": key, "status": "paid"})
    fresh_db.refresh(project)
    assert json.loads(project.orders_json)[key] == {"buyer": "Atalaya Cruz", "status": "paid"}
    resp = client.get(f"/projects/{project.id}/orders.csv")
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    assert "Atalaya Cruz" in resp.text and ",paid," in resp.text


def test_cancelled_orders_leave_the_messages(client, fresh_db, project):
    _with_live(fresh_db, project)
    key = ins.extract_claims(LIVE)[0].key
    client.post(f"/projects/{project.id}/orders/update", data={"key": key, "status": "cancelled"})
    page = client.get(f"/projects/{project.id}/orders").text
    assert "Hi JC!" not in page


def test_recap_page_and_project_links(client, fresh_db, project):
    assert "Find clips" in client.get(f"/projects/{project.id}/recap").text
    _with_live(fresh_db, project)
    page = client.get(f"/projects/{project.id}/recap").text
    assert "Tips for your next live" in page and "Most-asked sizes" in page
    detail = client.get(f"/projects/{project.id}").text
    assert f"/projects/{project.id}/orders" in detail and f"/projects/{project.id}/recap" in detail
