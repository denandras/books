#!/usr/bin/env python3
"""Tests for published-only cover sync and mc credential loading in sync_s3.py."""

import importlib
import json
import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

_MOCK_CONFIG = {
    "aliases": {
        "tb1": {
            "url": "http://127.0.0.1:9010",
            "accessKey": "mock-access-key-for-testing",
            "secretKey": "mock-secret-key-for-testing",
            "api": "S3v4",
            "path": "auto",
        }
    }
}


def _load_sync_s3():
    fd, config_path = tempfile.mkstemp(suffix=".json", prefix="mc_config_")
    with os.fdopen(fd, "w") as f:
        json.dump(_MOCK_CONFIG, f)
    original_expanduser = os.path.expanduser

    def patched_expanduser(path):
        if path == "~/.mc/config.json":
            return config_path
        return original_expanduser(path)

    scripts_dir = os.path.dirname(os.path.abspath(__file__))
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    with patch("os.path.expanduser", side_effect=patched_expanduser):
        if "sync_s3" in sys.modules:
            del sys.modules["sync_s3"]
        return importlib.import_module("sync_s3")


sync_s3 = _load_sync_s3()
PREFIX = sync_s3.S3_PREFIX


def _mock_s3(existing_keys):
    client = MagicMock()
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {"Contents": [{"Key": k} for k in existing_keys]}
    ]
    client.get_paginator.return_value = paginator
    return client


def _deleted_keys(s3):
    keys = []
    for call in s3.delete_objects.call_args_list:
        for obj in call.kwargs["Delete"]["Objects"]:
            keys.append(obj["Key"])
    return keys


def _uploaded_keys(s3):
    return [call.args[2] for call in s3.upload_file.call_args_list]


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as f:
        f.write(content)


def test_load_published_covers_only_published_entries():
    with tempfile.TemporaryDirectory() as tmp:
        data = {
            "books": [
                {"id": "a", "published": True, "cover": "covers/a.jpg"},
                {"id": "b", "published": False, "cover": "covers/b.jpg"},
                {"id": "c", "published": True, "cover": "covers/private/c.jpg"},
                {"id": "d", "published": True, "cover": "covers/../index.html"},
                {"id": "e", "published": True, "cover": None},
            ],
            "private_meta": [
                {"id": "p", "published": False, "cover": "covers/p.jpg"},
            ],
        }
        _write(os.path.join(tmp, "books.json"), json.dumps(data))
        assert sync_s3.load_published_covers(tmp) == {"covers/a.jpg"}


def test_sync_uploads_published_covers_and_prunes_unpublished():
    with tempfile.TemporaryDirectory() as tmp:
        data = {
            "books": [
                {"id": "pub1", "published": True, "cover": "covers/pub1.jpg"},
                {"id": "pub2", "published": True, "cover": "covers/pub2.png"},
                {"id": "unpub", "published": False, "cover": "covers/unpub.jpg"},
            ],
            "private_meta": [
                {"id": "priv1", "published": False, "cover": "covers/priv1.jpg"},
            ],
        }
        _write(os.path.join(tmp, "books.json"), json.dumps(data))
        for name in ("pub1.jpg", "pub2.png", "unpub.jpg", "priv1.jpg"):
            _write(os.path.join(tmp, "covers", name), b"img")

        existing = [
            PREFIX + "books.json",
            PREFIX + "covers/pub1.jpg",
            PREFIX + "covers/pub2.png",
            PREFIX + "covers/unpub.jpg",
            PREFIX + "covers/priv1.jpg",
            PREFIX + "assets/old-logo.png",
        ]
        s3 = _mock_s3(existing)

        with patch.object(sync_s3, "get_s3_client", return_value=s3):
            with patch.object(sync_s3, "ROOT_FILES", ["books.json"]):
                with patch.object(sync_s3, "DATA_FILES", []):
                    with patch.object(sync_s3, "SYNC_DIRS", []):
                        ok = sync_s3.sync_to_s3(tmp, dry_run=False)

        assert ok is True
        assert sorted(_uploaded_keys(s3)) == [
            PREFIX + "books.json",
            PREFIX + "covers/pub1.jpg",
            PREFIX + "covers/pub2.png",
        ]
        deleted = set(_deleted_keys(s3))
        assert deleted == {
            PREFIX + "covers/unpub.jpg",
            PREFIX + "covers/priv1.jpg",
            PREFIX + "assets/old-logo.png",
        }
        # Published references are never deleted.
        assert PREFIX + "covers/pub1.jpg" not in deleted
        assert PREFIX + "covers/pub2.png" not in deleted
        assert PREFIX + "books.json" not in deleted


def test_missing_books_json_fails_closed_without_pruning_covers():
    with tempfile.TemporaryDirectory() as tmp:
        _write(os.path.join(tmp, "covers", "pub1.jpg"), b"img")
        _write(os.path.join(tmp, "covers", "unpub.jpg"), b"img")
        existing = [PREFIX + "covers/pub1.jpg", PREFIX + "covers/unpub.jpg"]
        s3 = _mock_s3(existing)

        with patch.object(sync_s3, "get_s3_client", return_value=s3):
            with patch.object(sync_s3, "ROOT_FILES", []):
                with patch.object(sync_s3, "DATA_FILES", []):
                    with patch.object(sync_s3, "SYNC_DIRS", []):
                        ok = sync_s3.sync_to_s3(tmp, dry_run=False)

        assert ok is False
        assert _uploaded_keys(s3) == []
        assert _deleted_keys(s3) == []


def test_list_form_books_json_supports_published_flag():
    with tempfile.TemporaryDirectory() as tmp:
        data = [
            {"id": "a", "published": True, "cover": "covers/a.jpg"},
            {"id": "b", "published": False, "cover": "covers/b.jpg"},
        ]
        _write(os.path.join(tmp, "books.json"), json.dumps(data))
        assert sync_s3.load_published_covers(tmp) == {"covers/a.jpg"}


def test_access_key_comes_from_mc_config():
    assert sync_s3.S3_ACCESS_KEY == "mock-access-key-for-testing"
    assert sync_s3.S3_SECRET_KEY == "mock-secret-key-for-testing"


def test_missing_alias_raises_clear_error():
    with pytest.raises(RuntimeError, match="alias 'nope' is missing"):
        sync_s3._load_mc_alias("nope")


def test_missing_config_file_raises_clear_error():
    missing = os.path.join(tempfile.gettempdir(), "definitely-not-here-mc.json")
    with patch("os.path.expanduser", return_value=missing):
        with pytest.raises(RuntimeError, match="mc config not found"):
            sync_s3._load_mc_alias("tb1")
