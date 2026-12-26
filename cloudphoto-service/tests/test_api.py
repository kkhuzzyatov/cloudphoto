import io
import os
import sys
import unittest
from unittest.mock import patch

os.environ.update(META_BUCKET="private", PHOTOS_BUCKET="public", PUBLIC_BASE="https://photos.example")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import main


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class Paginator:
    def __init__(self, s3): self.s3 = s3
    def paginate(self, Bucket, Prefix):
        keys = [key for bucket, key in self.s3.data if bucket == Bucket and key.startswith(Prefix)]
        for start in range(0, len(keys), 2):
            yield {"Contents": [{"Key": key} for key in keys[start:start + 2]]}


class S3:
    def __init__(self): self.data = {}; self.puts = []
    def get_paginator(self, _): return Paginator(self)
    def put_object(self, Bucket, Key, Body, **kwargs):
        value = Body.read() if hasattr(Body, "read") else Body
        self.data[(Bucket, Key)] = value; self.puts.append((Bucket, Key, kwargs))
    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.data: raise Missing()
        return {"Body": io.BytesIO(self.data[(Bucket, Key)])}
    def delete_object(self, Bucket, Key): self.data.pop((Bucket, Key), None)
    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]: self.delete_object(Bucket, item["Key"])
        return {}


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.s3 = S3(); main.s3 = self.s3
        self.client = __import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(main.app)

    def tearDown(self): self.client.close()

    def album(self, name="Season"):
        response = self.client.post("/albums", json={"name": name})
        self.assertEqual(response.status_code, 201)
        return response.json()["id"]

    @patch.object(main, "uuid7", side_effect=["01900000-0000-7000-8000-000000000001", "01900000-0000-7000-8000-000000000002"])
    def test_create_and_sort_albums(self, _):
        self.album("Zulu"); self.album("Alpha")
        response = self.client.get("/albums")
        self.assertEqual([x["name"] for x in response.json()["albums"]], ["Alpha", "Zulu"])

    @patch.object(main, "download_jpeg", return_value=b"jpeg")
    @patch.object(main, "uuid7", side_effect=["01900000-0000-7000-8000-000000000001", "01900000-0000-7000-8000-000000000002", "01900000-0000-7000-8000-000000000003"])
    def test_add_list_duplicates_pagination_and_delete(self, _, __):
        album_id = self.album()
        for name in ("z.jpg", "a.jpg", "a.jpg", "c.jpg", "b.jpg"):
            response = self.client.post(f"/albums/{album_id}/photos", json={"photo": name, "url": "https://example.com/a.jpg"})
            self.assertEqual(response.status_code, 201)
        result = self.client.get(f"/albums/{album_id}/photos").json()
        self.assertEqual([x["name"] for x in result["photos"]], ["a.jpg", "a.jpg", "b.jpg", "c.jpg", "z.jpg"])
        self.assertTrue(all(x["link"].startswith("https://photos.example/photos/") for x in result["photos"]))
        self.assertTrue(any(kwargs.get("ContentType") == "image/jpeg" for _, _, kwargs in self.s3.puts))
        photo_id = result["photos"][0]["id"]
        self.assertEqual(self.client.delete(f"/albums/{album_id}/photos/{photo_id}").status_code, 204)
        self.assertEqual(self.client.delete(f"/albums/{album_id}").status_code, 204)
        self.assertFalse(any(bucket == "public" for bucket, _ in self.s3.data))

    def test_errors(self):
        self.assertEqual(self.client.post("/albums", content="{").status_code, 400)
        self.assertEqual(self.client.get("/albums/missing/photos").status_code, 404)
        album_id = self.album()
        self.assertEqual(self.client.delete(f"/albums/{album_id}/photos/missing").status_code, 404)
        with patch.object(main, "download_jpeg", side_effect=main.ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "bad")):
            self.assertEqual(self.client.post(f"/albums/{album_id}/photos", json={"photo": "x", "url": "https://example.com"}).status_code, 415)
        with patch.object(main, "download_jpeg", side_effect=main.ApiError(502, "DOWNLOAD_FAILED", "bad")):
            self.assertEqual(self.client.post(f"/albums/{album_id}/photos", json={"photo": "x", "url": "https://example.com"}).status_code, 502)
        main.s3 = None
        self.assertEqual(self.client.get("/albums").status_code, 500)


if __name__ == "__main__": unittest.main()
