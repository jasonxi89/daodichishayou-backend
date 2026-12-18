from datetime import timedelta

from sqlalchemy import select
from app.models import MealRoom
from app.services.trending import utc_now

BASE = "/api/meals"


def test_two_people_veto_privacy_and_expiry(client, db):
    first = {"kind": "duo", "foods": ["面", "饭", "饼"], "votes": [1, -1, 1]}
    r = client.post(BASE, json=first).json()
    url = BASE + "/" + r["code"]
    state = client.get(url)
    assert state.headers["cache-control"] == "no-store"
    assert not {"votes", "owner", "orders"}.intersection(state.json())
    assert client.post(url + "/reply", json={"votes": [1]}).status_code == 422
    assert client.post(url + "/reply", json={"votes": [-1, 1, 0]}).json()["result"] == ["饼"]
    assert client.post(url + "/reply", json={"votes": [0, 0, 0]}).status_code == 409
    assert client.delete(url).status_code == 403
    assert client.delete(url, headers={"X-Meal-Key": r["owner"]}).status_code == 200
    assert client.get(url).status_code == 410
    r = client.post(BASE, json=first).json()
    url = BASE + "/" + r["code"]
    assert client.post(url + "/reply", json={"votes": [-1, 1, -1]}).json()["result"] == []
    room = db.scalar(select(MealRoom))
    room.expires_at = utc_now() - timedelta(seconds=1)
    db.commit()
    assert client.get(url).status_code == 410


def test_family_multiple_edits_and_confirmation(client):
    r = client.post(BASE, json={"kind": "family", "foods": ["米饭", "青椒炒蛋"]}).json()
    url = BASE + "/" + r["code"]
    owner = {"X-Meal-Key": r["owner"]}
    assert client.post(url + "/reply", json={"order": [9]}).status_code == 422
    a = client.post(url + "/reply", json={"order": [0], "people": 2}).json()
    assert "orders" not in a
    assert (
        client.post(url + "/reply", json={"order": [1]}, headers={"X-Meal-Key": "wrong"}).status_code
        == 403
    )
    client.post(url + "/reply", json={"order": [1], "people": 2}, headers={"X-Meal-Key": a["guest"]})
    client.post(url + "/reply", json={"order": [0, 1]})
    assert client.get(url, headers=owner).json()["orders"] == [
        {"people": 2, "foods": ["青椒炒蛋"]},
        {"people": 1, "foods": ["米饭", "青椒炒蛋"]},
    ]
    assert client.post(url + "/close", json={"order": [0]}).status_code == 403
    revision = client.get(url, headers=owner).json()["revision"]
    assert (
        client.post(url + "/close", json={"order": [4], "revision": revision}, headers=owner).status_code
        == 409
    )
    assert client.post(url + "/close", json={"order": [1], "revision": revision}, headers=owner).json()[
        "closed"
    ]
    final = client.get(url).json()
    assert final["result"] == ["青椒炒蛋"]
    assert final["people"] == 3
    assert "orders" not in final
    assert client.post(url + "/reply", json={"order": [0]}).status_code == 409


def test_limits(client):
    assert client.post(BASE, json={"kind": "duo", "foods": ["A"]}).status_code == 422
    assert client.post(BASE, json={"kind": "family", "foods": ["A", "A"]}).status_code == 422
    r = client.post(BASE, json={"kind": "family", "foods": ["A"]}).json()
    for i in range(21):
        result = client.post(BASE + "/" + r["code"] + "/reply", json={"order": [0]})
        assert result.status_code == (409 if i == 20 else 200)


def test_retry_same_guest_then_change_requires_latest_revision(client):
    r = client.post(BASE, json={"kind": "family", "foods": ["番茄炒蛋", "青椒炒蛋"]}).json()
    url = BASE + "/" + r["code"]
    owner = {"X-Meal-Key": r["owner"]}
    token = client.get(url).json()["order_token"]
    payload = {"order": [0], "people": 2, "order_token": token}
    first = client.post(url + "/reply", json=payload).json()
    assert client.post(url + "/reply", json=payload).json()["guest"] == first["guest"]
    snapshot = client.get(url, headers=owner).json()
    assert snapshot["orders"] == [{"people": 2, "foods": ["番茄炒蛋"]}]
    client.post(
        url + "/reply", headers={"X-Meal-Key": first["guest"]}, json={"order": [1], "people": 6}
    ).raise_for_status()
    assert (
        client.post(
            url + "/close", headers=owner, json={"order": [0], "revision": snapshot["revision"]}
        ).status_code
        == 409
    )
    assert client.post(url + "/close", headers=owner, json={"order": [0]}).status_code == 409
    live = client.get(url, headers=owner).json()
    final = client.post(
        url + "/close", headers=owner, json={"order": [1], "revision": live["revision"]}
    ).json()
    assert final["result"] == ["青椒炒蛋"] and final["people"] == 6
