import gzip
import re

import pytest

from app.http import static_version
from app.services.demo import DEMO_DOCTOR, DEMO_PASSWORD


@pytest.mark.parametrize("path", ["css/bootstrap-5.3.3.min.css", "css/pulse.css", "js/htmx.min.js"])
def test_versioned_assets_are_local_cacheable_and_compressed(client, path):
    url = f"/static/{path}?v={static_version(path)}"
    page = client.get("/login")
    assert url in page.text and "cdn.jsdelivr.net" not in page.text
    assert 'hx-history="false"' in page.text

    identity = client.get(url, headers={"Accept-Encoding": "identity"})
    assert identity.status_code == 200
    assert identity.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert "content-encoding" not in identity.headers
    with client.stream("GET", url, headers={"Accept-Encoding": "gzip"}) as response:
        packed = b"".join(response.iter_raw())
        assert response.status_code == 200 and response.headers["content-encoding"] == "gzip"
        assert "accept-encoding" in response.headers["vary"].lower()
        assert len(packed) < len(identity.content) and gzip.decompress(packed) == identity.content
        assert response.headers["etag"] == identity.headers["etag"]

    unchanged = client.get(url, headers={"If-None-Match": identity.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == identity.headers["cache-control"]
    assert "accept-encoding" in unchanged.headers["vary"].lower()


def test_unversioned_incorrect_version_and_service_worker_are_not_immutable(client):
    version = static_version("js/htmx.min.js")
    for suffix in ("", "?v=outdated", f"?v={version}&v={version}"):
        assert client.get("/static/js/htmx.min.js" + suffix).headers["cache-control"] == "no-cache"
    for url in ("/sw.js", f"/static/js/sw.js?v={static_version('js/sw.js')}"):
        assert client.get(url).headers["cache-control"] == "no-cache"


def test_patient_pages_and_chat_are_never_cached_even_with_version_query(patient_client):
    for url in ("/", "/cabinet", "/assistant", "/doctor-chat", "/help", "/doctor-chat/invalid/updates"):
        assert patient_client.get(url, params={"v": "anything"}).headers["cache-control"] == "no-store"
    identity = patient_client.get("/", headers={"Accept-Encoding": "identity"})
    compressed = patient_client.get("/", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in identity.headers
    assert compressed.headers["content-encoding"] == "gzip"
    assert compressed.headers["cache-control"] == "no-store"
    assert "<html" in compressed.text
    css = patient_client.get(f"/static/css/pulse.css?v={static_version('css/pulse.css')}")
    assert "immutable" in css.headers["cache-control"] and "set-cookie" not in css.headers

    chat = patient_client.get("/doctor-chat").text
    url = re.search(r'hx-get="(/doctor-chat/\d+/updates\?doctor_id=\d+)"', chat)[1]
    cursor = re.search(r'name="after" value="(\d+)"', chat)[1]
    empty = patient_client.get(f"{url}&after={cursor}", headers={"HX-Request": "true", "Accept-Encoding": "gzip"})
    assert empty.status_code == 204 and empty.content == b""
    assert empty.headers["cache-control"] == "no-store" and "content-encoding" not in empty.headers


def test_doctor_admin_pages_and_access_errors_are_never_cached(admin_client):
    assert admin_client.get("/admin").headers["cache-control"] == "no-store"
    response = admin_client.get("/doctor", follow_redirects=False)
    assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    admin_client.post("/login", data={"email": DEMO_DOCTOR, "password": DEMO_PASSWORD})
    for url in ("/doctor", "/doctor/invites", "/doctor/notifications"):
        response = admin_client.get(url)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
