import argparse
import io
import os
import sys
import subprocess
import tempfile
import unittest
import importlib.util
from importlib.machinery import SourceFileLoader
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

script_path = os.path.join(os.path.dirname(__file__), "cloudphoto")
loader = SourceFileLoader("cloudphoto", script_path)
spec = importlib.util.spec_from_loader("cloudphoto", loader)
cloudphoto = importlib.util.module_from_spec(spec)
sys.modules["cloudphoto"] = cloudphoto
loader.exec_module(cloudphoto)


class MissingObject(Exception):
    response = {"Error": {"Code": "NoSuchKey", "Message": "missing"}}


class FakePaginator:
    def __init__(self, client): self.client = client
    def paginate(self, Bucket, Prefix):
        keys = sorted(key for (bucket, key) in self.client.data if bucket == Bucket and key.startswith(Prefix))
        # Deliberately split pages so code must consume the complete paginator.
        for i in range(0, len(keys), 2):
            yield {"Contents": [{"Key": key} for key in keys[i:i + 2]]}


class FakeS3:
    def __init__(self): self.data = {}
    def get_paginator(self, _): return FakePaginator(self)
    def put_object(self, Bucket, Key, Body):
        self.data[(Bucket, Key)] = Body.read() if hasattr(Body, "read") else Body
    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.data:
            raise MissingObject()
        return {"Body": io.BytesIO(self.data[(Bucket, Key)])}
    def delete_object(self, Bucket, Key): self.data.pop((Bucket, Key), None)
    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]: self.delete_object(Bucket, item["Key"])
        return {}


class CloudPhotoTests(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3(); self.meta = "private-test"; self.photos = "public-test"
        self.s3.put_object(Bucket=self.meta, Key="albums/a1", Body="same album name".encode())

    def test_album_names_can_duplicate_and_list_paginates(self):
        for i in range(5): self.s3.put_object(Bucket=self.meta, Key=f"albums/id{i}", Body=b"same")
        out = io.StringIO()
        with redirect_stdout(out): cloudphoto.run(argparse.Namespace(command="list-albums"), self.s3, self.meta, self.photos)
        self.assertEqual(len(out.getvalue().splitlines()), 6)
        self.assertIn("id4\tsame", out.getvalue())

    def test_photo_add_list_and_delete(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"image bytes"); f.flush()
            args = argparse.Namespace(command="add-photo", album_id="a1", name="same.jpg", path=f.name)
            with patch.object(cloudphoto, "new_id", side_effect=["p1", "p2"]):
                cloudphoto.run(args, self.s3, self.meta, self.photos)
                cloudphoto.run(args, self.s3, self.meta, self.photos)
        entries = [k for b, k in self.s3.data if b == self.meta and k.startswith("photos/a1/")]
        self.assertEqual(len(entries), 2)
        photo_id = "p1"
        self.assertIn((self.photos, f"photos/{photo_id}"), self.s3.data)
        out = io.StringIO()
        with redirect_stdout(out): cloudphoto.run(argparse.Namespace(command="list-photos", album_id="a1"), self.s3, self.meta, self.photos)
        self.assertIn(f"{photo_id}\tsame.jpg\thttps://{self.photos}/photos/{photo_id}", out.getvalue())
        cloudphoto.run(argparse.Namespace(command="delete-photo", album_id="a1", photo_id=photo_id), self.s3, self.meta, self.photos)
        self.assertNotIn((self.photos, f"photos/{photo_id}"), self.s3.data)
        self.assertIn((self.meta, "photos/a1/p2"), self.s3.data)

    def test_delete_album_removes_paginated_photo_objects(self):
        for i in range(5):
            self.s3.put_object(Bucket=self.meta, Key=f"photos/a1/p{i}", Body=f"n{i}".encode())
            self.s3.put_object(Bucket=self.photos, Key=f"photos/p{i}", Body=b"data")
        cloudphoto.run(argparse.Namespace(command="delete-album", album_id="a1"), self.s3, self.meta, self.photos)
        self.assertFalse(any(bucket == self.photos or key.startswith("photos/a1/") or key == "albums/a1" for bucket, key in self.s3.data))

    def test_missing_album_and_photo_fail(self):
        with self.assertRaises(cloudphoto.CloudPhotoError): cloudphoto.album_name(self.s3, self.meta, "missing")
        with self.assertRaises(cloudphoto.CloudPhotoError): cloudphoto.photo_name(self.s3, self.meta, "a1", "missing")

    def test_help(self):
        result = subprocess.run([os.path.join(os.path.dirname(__file__), "cloudphoto"), "--help"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("--add-album", result.stdout)


if __name__ == "__main__": unittest.main()
